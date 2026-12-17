"""The daily orchestrator: ingest -> fact-check -> script -> per-language (localise, voice, avatar, B-roll,
captions, render, publish). Every stage checkpoints to disk, languages are isolated from each other, and a
re-run the same day resumes instead of duplicating work or posts."""
from __future__ import annotations

import json
import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import broll, captions, factcheck, ingest, localize, render, script as script_mod
from .alerts import Alerts
from .avatar import build_avatar
from .config import Config, LanguageCfg
from .doctor import diagnose
from .errors import AuthError, PermanentError, PipelineError, QualityGateFailed, StoryRejected
from .http import Http
from .llm import LLM, make_llm
from .models import Article, FactCheckReport, Script, WordTiming
from .publish import build_caption, build_sources_comment, make_publisher
from .state import State
from .textutil import sha
from .tts import TTSResult, make_tts

log = logging.getLogger("energy_reel")


@dataclass
class LangResult:
    status: str  # published | dry_run | rendered | skipped | failed
    permalink: Optional[str] = None
    video: Optional[str] = None
    seconds: Optional[float] = None
    error: Optional[str] = None


@dataclass
class RunResult:
    date: str
    status: str  # ok | partial | no_story | failed
    story: Optional[str] = None
    langs: Dict[str, LangResult] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return 0 if self.status in ("ok", "partial") else 1


