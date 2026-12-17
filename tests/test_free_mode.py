"""Tests for the free-tier setup: Gemini model fallback, key errors, Edge timing, Windows font paths, manual posting."""
import json
from pathlib import Path

import pytest

from energy_reel.alerts import Alerts
from energy_reel.config import Config
from energy_reel.errors import AuthError, PermanentError
from energy_reel.llm import GeminiLLM
from energy_reel.pipeline import Pipeline
from energy_reel.render import ff_quote
from energy_reel.tts import EdgeTTS

ROOT = Path(__file__).resolve().parent.parent


class Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = text if text is not None else json.dumps(self._body)

    def json(self):
        return self._body


def ok(text='{"ok": true}'):
    return Resp(200, {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]})


class FakeHttp:
    """Answers generateContent calls from a script keyed by model name; records the URLs it saw."""

    def __init__(self, by_model, models_list=None):
        self.by_model, self.models_list, self.urls = by_model, models_list or [], []

    def post(self, url, **kw):
        self.urls.append(url)
        model = url.split("/models/")[1].split(":")[0]
        queue = self.by_model[model]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def get(self, url, **kw):
        self.urls.append(url)
        return Resp(200, {"models": self.models_list})


@pytest.fixture
def cfg(monkeypatch):  # noqa: D401
    c = Config.load(str(ROOT / "config.yaml"), dry_run=False)
    c.llm.min_interval_seconds = 0
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    return c


def llm_with(cfg, by_model, models_list=None):
    h = FakeHttp(by_model, models_list)
    return GeminiLLM(cfg, h, sleep=lambda s: None), h


NOT_FOUND = Resp(404, text='{"error":{"message":"models/x is not found"}}')


def test_gemini_falls_back_when_model_name_is_gone(cfg):
    cfg.llm.model, cfg.llm.fallback_models = "old-model", ["good-model"]
    llm, h = llm_with(cfg, {"old-model": [NOT_FOUND], "good-model": [ok('{"a": 1}')]})
    assert llm.json("t", "s", "u") == {"a": 1}
    assert llm.model == "good-model"
    llm.json("t", "s", "u")                              # later calls go straight to the working model
    assert sum("old-model" in u for u in h.urls) == 1


def test_gemini_free_tier_without_quota_moves_to_next_model(cfg):
    cfg.llm.model, cfg.llm.fallback_models = "m1", ["m2"]
    no_quota = Resp(429, text='{"error":{"status":"RESOURCE_EXHAUSTED","message":"Quota exceeded, limit: 0, model: m1"}}')
    llm, _ = llm_with(cfg, {"m1": [no_quota], "m2": [ok()]})
    assert llm.json("t", "s", "u") == {"ok": True} and llm.model == "m2"


def test_per_minute_429_waits_and_retries_same_model(cfg):
    cfg.llm.model, cfg.llm.fallback_models = "m1", []
    per_min = Resp(429, text='{"error":{"message":"quota metric GenerateRequestsPerMinutePerProjectPerModel exceeded"}}')
    llm, h = llm_with(cfg, {"m1": [per_min, per_min, ok()]})
    assert llm.json("t", "s", "u") == {"ok": True}
    assert len(h.urls) == 3


def test_all_models_exhausted_gives_a_clear_error(cfg):
    cfg.llm.model, cfg.llm.fallback_models = "m1", ["m2"]
    daily = Resp(429, text='{"error":{"message":"GenerateRequestsPerDayPerProjectPerModel-FreeTier exceeded"}}')
    llm, _ = llm_with(cfg, {"m1": [daily], "m2": [daily]}, models_list=[])
    with pytest.raises(PermanentError) as e:
        llm.json("t", "s", "u")
    assert "No usable Gemini model" in str(e.value) and "DAILY" in str(e.value)


def test_bad_api_key_is_reported_as_auth_error(cfg):
    bad = Resp(400, text='{"error":{"message":"API key not valid. Please pass a valid API key."}}')
    llm, _ = llm_with(cfg, {cfg.llm.model: [bad]})
    with pytest.raises(AuthError) as e:
        llm.json("t", "s", "u")
    assert "GEMINI_API_KEY" in str(e.value)


def test_model_discovery_picks_newest_stable_flash(cfg):
    cfg.llm.model, cfg.llm.fallback_models = "gone", []
    models = [
        {"name": "models/gemini-9.9-flash-lite", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9.9-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9.9-flash-preview-05-20", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9.9-flash-image", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-9.9-flash-embed", "supportedGenerationMethods": ["embedContent"]},
        {"name": "models/gemini-2.0-flash", "supportedGenerationMethods": ["generateContent"]},
    ]
    llm, _ = llm_with(cfg, {"gone": [NOT_FOUND], "gemini-9.9-flash": [ok()], "gemini-9.9-flash-lite": [ok()], "gemini-2.0-flash": [ok()]}, models)
    assert llm.json("t", "s", "u") == {"ok": True}
    assert llm.model == "gemini-9.9-flash"


def test_edge_word_timing_uses_real_boundaries_or_falls_back():
    words = "AI maps rock fast".split()
    exact = EdgeTTS._timings([(0.1, 0.3), (0.35, 0.7), (0.75, 1.0), (1.05, 1.4)], words, 1.6)
    assert [w.word for w in exact] == words and exact[1].start == 0.35 and exact[3].end == 1.4
    fallback = EdgeTTS._timings([(0.1, 0.5), (0.6, 1.4)], words, 1.6)       # service sent sentence-level boundaries only
    assert len(fallback) == 4 and fallback[0].start == pytest.approx(0.1) and fallback[-1].end == pytest.approx(1.4)
    assert all(a.end <= b.start + 1e-6 for a, b in zip(fallback, fallback[1:]))


def test_ffmpeg_path_quoting_for_windows_and_unix():
    assert ff_quote(r"C:\Users\Me\my reel\assets\fonts") == r"'C\:/Users/Me/my reel/assets/fonts'"
    assert ff_quote("/home/x/fonts") == "'/home/x/fonts'"
    assert ff_quote("/a/it's") == "'/a/it'\\''s'"


def test_free_defaults_need_no_paid_service():
    c = Config.load(str(ROOT / "config.yaml"))
    assert c.llm.provider == "gemini" and c.tts.provider == "edge" and c.avatar.provider == "local"
    assert c.publish.enabled is False                      # manual-upload mode by default
    for code in ("en", "hi", "ml", "es"):
        assert c.tts.edge_voices[code].endswith("Neural")
    assert any((ROOT / "assets" / "fonts").glob("NotoSansMalayalam*.ttf"))


def test_manual_mode_writes_upload_files_and_marks_story_done(tmp_path):
    cfg = Config.load(str(ROOT / "config.yaml"), dry_run=True)
    cfg.root = tmp_path
    cfg.publish.enabled = False
    p = Pipeline(cfg, alerts=Alerts(cfg))
    res = p.run(date="2026-02-01", langs=["en"])
    assert res.status == "ok" and res.langs["en"].status == "rendered"
    d = tmp_path / "output" / "dry-2026-02-01" / "en"
    assert (d / "reel.mp4").exists()
    assert "Energy Wire" in (d / "caption.txt").read_text(encoding="utf-8")
    assert "https://energywire.example/news/acme-ai-seismic-48-hours" in (d / "sources_comment.txt").read_text(encoding="utf-8")
    # tomorrow the same story must not be picked again
    p2 = Pipeline(cfg, alerts=Alerts(cfg))
    assert p2.run(date="2026-02-02", langs=["en"]).status == "no_story"
