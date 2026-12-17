"""End-to-end orchestrator tests (offline, real ffmpeg). Slower (~1-2 min); they exercise stage wiring,
checkpoint/resume, language isolation and the no-story path."""
import json
from pathlib import Path

import pytest

from energy_reel.alerts import Alerts
from energy_reel.config import Config
from energy_reel.mock import MockLLM, fixture_articles
from energy_reel.pipeline import Pipeline

ROOT = Path(__file__).resolve().parent.parent


def make(tmp_path, **kw):
    cfg = Config.load(str(ROOT / "config.yaml"), dry_run=True)
    cfg.root = tmp_path
    cfg.publish.enabled = True      # these tests cover the auto-publish path (dry-run never posts); manual mode has its own test
    return cfg, Pipeline(cfg, alerts=Alerts(cfg), **kw)


def test_full_run_isolated_languages_and_resume(tmp_path):
    class NoHindi(MockLLM):          # Hindi translation is un-fixable => that language must fail alone
        pass

    cfg, p = make(tmp_path)
    res = p.run(date="2026-01-01", langs=["en", "ml", "hi"])
    assert res.status == "partial"
    assert res.langs["en"].status == "dry_run" and res.langs["ml"].status == "dry_run"
    assert res.langs["hi"].status == "failed"                      # mock has no Hindi => gate blocks it
    assert any(a[0] == "error" and "[hi]" in a[1] for a in p.alerts.sent)
    out = tmp_path / "output" / "dry-2026-01-01"
    for lang in ("en", "ml"):
        assert (out / lang / "reel.mp4").stat().st_size > 10_000
        cap = (out / lang / "caption.txt").read_text(encoding="utf-8")
        assert "Energy Wire" in cap
    assert (out / "factcheck.json").exists() and json.loads((out / "run.json").read_text())["status"] == "partial"

    # a second run resumes from checkpoints: same story, no re-render
    mtime = (out / "en" / "reel.mp4").stat().st_mtime
    _, p2 = make(tmp_path)
    p2.run(date="2026-01-01", langs=["en"])
    assert (out / "en" / "reel.mp4").stat().st_mtime == mtime


def test_no_story_when_nothing_passes_factcheck(tmp_path):
    only_syndicated = [a for a in fixture_articles() if "BoreMax" in a.title]
    cfg, p = make(tmp_path, articles_provider=lambda: only_syndicated)
    res = p.run(date="2026-01-02", langs=["en"])
    assert res.status == "no_story" and res.exit_code == 1
    assert any("No story passed fact-checking" in a[1] for a in p.alerts.sent)
    assert not (tmp_path / "output" / "dry-2026-01-02" / "en" / "reel.mp4").exists()


def test_empty_news_day(tmp_path):
    cfg, p = make(tmp_path, articles_provider=lambda: [])
    assert p.run(date="2026-01-03", langs=["en"]).status == "no_story"