def _jload(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    except json.JSONDecodeError:
        return None


def _jsave(p: Path, obj) -> None:
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json")
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


class RunLock:
    """Prevents two overlapping runs (e.g. a slow run + the next cron tick) from double-posting."""

    def __init__(self, path: Path, ttl_minutes: int):
        self.path, self.ttl = path, ttl_minutes * 60

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime < self.ttl:
            raise PipelineError(f"another run holds {self.path} (younger than {self.ttl // 60} min)")
        self.path.write_text(str(os.getpid()))
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        llm: Optional[LLM] = None,
        http: Optional[Http] = None,
        alerts: Optional[Alerts] = None,
        articles_provider: Optional[Callable[[], List[Article]]] = None,
    ):
        self.cfg = cfg
        self.http = http or Http()
        self.alerts = alerts or Alerts(cfg)
        self.llm = llm or make_llm(cfg, self.http)
        self.tts = make_tts(cfg, self.http)
        self.state = State(cfg.path(cfg.run.state_file if not cfg.dry_run else "output/dry_run_state.json"))
        self.articles_provider = articles_provider
        self.force = False
        self._publish_blocked = False

    # ------------------------------------------------------------------ story
    def _articles(self) -> List[Article]:
        if self.articles_provider:
            return self.articles_provider()
        if self.cfg.dry_run:
            from .mock import fixture_articles

            return fixture_articles()
        return ingest.collect(self.cfg, self.http, alert=self.alerts.send)

    def _select_story(self, out: Path, urls: Optional[List[str]] = None) -> Optional[Tuple[FactCheckReport, Script]]:
        fc_p, sc_p = out / "factcheck.json", out / "script_en.json"
        if not urls and not self.force and fc_p.exists() and sc_p.exists():
            log.info("resuming with the story already chosen today")
            return FactCheckReport(**_jload(fc_p)), Script(**_jload(sc_p))

        if urls:
            clusters = [ingest.cluster_from_urls(urls, self.cfg, self.http)]
            log.info("manual mode: fact-checking %d article(s) you supplied", len(urls))
        else:
            clusters = ingest.candidates(self.cfg, self._articles(), self.state, http=None if self.cfg.dry_run or self.articles_provider else self.http)
            _jsave(out / "candidates.json", [{"id": c.id, "score": c.score, "articles": [a.title for a in c.articles]} for c in clusters[:15]])
            if not clusters:
                self.alerts.send("warn", "No candidate stories today", "No fresh, relevant, unseen articles matched the AI+energy filters.")
                return None
        if not urls:
            clusters = factcheck.editor_rank(clusters, self.llm)

        rejected: List[str] = []
        for cl in clusters[: self.cfg.run.max_story_attempts]:
            title = cl.articles[0].title[:80]
            try:
                report = factcheck.run_factcheck(cl, self.cfg, self.llm, self.http)
                if not report.passed:
                    raise StoryRejected("; ".join(report.reasons))
                script_en = script_mod.write_english_script(report, self.cfg, self.llm)
            except (StoryRejected, QualityGateFailed) as e:
                detail = "; ".join(e.issues) if isinstance(e, QualityGateFailed) and e.issues else str(e)
                log.warning("story rejected: %s -> %s", title, detail)
                rejected.append(f"{title}: {detail}")
                self.state.mark(cl.articles, "rejected")
                self.state.save()
                continue
            _jsave(out / "cluster.json", cl)
            _jsave(fc_p, report)
            _jsave(sc_p, script_en)
            return report, script_en
        self.alerts.send("warn", "No story passed fact-checking today - nothing posted", "\n".join(rejected)[:1500])
        return None

    # --------------------------------------------------------------- language
    def _tts_cached(self, script: Script, lang: LanguageCfg, d: Path, ck: dict, save) -> TTSResult:
        h = sha(script.full_text)
        words_p = d / "words.json"
        audio = next((p for p in (d / "voice.mp3", d / "voice.wav") if p.exists()), None)
        if not self.force and ck.get("tts_hash") == h and audio and words_p.exists():
            from .media import duration

            return TTSResult(audio, [WordTiming(**w) for w in _jload(words_p)], duration(audio))
        for p in (d / "voice.mp3", d / "voice.wav"):
            p.unlink(missing_ok=True)
        res = self.tts.synthesize(script, lang, d)
        _jsave(words_p, [w.model_dump() for w in res.words])
        ck["tts_hash"] = h
        save()
        return res

    def _do_language(self, lang: LanguageCfg, script_en: Script, report: FactCheckReport, out: Path, date: str, publish: bool) -> LangResult:
        cfg = self.cfg
        d = out / lang.code
        d.mkdir(parents=True, exist_ok=True)
        ck_p = d / "state.json"
        ck: dict = _jload(ck_p) or {}
        save = lambda: _jsave(ck_p, ck)
        src_name = report.primary.name

        pub_ck = ck.setdefault("publish", {})
        if pub_ck.get("media_id") and not cfg.dry_run:
            return LangResult("skipped", permalink=pub_ck.get("permalink"), error="already published today")
        if not cfg.dry_run and self.state.already_published_today(date, lang.code):
            return LangResult("skipped", error="already published today")

        # 1) localise
        sc_p = d / "script.json"
        if not self.force and sc_p.exists():
            script = Script(**_jload(sc_p))
        else:
            script = localize.localize(script_en, lang, cfg, self.llm, src_name)
            _jsave(sc_p, script)

        # 2) voice (+ shorten if the real audio overruns the target length)
        for attempt in range(3):
            voice = self._tts_cached(script, lang, d, ck, save)
            if voice.duration <= cfg.script.max_seconds:
                break
            if attempt == 2:
                raise QualityGateFailed(f"{lang.code}: audio is {voice.duration:.0f}s, over the {cfg.script.max_seconds}s limit")
            ratio = (cfg.script.target_seconds + 2) / voice.duration
            log.warning("%s audio %.1fs too long; condensing script to ~%.0f%%", lang.code, voice.duration, ratio * 100)
            script = localize.shorten(script, script_en, lang, cfg, self.llm, src_name, ratio)
            _jsave(sc_p, script)
        total = voice.duration + cfg.render.tail_seconds
        h = ck["tts_hash"]

        # 3) presenter
        av_p = d / "avatar.mp4"
        if not self.force and ck.get("avatar_hash") == h and av_p.exists():
            kind = ck.get("avatar_kind", "local")
        else:
            _, kind = build_avatar(cfg, self.http, voice.audio_path, d, total, alert=self.alerts.send)
            ck.update(avatar_hash=h, avatar_kind=kind)
            save()

        # 4) B-roll aligned to beats, 5) captions
        windows = captions.beat_windows(script, voice.words, total)
        clips = broll.fetch_broll(cfg, self.http, [b.broll_query for b in script.beats], windows, render.output_size(cfg), d)
        ass = d / "captions.ass"
        ass.write_text(captions.build_ass(voice.words, lang, cfg, src_name), encoding="utf-8")

        # 6) render + validate
        video = d / "reel.mp4"
        if not self.force and ck.get("render_hash") == h and video.exists() and ck.get("video"):
            info = ck["video"]
        else:
            render.render_reel(cfg, voice.audio_path, voice.duration, d / "avatar.mp4", clips, windows, ass, video, despill=(kind == "heygen"))
            info = render.validate_reel(video, cfg)
            render.make_cover(video, d / "cover.jpg", min(1.5, voice.duration / 2))
            ck.update(video=info, render_hash=h)
            save()

        # 7) caption + publish
        credit = cfg.broll.credit_in_caption and any(c.credit for c in clips)
        caption = build_caption(script, lang, report, cfg, credit)
        (d / "caption.txt").write_text(caption, encoding="utf-8")
        (d / "sources_comment.txt").write_text(build_sources_comment(report, lang), encoding="utf-8")
        res = LangResult("rendered", video=str(video), seconds=info["duration"])
        if not publish or not cfg.publish.enabled:
            return res
        if self._publish_blocked:
            res.error = "publishing blocked by an earlier authentication failure"
            return res
        try:
            pub = make_publisher(cfg, self.http, lang, cfg.dry_run)
            pub.publish_reel(video, caption, build_sources_comment(report, lang) if cfg.publish.post_sources_comment else None, pub_ck, save)
        except AuthError as e:
            self._publish_blocked = True
            self.alerts.send("error", "Instagram authentication failed - token expired or revoked?", str(e))
            res.error = str(e)
            return res
        res.status = "dry_run" if cfg.dry_run else "published"
        res.permalink = pub_ck.get("permalink")
        if not cfg.dry_run:
            self.state.record_published({"date": date, "lang": lang.code, "media_id": pub_ck.get("media_id"), "permalink": res.permalink, "headline": report.headline})
            self.state.save()
        return res

    # -------------------------------------------------------------------- run
    def run(self, date: Optional[str] = None, langs: Optional[List[str]] = None, force: bool = False, publish: bool = True, urls: Optional[List[str]] = None) -> RunResult:
        cfg = self.cfg
        self.force = force or bool(urls)   # a hand-picked story must never reuse a same-day cache of another story
        date = date or datetime.now().astimezone().strftime("%Y-%m-%d")
        out = cfg.path(cfg.run.output_dir) / (("dry-" if cfg.dry_run else "") + date)
        out.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(out / "run.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(fh)
        result = RunResult(date=date, status="failed")
        try:
            with RunLock(cfg.path(cfg.run.output_dir) / ".lock", cfg.run.lock_ttl_minutes):
                errors = [m for lvl, m in diagnose(cfg, publish=publish and cfg.publish.enabled) if lvl == "error"]
                if errors:
                    raise PermanentError("pre-flight failed: " + "; ".join(errors))
                self.state.prune()
                picked = self._select_story(out, urls)
                if not picked:
                    result.status = "no_story"
                    self.state.save()
                    return result
                report, script_en = picked
                result.story = report.headline
                log.info("story: %s [%s]", report.headline, report.primary.name)

                todo = cfg.active_languages(langs)
                for i, lang in enumerate(todo):
                    try:
                        result.langs[lang.code] = self._do_language(lang, script_en, report, out, date, publish)
                    except Exception as e:  # one language must never take the others down
                        log.exception("language %s failed", lang.code)
                        result.langs[lang.code] = LangResult("failed", error=f"{type(e).__name__}: {e}")
                        issues = getattr(e, "issues", None)
                        self.alerts.send("error", f"[{lang.code}] failed: {type(e).__name__}", (str(e) + ("\n- " + "\n- ".join(issues) if issues else ""))[:1500])
                    if publish and not cfg.dry_run and cfg.publish.gap_between_posts_minutes and i < len(todo) - 1:
                        time.sleep(cfg.publish.gap_between_posts_minutes * 60)

                good = [r for r in result.langs.values() if r.status in ("published", "dry_run", "rendered", "skipped")]
                bad = [r for r in result.langs.values() if r.status == "failed"]
                manual_mode = not cfg.publish.enabled  # you post by hand: a rendered Reel counts as "handled"
                if any(r.status in ("published", "dry_run") or (manual_mode and r.status == "rendered") for r in result.langs.values()):
                    cl = _jload(out / "cluster.json")
                    if cl:  # every outlet's article on this event is now "handled", so it is not re-picked tomorrow
                        self.state.mark([Article(**a) for a in cl["articles"]], "published")
                result.status = "ok" if good and not bad else "partial" if good else "failed"
                self.state.save()
        except Exception as e:
            log.exception("run crashed")
            result.status = "failed"
            self.alerts.send("error", f"Daily run crashed: {type(e).__name__}", str(e)[:1500])
        finally:
            log.removeHandler(fh)
            fh.close()
        self._summarise(result)
        _jsave(out / "run.json", {"date": result.date, "status": result.status, "story": result.story, "langs": {k: v.__dict__ for k, v in result.langs.items()}})
        return result

    def _summarise(self, r: RunResult) -> None:
        lines = [f"{k}: {v.status}" + (f" {v.permalink}" if v.permalink else "") + (f" ({v.error})" if v.error else "") for k, v in r.langs.items()]
        if r.status in ("ok", "partial") and self.cfg.alerts.on_success:
            self.alerts.send("info" if r.status == "ok" else "warn", f"Daily run {r.status}: {r.story}", "\n".join(lines))
        self.alerts.heartbeat(r.status in ("ok", "partial", "no_story"))

