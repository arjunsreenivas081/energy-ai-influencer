"""CLI:  python -m energy_reel <command>

  run         full daily pipeline (use --dry-run to test offline with fixtures; nothing is posted)
  doctor      check tools, fonts and credentials
  candidates  list today's ranked story candidates from the live feeds (no LLM/API cost)
"""
from __future__ import annotations

import argparse
import logging
import sys

from .config import Config, load_dotenv


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="energy_reel", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the daily pipeline")
    r.add_argument("--dry-run", action="store_true", help="offline: mock LLM/voice/B-roll, local mascot, never posts")
    r.add_argument("--langs", help="comma-separated language codes (default: all enabled)")
    r.add_argument("--date", help="YYYY-MM-DD output folder (default: today)")
    r.add_argument("--force", action="store_true", help="ignore checkpoints and redo every stage")
    r.add_argument("--urls", nargs="+", metavar="URL", help="manual mode: 2-3 article links about the SAME news from DIFFERENT outlets")
    r.add_argument("--no-publish", action="store_true", help="render but do not post")

    d = sub.add_parser("doctor", help="diagnose the environment")
    d.add_argument("--dry-run", action="store_true")
    d.add_argument("--online", action="store_true", help="also verify the Instagram token")

    sub.add_parser("candidates", help="show ranked story candidates from live feeds")
    sub.add_parser("feeds", help="test every configured news feed (reachable? how many items? how many on-topic?)")

    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a legacy code page that cannot print Malayalam/Hindi
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    load_dotenv(".env")
    cfg = Config.load(a.config, dry_run=getattr(a, "dry_run", False))

    if a.cmd == "doctor":
        from .doctor import diagnose

        findings = diagnose(cfg, publish=True, online=a.online)
        icon = {"ok": "✓", "warn": "!", "error": "✗"}
        for lvl, msg in findings:
            print(f" {icon[lvl]} {msg}")
        failed = any(l == "error" for l, _ in findings)
        if a.online and not cfg.dry_run and not failed:
            import tempfile
            from pathlib import Path

            from .http import Http
            from .llm import make_llm
            from .models import Beat, Script
            from .tts import make_tts

            http = Http()
            try:
                make_llm(cfg, http).json("ping", 'Reply with {"ok": true}', "ping")
                print(f" ✓ LLM answers ({cfg.llm.provider})")
            except Exception as e:
                print(" ✗ LLM check failed:", e)
                failed = True
            for lang in cfg.active_languages():
                try:
                    with tempfile.TemporaryDirectory() as td:
                        s = Script(lang=lang.code, beats=[Beat(text="This is a short voice test.")])
                        r = make_tts(cfg, http).synthesize(s, lang, Path(td))
                        print(f" ✓ voice works for {lang.code} ({r.duration:.1f}s of audio, {len(r.words)} word timings)")
                except Exception as e:
                    print(f" ✗ voice check failed for {lang.code}: {e}")
                    failed = True
            if cfg.publish.enabled:
                from .publish import make_publisher

                try:
                    print(" ✓ Instagram account:", make_publisher(cfg, http, cfg.languages[0], False).check())
                except Exception as e:
                    print(" ✗ Instagram check failed:", e)
                    failed = True
        return 1 if failed else 0

    if a.cmd == "feeds":
        from . import ingest
        from .http import Http

        http, bad = Http(), 0
        print(f"{'feed':26s} {'status':8s} items  AI+energy  newest")
        for f in cfg.sources.feeds:
            try:
                items = ingest.parse_feed(http.get(f.url, attempts=2).content, f)
                hits = sum(1 for x in items if ingest.relevance(x, cfg) > 0)
                dates = [x.published for x in items if x.published]
                newest = max(dates).strftime("%Y-%m-%d") if dates else "n/a"
                print(f"{f.name:26s} {'ok':8s} {len(items):5d}  {hits:9d}  {newest}")
            except Exception as e:
                bad += 1
                print(f"{f.name:26s} {'FAILED':8s} {str(e)[:70]}")
        print(f"\n{len(cfg.sources.feeds) - bad}/{len(cfg.sources.feeds)} feeds working. Delete failing lines from config.yaml.")
        return 0

    if a.cmd == "candidates":
        from . import ingest
        from .http import Http
        from .state import State

        st = State(cfg.path(cfg.run.state_file))
        for i, c in enumerate(ingest.candidates(cfg, ingest.collect(cfg, Http()), st, http=Http())[:15], 1):
            print(f"{i:2d}. score={c.score:<6} outlets={len(c.domains)}  {c.articles[0].title[:90]}")
        return 0

    from .pipeline import Pipeline

    langs = a.langs.split(",") if a.langs else None
    res = Pipeline(cfg).run(date=a.date, langs=langs, force=a.force, publish=not a.no_publish, urls=a.urls)
    print(f"\nRun {res.date}: {res.status}  story={res.story!r}")
    for k, v in res.langs.items():
        print(f"  [{k}] {v.status:10s} {v.video or ''} {v.permalink or ''} {v.error or ''}")
    if not cfg.publish.enabled and any(v.status == "rendered" for v in res.langs.values()):
        print("\nManual posting: open the folders above. Upload reel.mp4 to Instagram, paste caption.txt as the caption,"
              "\nand paste sources_comment.txt as the first comment.")
    return res.exit_code


if __name__ == "__main__":
    sys.exit(main())
