"""Unit tests for the safety-critical logic. Run: python -m pytest -q"""
import json
from pathlib import Path

import pytest

from energy_reel import captions, factcheck, ingest, localize, script as script_mod
from energy_reel.config import Config
from energy_reel.errors import AuthError, PermanentError, QualityGateFailed, TransientError, with_retry
from energy_reel.http import Http
from energy_reel.llm import extract_json
from energy_reel.mock import MockLLM, fixture_articles
from energy_reel.models import Beat, Script, WordTiming
from energy_reel.publish import InstagramPublisher
from energy_reel.state import State
from energy_reel.textutil import numbers_in, quote_in_text, script_ratio
from energy_reel.tts import apply_pronunciations, proportional_words

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def cfg():
    return Config.load(str(ROOT / "config.yaml"), dry_run=True)


@pytest.fixture
def llm(cfg):
    return MockLLM(cfg)


# ---------------------------------------------------------------- text helpers
def test_numbers_are_canonical_across_languages():
    assert numbers_in("3.2 petabytes, 1,000 wells and 35%") == ["3.2", "1000", "35"]
    assert numbers_in("൩൫ ശതമാനം") == ["35"]  # Malayalam digits
    assert numbers_in("3,5 por ciento") == ["3.5"]
    assert numbers_in("2.50") == ["2.5"]


def test_quote_matching_is_verbatim_but_tolerant():
    text = "The company said it’s “faster” — by a lot."
    assert quote_in_text("the company said it's \"faster\" - by a lot", text)
    assert not quote_in_text("the company said it is faster", text)


def test_script_ratio_detects_wrong_language():
    assert script_ratio("ഊർജ്ജ മേഖല", r"[ഀ-ൿ]") > 0.9
    assert script_ratio("energy sector", r"[ഀ-ൿ]") == 0


def test_pronunciation_replaces_whole_tokens_only():
    assert apply_pronunciations("The LiDAR, and GPUs.", {"LiDAR": "lie-dar", "GPUs": "G-P-Us"}) == "The lie-dar, and G-P-Us."
    with pytest.raises(PermanentError):
        apply_pronunciations("LNG", {"LNG": "L N G"})


# ---------------------------------------------------------------- errors / retry
def test_retry_retries_transient_but_not_permanent():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("boom")
        return "ok"

    assert with_retry(flaky, attempts=4, sleep=lambda s: None) == "ok" and calls["n"] == 3
    with pytest.raises(PermanentError):
        with_retry(lambda: (_ for _ in ()).throw(PermanentError("no")), attempts=4, sleep=lambda s: None)


