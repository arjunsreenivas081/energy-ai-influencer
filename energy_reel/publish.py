"""Stage 10: publish the Reel to Instagram via the Graph API (content publishing, resumable upload).

Flow: create container (upload_type=resumable) -> upload bytes -> poll until FINISHED -> media_publish -> first comment
with source links. Each step's result is written to a checkpoint dict *immediately*, so a retry after a crash
never creates a duplicate post: it resumes from the last completed step.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .config import Config, LanguageCfg
from .errors import AuthError, PermanentError, PipelineError, TransientError, with_retry
from .http import Http
from .models import FactCheckReport, Script

log = logging.getLogger("energy_reel")

_RATE_LIMIT_CODES = {4, 17, 32, 613}
_TRANSIENT_CODES = {1, 2}


def build_caption(script: Script, lang: LanguageCfg, report: FactCheckReport, cfg: Config, credit_broll: bool) -> str:
    hook = script.beats[0].text.strip() if script.beats else script.title
    src_label = lang.labels.get("source", "Source")
    ai_label = lang.labels.get("ai", cfg.persona.disclosure)
    others = [s.name for s in report.sources if s.role == "corroborating"]
    lines = [hook[:300], "", f"📰 {src_label}: {report.primary.name} — {report.headline[:160]}"]
    if others:
        lines.append("✔️ " + ", ".join(others))
    lines.append(f"🤖 {ai_label} · {cfg.persona.name}")
    if credit_broll:
        lines.append("🎞️ B-roll: Pexels")
    tags: List[str] = []
    for t in list(script.hashtags) + list(cfg.publish.base_hashtags):
        if t.lower() not in [x.lower() for x in tags]:
            tags.append(t)
    caption = "\n".join(lines) + "\n\n" + " ".join(tags[: cfg.publish.max_hashtags])
    return caption[:2200]


def build_sources_comment(report: FactCheckReport, lang: LanguageCfg) -> str:
    rows = [f"{lang.labels.get('source', 'Source')}:"]
    for i, s in enumerate(report.sources, 1):
        rows.append(f"{i}. {s.name} — {s.title[:110]}\n{s.url}")
    return "\n".join(rows)[:2000]


class InstagramPublisher:
    def __init__(self, cfg: Config, http: Http, user_id: str, token: str):
        self.cfg, self.http, self.uid, self.token = cfg, http, user_id, token
        self.base = f"{cfg.publish.graph_base}/{cfg.publish.graph_version}"

    # -- low level ---------------------------------------------------------------------------------
    def _classify(self, err: dict, status: int) -> PipelineError:
        code, sub, msg = err.get("code"), err.get("error_subcode"), err.get("message", "unknown Instagram error")
        full = f"Instagram API error {code}/{sub}: {msg}"
        if code == 190 or status == 401:
            return AuthError(full + "  -> the access token is expired or revoked; generate a new long-lived token")
        if code in _RATE_LIMIT_CODES or status == 429:
            return TransientError(full, retry_after=300)
        if err.get("is_transient") or code in _TRANSIENT_CODES or status >= 500 or sub == 2207027:
            return TransientError(full)
        return PermanentError(full)

    def _api(self, method: str, path: str, **kw) -> dict:
        def once() -> dict:
            r = self.http.request(method, f"{self.base}/{path}", raw=True, **kw)
            try:
                body = r.json()
            except ValueError:
                body = {}
            if isinstance(body, dict) and "error" in body:
                raise self._classify(body["error"], r.status_code)
            if r.status_code >= 400:
                raise self._classify({"message": r.text[:200]}, r.status_code)
            return body

        return with_retry(once, attempts=4, base=3.0, label=f"instagram {path.split('/')[-1]}")

    # -- steps -------------------------------------------------------------------------------------
    def check(self) -> str:
        body = self._api("GET", self.uid, params={"fields": "username", "access_token": self.token})
        return body.get("username", self.uid)

    def create_container(self, caption: str) -> Dict[str, str]:
        body = self._api(
            "POST", f"{self.uid}/media",
            data={
                "media_type": "REELS", "upload_type": "resumable", "caption": caption,
                "share_to_feed": str(self.cfg.publish.share_to_feed).lower(), "access_token": self.token,
            },
        )
        if "id" not in body or "uri" not in body:
            raise PermanentError(f"unexpected container response: {body}")
        return {"container_id": body["id"], "upload_uri": body["uri"]}

    def upload(self, upload_uri: str, video: Path) -> None:
        data = video.read_bytes()

        def once() -> None:
            r = self.http.request(
                "POST", upload_uri, raw=True, timeout=900, data=data,
                headers={
        "Authorization": f"OAuth {self.token}",
        "Content-Type": "application/octet-stream",
         "offset": "0",
        "file_size": str(len(data)),
                                    },
            )
            if r.status_code >= 500:
                raise TransientError(f"upload -> {r.status_code}")
            if r.status_code >= 400 or not r.json().get("success", True):
                raise PermanentError(f"upload rejected ({r.status_code}): {r.text[:300]}")

        with_retry(once, attempts=3, base=4.0, label="instagram upload")

    def wait_until_ready(self, container_id: str) -> None:
        deadline = time.time() + self.cfg.publish.status_timeout_minutes * 60
        while time.time() < deadline:
            body = self._api("GET", container_id, params={"fields": "status_code,status", "access_token": self.token})
            code = body.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise PermanentError(f"Instagram rejected the video ({code}): {body.get('status')}")
            time.sleep(self.cfg.publish.status_poll_seconds)
        raise TransientError("Instagram processing timed out")

    def publish(self, container_id: str) -> str:
        return self._api("POST", f"{self.uid}/media_publish", data={"creation_id": container_id, "access_token": self.token})["id"]

    def permalink(self, media_id: str) -> Optional[str]:
        try:
            return self._api("GET", media_id, params={"fields": "permalink", "access_token": self.token}).get("permalink")
        except PipelineError as e:
            log.warning("could not fetch permalink: %s", e)
            return None

    def comment(self, media_id: str, text: str) -> None:
        self._api("POST", f"{media_id}/comments", data={"message": text, "access_token": self.token})

    # -- orchestrated, resumable -------------------------------------------------------------------
    def publish_reel(self, video: Path, caption: str, sources_comment: Optional[str], ck: dict, save: Callable[[], None]) -> dict:
        """`ck` is the persisted checkpoint; completed steps are skipped on re-run (idempotent publishing)."""
        if ck.get("media_id"):
            log.info("already published (media %s); resuming at follow-ups", ck["media_id"])
        else:
            if not ck.get("container_id"):
                ck.update(self.create_container(caption))
                save()
            if not ck.get("uploaded"):
                self.upload(ck["upload_uri"], video)
                ck["uploaded"] = True
                save()
            self.wait_until_ready(ck["container_id"])
            ck["media_id"] = self.publish(ck["container_id"])
            save()
        if not ck.get("permalink"):
            ck["permalink"] = self.permalink(ck["media_id"])
            save()
        if sources_comment and not ck.get("commented"):
            try:
                self.comment(ck["media_id"], sources_comment)
                ck["commented"] = True
            except PipelineError as e:  # the Reel is live; a missing comment must not fail the run
                log.warning("sources comment failed: %s", e)
            save()
        return ck


class DryRunPublisher:
    """Writes what WOULD be posted. Never touches the network."""

    def check(self) -> str:
        return "dry-run"

    def publish_reel(self, video: Path, caption: str, sources_comment: Optional[str], ck: dict, save: Callable[[], None]) -> dict:
        ck.update({"dry_run": True, "media_id": "DRYRUN", "permalink": None, "caption": caption, "sources_comment": sources_comment, "video": str(video)})
        save()
        return ck


def make_publisher(cfg: Config, http: Http, lang: LanguageCfg, dry: bool):
    if dry:
        return DryRunPublisher()
    uid = cfg.secret(lang.ig_user_id_env or cfg.publish.user_id_env)
    tok = cfg.secret(lang.ig_token_env or cfg.publish.token_env)
    return InstagramPublisher(cfg, http, uid, tok)
