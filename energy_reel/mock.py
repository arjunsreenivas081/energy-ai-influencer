"""Offline stand-ins used by --dry-run and the test-suite.

The mock LLM is rule-based, NOT a fake "always pass": claim extraction and verification run real
heuristics over the fixture article text, so the programmatic safety nets (verbatim-quote check,
number check, syndication detection, script/number gates) are genuinely exercised.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import Config
from .models import Article
from .state import url_key
from .textutil import content_words, numbers_in, split_sentences

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "dry_run.json"


def load_fixture() -> Dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def fixture_articles() -> List[Article]:
    now = datetime.now(timezone.utc)
    out = []
    for i, it in enumerate(load_fixture()["items"]):
        out.append(
            Article(
                id=url_key(it["url"])[-8:] + str(i),
                title=it["title"],
                url=it["url"],
                source=it["source"],
                domain=it["domain"],
                tier=it["tier"],
                published=now - timedelta(hours=it["hours_ago"]),
                summary=it["summary"],
                text=it["text"],
            )
        )
    return out


class MockLLM:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.fx = load_fixture()

    def json(self, task: str, system: str, user: str, payload: Optional[Dict[str, Any]] = None, max_tokens=None) -> Dict[str, Any]:
        handler = getattr(self, "_" + task, None)
        if handler is None:
            raise NotImplementedError(f"MockLLM has no handler for task '{task}'")
        return handler(payload or {})

    # -- story selection ------------------------------------------------
    def _select_story(self, p):
        ids = [c["id"] for c in p["clusters"]]
        return {"order": ids, "reasons": {i: "mock: heuristic order" for i in ids}}

    # -- fact-check -----------------------------------------------------
    def _extract_claims(self, p):
        claims = []
        for i, s in enumerate(split_sentences(p["article_text"])[: p.get("max_claims", 10)], 1):
            low = s.lower()
            nums = numbers_in(s)
            attribution = "the outlet"
            if "independent" in low:
                attribution = "an independent geophysicist"
            elif "acme" in low or "boremax" in low or "company" in low or "firm" in low:
                attribution = "the company"
            claims.append(
                {
                    "id": f"c{i}",
                    "text": s,
                    "kind": "numeric" if nums else "technical",
                    "attribution": attribution,
                    "promotional": bool(nums) and attribution == "the company",
                    "evidence": s,
                }
            )
        return {"claims": claims}

    def _verify_claims(self, p):
        sentences = split_sentences(p["article_text"])
        results = []
        for c in p["claims"]:
            cn, cw = set(numbers_in(c["text"])), content_words(c["text"])
            best, best_score = None, 0
            for s in sentences:
                sn, sw = set(numbers_in(s)), content_words(s)
                overlap = len(cw & sw)
                if cn:
                    ok = cn <= sn and overlap >= 1
                else:
                    ok = overlap >= 3
                if ok and overlap > best_score:
                    best, best_score = s, overlap
            if best:
                results.append({"id": c["id"], "verdict": "supports", "quote": best})
            else:
                results.append({"id": c["id"], "verdict": "not_mentioned", "quote": ""})
        return {"results": results}

    # -- script ---------------------------------------------------------
    def _write_script(self, p):
        s = self.fx["script_en"]
        return {
            "title": s["title"],
            "hashtags": s["hashtags"],
            "beats": s["beats"],
            "claims_used": [c["id"] for c in p["claims"]],
        }

    # -- localisation ---------------------------------------------------
    def _translate(self, p):
        lang = p["lang"]
        beats = p["beats"]
        canned = self.fx["translations"].get(lang)
        if canned and len(canned) == len(beats):
            return {"beats": [{"text": t} for t in canned]}
        return {"beats": [{"text": f"[{lang}] {b['text']}"} for b in beats]}

    def _backtranslate(self, p):
        return {"back_translation": " ".join(b["text"] for b in p["source_beats"])}

    def _compare_meaning(self, p):
        return {"faithful": True, "issues": []}

    def _shorten(self, p):
        return {"beats": [{"text": b["text"]} for b in p["beats"]]}