def test_extract_json_handles_fences_and_prose():
    assert extract_json('Sure!\n```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        extract_json("no json here")


# ---------------------------------------------------------------- ingest
def test_rss_and_atom_parsing(cfg):
    rss = b"""<rss><channel><item><title>AI seismic imaging &amp; drilling</title><link>https://x.com/a</link>
      <pubDate>Tue, 15 Dec 2026 05:00:00 GMT</pubDate><description>&lt;p&gt;Hello&lt;/p&gt;</description></item></channel></rss>"""
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Geothermal AI</title>
      <link href="https://y.co.uk/b"/><updated>2026-12-15T05:00:00Z</updated><summary>S</summary></entry></feed>"""
    feed = cfg.sources.feeds[0]
    a = ingest.parse_feed(rss, feed)[0]
    assert a.title == "AI seismic imaging & drilling" and a.summary == "Hello" and a.published is not None
    b = ingest.parse_feed(atom, feed)[0]
    assert b.domain == "y.co.uk" and b.url == "https://y.co.uk/b"


def test_candidates_filter_window_relevance_and_cluster(cfg, tmp_path):
    cl = ingest.candidates(cfg, fixture_articles(), State(tmp_path / "s.json"))
    titles = [a.title for c in cl for a in c.articles]
    assert not any("Oil prices" in t for t in titles)          # no AI angle
    assert not any("Old story" in t for t in titles)           # outside lookback window
    acme = next(c for c in cl if "Acme" in c.articles[0].title)
    assert len(acme.articles) == 3                             # three outlets merged into one event


def test_seen_stories_are_skipped_and_rejections_expire(cfg, tmp_path):
    st = State(tmp_path / "s.json")
    arts = fixture_articles()
    st.mark(arts[:3], "published")
    cl = ingest.candidates(cfg, arts, st)
    assert all("Acme" not in c.articles[0].title for c in cl)
    st2 = State(tmp_path / "s2.json")
    st2.mark(arts[:3], "rejected")
    for v in st2.data["seen"].values():
        v["at"] = "2020-01-01T00:00:00+00:00"
    assert not st2.is_seen(arts[0])                            # old rejection can be re-checked


# ---------------------------------------------------------------- fact-check
def _report(cfg, llm, idx):
    cl = ingest.candidates(cfg, fixture_articles(), State(Path("/nonexistent/x.json")))
    cluster = [c for c in cl if ("Acme" if idx == 0 else "BoreMax") in c.articles[0].title][0]
    return factcheck.run_factcheck(cluster, cfg, llm, Http())


def test_corroborated_story_passes_with_verified_claims(cfg, llm):
    r = _report(cfg, llm, 0)
    assert r.passed and r.primary.name == "Energy Wire"
    verified = [c for c in r.claims if c.status == "verified"]
    assert len(verified) >= 5 and all(any(x.verdict == "supports" for x in c.corroborations) for c in verified)
    assert not any(c.status == "contradicted" for c in r.claims)


def test_syndicated_press_release_is_not_independent_corroboration(cfg, llm):
    r = _report(cfg, llm, 1)
    assert not r.passed
    assert any("not independent" in x for x in r.reasons)
    assert not any(c.status == "verified" for c in r.claims)


def test_claim_without_verbatim_evidence_is_dropped(cfg):
    class Liar(MockLLM):
        def _extract_claims(self, p):
            return {"claims": [{"id": "c1", "text": "Acme cut costs by 90 percent.", "kind": "numeric", "evidence": "Acme cut costs by 90 percent in a week."}]}

    cl = ingest.candidates(cfg, fixture_articles(), State(Path("/nonexistent/x.json")))
    acme = [c for c in cl if "Acme" in c.articles[0].title][0]
    with pytest.raises(Exception) as e:
        factcheck.run_factcheck(acme, cfg, Liar(cfg), Http())
    assert "no claim" in str(e.value)


def test_contradiction_rejects_story(cfg):
    class Contradicting(MockLLM):
        def _verify_claims(self, p):
            res = super()._verify_claims(p)
            for r in res["results"]:
                if r["verdict"] == "supports":
                    r["verdict"] = "contradicts"
                    break
            return res

    cl = ingest.candidates(cfg, fixture_articles(), State(Path("/nonexistent/x.json")))
    acme = [c for c in cl if "Acme" in c.articles[0].title][0]
    r = factcheck.run_factcheck(acme, cfg, Contradicting(cfg), Http())
    assert not r.passed and any("contradict" in x for x in r.reasons)


# ---------------------------------------------------------------- script gates
def test_script_with_invented_number_is_rejected(cfg, llm):
    r = _report(cfg, llm, 0)
    good = script_mod.write_english_script(r, cfg, llm)
    assert script_mod.check_script(good, r, cfg) == []
    bad = good.model_copy(deep=True)
    bad.beats[3].text += " That is 99 percent cheaper."
    assert any("99" in i for i in script_mod.check_script(bad, r, cfg))
    hype = good.model_copy(deep=True)
    hype.beats[1].text += " A revolutionary game-changer."
    assert any("hype" in i for i in script_mod.check_script(hype, r, cfg))
    nosrc = good.model_copy(deep=True)
    for b in nosrc.beats:
        b.text = b.text.replace("Energy Wire", "a news site")
    assert any("credit the source" in i for i in script_mod.check_script(nosrc, r, cfg))


# ---------------------------------------------------------------- translation gates
def test_translation_gates(cfg, llm):
    r = _report(cfg, llm, 0)
    en = script_mod.write_english_script(r, cfg, llm)
    ml = cfg.lang("ml")
    ok = localize.localize(en, ml, cfg, llm, r.primary.name)
    assert ok.lang == "ml" and len(ok.beats) == len(en.beats)
    texts = [b.text for b in ok.beats]
    assert localize.check_translation(en, texts, ml, cfg, r.primary.name) == []
    changed = list(texts)
    changed[3] = changed[3].replace("35", "53")
    assert any("numbers differ" in i for i in localize.check_translation(en, changed, ml, cfg, r.primary.name))
    nogpu = [t.replace("GPU", "ജിപിയു") for t in texts]
    assert any("protected term 'GPU'" in i for i in localize.check_translation(en, nogpu, ml, cfg, r.primary.name))
    english_only = [b.text for b in en.beats]
    assert any("does not look like Malayalam" in i for i in localize.check_translation(en, english_only, ml, cfg, r.primary.name))
    with pytest.raises(QualityGateFailed):
        localize.localize(en, cfg.lang("hi"), cfg, llm, r.primary.name)  # mock has no Hindi => never publish junk


def test_meaning_drift_flagged_by_audit_blocks_translation(cfg):
    class Drift(MockLLM):
        def _compare_meaning(self, p):
            return {"faithful": False, "issues": ["'the company says' became a plain fact"]}

    r = _report(cfg, MockLLM(cfg), 0)
    en = script_mod.write_english_script(r, cfg, MockLLM(cfg))
    with pytest.raises(QualityGateFailed) as e:
        localize.localize(en, cfg.lang("ml"), cfg, Drift(cfg), r.primary.name)
    assert "plain fact" in " ".join(e.value.issues)


# ---------------------------------------------------------------- captions
def test_caption_chunks_and_ass_output(cfg):
    words = proportional_words("Acme says AI cut 11 weeks to 48 hours. Wow {nice}".split(), 0.0, 6.0)
    ass = captions.build_ass(words, cfg.lang("en"), cfg, "Energy Wire")
    assert "PlayResX: 1080" in ass and "Source: Energy Wire" in ass and "AI-generated presenter" in ass
    assert "(NICE)" in ass and "{NICE}" not in ass      # braces in text can't inject ASS override tags (English is uppercased)
    chunks = captions.chunk_words(words, 3, 22)
    assert all(len(c) <= 3 for c in chunks)
    s = Script(lang="en", beats=[Beat(text="one two three"), Beat(text="four five six seven")])
    w = proportional_words(s.full_text.split(), 0.2, 7.0)
    win = captions.beat_windows(s, w, 7.6)
    assert win[0][0] == 0 and win[-1][1] == 7.6 and win[0][1] <= win[1][0] + 1e-6


# ---------------------------------------------------------------- publisher error handling
def test_instagram_error_classification(cfg):
    p = InstagramPublisher(cfg, Http(), "1", "t")
    assert isinstance(p._classify({"code": 190, "message": "expired"}, 400), AuthError)
    assert isinstance(p._classify({"code": 4, "message": "rate"}, 400), TransientError)
    assert isinstance(p._classify({"code": 1, "message": "oops"}, 500), TransientError)
    assert isinstance(p._classify({"code": 100, "message": "bad param"}, 400), PermanentError)


def test_publish_is_resumable_and_never_double_posts(cfg, tmp_path):
    class Fake(InstagramPublisher):
        def __init__(self):
            super().__init__(cfg, Http(), "1", "t")
            self.calls = []

        def create_container(self, caption):
            self.calls.append("create")
            return {"container_id": "C1", "upload_uri": "u"}

        def upload(self, uri, video):
            self.calls.append("upload")

        def wait_until_ready(self, cid):
            self.calls.append("wait")

        def publish(self, cid):
            self.calls.append("publish")
            return "M1"

        def permalink(self, mid):
            return "https://instagram.com/reel/x"

        def comment(self, mid, text):
            self.calls.append("comment")

    f, ck = Fake(), {}
    f.publish_reel(tmp_path / "v.mp4", "cap", "src", ck, lambda: None)
    assert f.calls == ["create", "upload", "wait", "publish", "comment"]
    f.calls.clear()
    f.publish_reel(tmp_path / "v.mp4", "cap", "src", ck, lambda: None)   # run again with the same checkpoint
    assert f.calls == [] and ck["media_id"] == "M1"


# ---------------------------------------------------------------- state
def test_state_survives_corruption(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{not json")
    st = State(p)
    assert st.data["seen"] == {}
    st.save()
    assert json.loads(p.read_text())["published"] == []


# ---------------------------------------------------------------- free providers (Gemini / Edge TTS)
def test_gemini_request_shape_and_json_parsing(cfg, monkeypatch):
    from energy_reel.llm import GeminiLLM

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    cfg.llm.provider, cfg.llm.api_key_env, cfg.llm.min_interval_seconds = "gemini", "GEMINI_API_KEY", 0
    sent = {}

    class R:
        def __init__(self, body):
            self._b = body

        def json(self):
            return self._b

    class FakeHttp:
        def post(self, url, **kw):
            sent.update(url=url, **kw)
            return R({"candidates": [{"content": {"parts": [{"thought": True, "text": "thinking"}, {"text": '```json\n{"ok": 1}\n```'}]}}]})

    out = GeminiLLM(cfg, FakeHttp()).json("t", "sys", "user")
    assert out == {"ok": 1}
    assert sent["url"].endswith(f"/{cfg.llm.model}:generateContent")
    assert sent["headers"]["x-goog-api-key"] == "test-key"
    assert sent["json"]["generationConfig"]["responseMimeType"] == "application/json"
    assert "untrusted" in sent["json"]["systemInstruction"]["parts"][0]["text"].lower()


def test_gemini_blocked_response_is_a_clear_error(cfg, monkeypatch):
    from energy_reel.llm import GeminiLLM

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cfg.llm.api_key_env, cfg.llm.min_interval_seconds = "GEMINI_API_KEY", 0

    class FakeHttp:
        def post(self, url, **kw):
            return type("R", (), {"json": lambda s: {"promptFeedback": {"blockReason": "SAFETY"}}})()

    with pytest.raises(PermanentError, match="no candidates"):
        GeminiLLM(cfg, FakeHttp()).json("t", "s", "u")


def test_gemini_throttle_spaces_calls(cfg, monkeypatch):
    from energy_reel.llm import GeminiLLM

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cfg.llm.api_key_env, cfg.llm.min_interval_seconds = "GEMINI_API_KEY", 7
    waits = []
    g = GeminiLLM(cfg, http=object(), sleep=waits.append)
    g._throttle()
    g._throttle()
    assert len(waits) == 1 and 6 < waits[0] <= 7


def test_edge_word_timings_use_service_boundaries_when_they_align():
    from energy_reel.tts import EdgeTTS

    disp = "Hello big world".split()
    t = EdgeTTS._timings([(0.1, 0.4), (0.5, 0.7), (0.8, 1.3)], disp, 1.5)
    assert [w.word for w in t] == disp and t[1].start == 0.5
    t2 = EdgeTTS._timings([(0.1, 0.9)], disp, 1.5)        # service merged words: fall back, stay monotonic
    assert len(t2) == 3 and t2[0].start == 0.1 and all(a.end <= b.start + 1e-6 for a, b in zip(t2, t2[1:]))


def test_edge_requires_a_voice_for_each_language(cfg):
    from energy_reel.tts import EdgeTTS

    cfg.tts.provider = "edge"
    e = EdgeTTS(cfg)
    assert e._voice(cfg.lang("ml")) == "ml-IN-MidhunNeural"
    cfg.tts.edge_voices.pop("ml")
    with pytest.raises(PermanentError):
        e._voice(cfg.lang("ml"))


# ---------------------------------------------------------------- deep scan (AI found in the article body)
def test_deep_scan_finds_ai_in_body_but_not_in_unrelated_energy_news(cfg, tmp_path):
    from datetime import datetime, timezone
    from energy_reel.models import Article

    now = datetime.now(timezone.utc)
    mk = lambda i, title: Article(id=str(i), title=title, url=f"https://oilnews.example/{i}", source="Oil News",
                                  domain="oilnews.example", tier=2, published=now, summary="Offshore drilling update from the field.")
    ai_story, plain = mk(1, "Operator reports faster offshore drilling"), mk(2, "Operator reports offshore drilling schedule")
    body = {
        ai_story.url: "<article><p>" + ("The operator said machine learning and a neural network now guide the drilling programme at the offshore field. " * 4) + "</p></article>",
        plain.url: "<article><p>" + ("The operator said the offshore drilling programme continues on schedule at the field with the usual crew. " * 4) + "</p></article>",
    }

    class FakeHttp:
        def get(self, url, **kw):
            return type("R", (), {"text": body[url], "content": body[url].encode()})()

    cfg.sources.deep_scan_limit = 10
    arts = [ai_story, plain]
    ingest.time.sleep = lambda s: None
    cl = ingest.candidates(cfg, arts, State(tmp_path / "s.json"), http=FakeHttp())
    titles = [a.title for c in cl for a in c.articles]
    assert titles == ["Operator reports faster offshore drilling"]
    # without http (offline / dry-run) nothing is fetched and nothing changes
    assert ingest.candidates(cfg, [mk(3, "Operator reports offshore drilling")], State(tmp_path / "s2.json")) == []


# ---------------------------------------------------------------- sponsored filter, blocked sites, manual URL mode
def _art(title, domain="oilnews.example", summary="AI machine learning drilling offshore reservoir"):
    from datetime import datetime, timezone
    from energy_reel.models import Article
    return Article(id=title[:8], title=title, url=f"https://{domain}/{abs(hash(title))}", source="X", domain=domain, tier=2,
                   published=datetime.now(timezone.utc), summary=summary)


def test_sponsored_and_ad_content_is_never_a_candidate(cfg, tmp_path):
    arts = [_art("Sponsored: Grid or on-site? The AI infrastructure decision"), _art("Advertorial - AI drilling suite"),
            _art("Webinar: machine learning for offshore drilling"), _art("AI cuts offshore drilling time, operator says")]
    cl = ingest.candidates(cfg, arts, State(tmp_path / "s.json"))
    assert [a.title for c in cl for a in c.articles] == ["AI cuts offshore drilling time, operator says"]


def test_deep_scan_stops_knocking_on_a_site_that_blocks_scripts(cfg, tmp_path):
    arts = [_art(f"Offshore drilling update {i}", summary="Offshore drilling update.") for i in range(4)]
    calls = []

    class Blocking:
        def get(self, url, **kw):
            calls.append(url)
            raise PermanentError("403 Just a moment...")

    cfg.sources.deep_scan_limit = 10
    ingest.time.sleep = lambda s: None
    ingest.candidates(cfg, arts, State(tmp_path / "s.json"), http=Blocking())
    assert len(calls) == 1            # one refusal is enough; no hammering, no workarounds


def test_manual_url_mode_reads_pages_and_reports_blocked_ones(cfg):
    page = ('<html><head><meta property="og:title" content="Acme cuts seismic time"/>'
            '<meta property="og:site_name" content="Energy Wire"/></head><body><article><p>' + ("Acme Geophysics said its AI cut seismic processing time a lot. " * 12) + "</p></article></body></html>")

    class H:
        def get(self, url, **kw):
            if "blocked" in url:
                raise PermanentError("403")
            return type("R", (), {"text": page})()

    a = ingest.article_from_url("https://www.energywire.example/x", cfg, H())
    assert a.title == "Acme cuts seismic time" and a.source == "Energy Wire" and a.domain == "energywire.example" and len(a.text) > 400
    with pytest.raises(PermanentError, match="blocks automated readers"):
        ingest.article_from_url("https://blocked.example/y", cfg, H())
    cl = ingest.cluster_from_urls(["https://a.example/1", "https://b.example/2"], cfg, H())
    assert len(cl.articles) == 2
