"""Stage 2: fact-check a candidate story before a single word of script is written.

Defence in depth (an LLM is never the only gate):
  1. Claims must carry a VERBATIM evidence quote found in the primary article (anti-hallucination).
  2. Every number in a claim must appear in its evidence quote.
  3. Corroboration must come from an INDEPENDENT outlet (different domain, not a syndicated copy).
  4. A corroborating quote must also be verbatim in that outlet's text, and contain the claim's numbers.
  5. Any contradiction between outlets rejects the story.
  6. Numeric / promotional claims never stand on a single source.
"""
from __future__ import annotations

import json
import logging
from typing import List

from .config import Config
from .errors import StoryRejected
from .http import Http
from .ingest import ensure_text
from .llm import LLM
from .models import Article, Claim, Cluster, Corroboration, FactCheckReport, SourceRef
from .textutil import jaccard, numbers_in, quote_in_text, shingles

log = logging.getLogger("energy_reel")

SYS_EXTRACT = (
    "You are a meticulous fact-checker for an energy-technology news desk. "
    "From the article, extract atomic, independently checkable factual claims that matter for a short explainer. "
    "Rules: one claim per sentence; each claim must be self-contained (who/what/number). "
    "`evidence` must be an EXACT verbatim quote (max 300 chars) copied from the article that supports the claim. "
    "`attribution` = who asserts it (e.g. 'the company', 'the researchers', 'the regulator', 'an independent expert', "
    "or 'the outlet' when reported as plain fact). `promotional` = true for vendor marketing/performance claims. "
    "`kind` in numeric|event|technical|attribution. Do not infer or add facts that are not in the article.\n"
    'Return {"claims":[{"id":"c1","text":"...","kind":"...","attribution":"...","promotional":false,"evidence":"..."}]}'
)

SYS_VERIFY = (
    "You verify claims against ONE other article. For each claim decide: "
    "'supports' (the article states the same fact, including the same numbers), "
    "'contradicts' (it states something incompatible), or 'not_mentioned'. "
    "For supports/contradicts give an EXACT verbatim quote from the article. Being merely related is NOT support. "
    "Different numbers = contradicts only if they describe the same quantity; otherwise not_mentioned.\n"
    'Return {"results":[{"id":"c1","verdict":"supports|contradicts|not_mentioned","quote":"..."}]}'
)

SYS_SELECT = (
    "You are the editor of a short-form video channel about AI in energy exploration (seismic imaging, autonomous "
    "drilling, geothermal mapping, grid-scale storage). Rank candidate stories by (1) genuine technical substance, "
    "(2) audience interest, (3) fit with those topics. Drop opinion pieces, stock-market commentary and thin press-release fluff. "
    'Return {"order":["<cluster id>",...best first...],"reasons":{"<cluster id>":"one line"}}'
)


def editor_rank(clusters: List[Cluster], llm: LLM) -> List[Cluster]:
    """Let the LLM re-order the heuristically ranked clusters; unknown ids are ignored, missing ones keep order."""
    if len(clusters) <= 1:
        return clusters
    summary = [
        {"id": c.id, "score": c.score, "outlets": sorted({a.source for a in c.articles}), "title": c.articles[0].title,
         "blurb": c.articles[0].summary[:240]}
        for c in clusters[:8]
    ]
    try:
        data = llm.json("select_story", SYS_SELECT, json.dumps(summary, ensure_ascii=False), payload={"clusters": summary})
        by_id = {c.id: c for c in clusters}
        ordered = [by_id[i] for i in data.get("order", []) if i in by_id]
        ordered += [c for c in clusters if c not in ordered]
        return ordered
    except Exception as e:
        log.warning("editor ranking failed (%s); keeping heuristic order", e)
        return clusters


def _extract(primary: Article, cfg: Config, llm: LLM) -> List[Claim]:
    n = cfg.factcheck.max_claims_extracted
    user = f"Extract up to {n} claims.\n<article source=\"{primary.source}\">\n{primary.text}\n</article>"
    data = llm.json("extract_claims", SYS_EXTRACT, user, payload={"article_text": primary.text, "max_claims": n})
    claims: List[Claim] = []
    for raw in data.get("claims", [])[:n]:
        text, ev = str(raw.get("text", "")).strip(), str(raw.get("evidence", "")).strip()
        if not text or not quote_in_text(ev, primary.text):
            log.info("dropping claim without verbatim evidence: %.80s", text)
            continue
        if not set(numbers_in(text)) <= set(numbers_in(ev)):
            log.info("dropping claim whose numbers are not in its evidence: %.80s", text)
            continue
        kind = raw.get("kind") if raw.get("kind") in ("numeric", "event", "technical", "attribution") else "event"
        if numbers_in(text):
            kind = "numeric"
        claims.append(
            Claim(
                id=f"c{len(claims) + 1}",
                text=text,
                kind=kind,
                attribution=str(raw.get("attribution") or "the outlet"),
                promotional=bool(raw.get("promotional", False)),
                evidence=ev,
            )
        )
    return claims


def _verify_against(claims: List[Claim], other: Article, llm: LLM) -> None:
    user = (
        "Claims:\n" + json.dumps([{"id": c.id, "text": c.text} for c in claims], ensure_ascii=False)
        + f"\n\n<article source=\"{other.source}\">\n{other.text}\n</article>"
    )
    data = llm.json(
        "verify_claims", SYS_VERIFY, user,
        payload={"claims": [{"id": c.id, "text": c.text} for c in claims], "article_text": other.text},
    )
    by_id = {r.get("id"): r for r in data.get("results", [])}
    for c in claims:
        r = by_id.get(c.id, {})
        verdict, quote = r.get("verdict", "not_mentioned"), str(r.get("quote", ""))
        if verdict in ("supports", "contradicts") and not quote_in_text(quote, other.text):
            log.info("claim %s: '%s' verdict from %s lacks a verbatim quote; ignored", c.id, verdict, other.source)
            verdict = "not_mentioned"
        if verdict == "supports" and c.kind == "numeric" and not set(numbers_in(c.text)) <= set(numbers_in(quote)):
            verdict = "not_mentioned"
        if verdict not in ("supports", "contradicts"):
            verdict = "not_mentioned"
        c.corroborations.append(
            Corroboration(source=other.source, domain=other.domain, url=other.url, verdict=verdict, quote=quote if verdict != "not_mentioned" else "")
        )


def _grade(claims: List[Claim], primary: Article, cfg: Config) -> None:
    fc = cfg.factcheck
    for c in claims:
        supports = [x for x in c.corroborations if x.verdict == "supports"]
        if any(x.verdict == "contradicts" for x in c.corroborations):
            c.status = "contradicted"
        elif len(supports) + 1 >= fc.min_independent_sources:
            c.status = "verified"
        elif fc.allow_single_tier1 and primary.tier == 1 and c.kind != "numeric" and not c.promotional:
            c.status = "single_source"
        else:
            c.status = "unverified"


def run_factcheck(cluster: Cluster, cfg: Config, llm: LLM, http: Http) -> FactCheckReport:
    fc = cfg.factcheck
    arts = sorted(cluster.articles, key=lambda a: (a.tier, -len(a.text)))[: fc.max_articles]
    for a in arts:
        ensure_text(a, http)
    arts = [a for a in arts if len(a.text) >= fc.min_text_chars]
    if not arts:
        raise StoryRejected("no article had enough readable text to fact-check")
    arts.sort(key=lambda a: (a.tier, -len(a.text)))
    primary = arts[0]

    # Independent = different outlet AND not a syndicated/rewritten copy of the primary.
    p_sh = shingles(primary.text)
    independent, syndicated = [], []
    for a in arts[1:]:
        same_origin = a.domain == primary.domain or jaccard(p_sh, shingles(a.text)) >= fc.syndication_similarity
        (syndicated if same_origin else independent).append(a)
    reasons: List[str] = []
    if syndicated:
        reasons.append("not independent (same domain or copied text): " + ", ".join(a.source for a in syndicated))

    claims = _extract(primary, cfg, llm)
    if not claims:
        raise StoryRejected("no claim with verifiable evidence could be extracted")
    for other in independent:
        _verify_against(claims, other, llm)
    _grade(claims, primary, cfg)

    usable = [c for c in claims if c.status in ("verified", "single_source")]
    contradicted = [c for c in claims if c.status == "contradicted"]
    n_verified = sum(1 for c in claims if c.status == "verified")
    passed = True
    if contradicted and fc.reject_on_contradiction:
        passed = False
        reasons.append("outlets contradict each other on: " + "; ".join(c.text[:70] for c in contradicted))
    if len(usable) < fc.min_verified_claims:
        passed = False
        reasons.append(f"only {len(usable)} usable claims (< {fc.min_verified_claims})")
    if n_verified < 1:
        passed = False
        reasons.append("no claim was corroborated by an independent outlet")

    # keep only the strongest claims for scripting (verified first), cap the number
    keep = sorted(usable, key=lambda c: (c.status != "verified", int(c.id[1:])))[: fc.max_claims_used]
    keep_ids = {c.id for c in keep}
    for c in claims:
        if c.status in ("verified", "single_source") and c.id not in keep_ids:
            c.status = "unverified"  # not discarded for being false, just not used; keeps the script focused

    ref = lambda a, role: SourceRef(name=a.source, url=a.url, domain=a.domain, title=a.title, role=role)
    supporting = {
        x.url for c in claims if c.status == "verified" for x in c.corroborations if x.verdict == "supports"
    }
    sources = [ref(primary, "primary")] + [ref(a, "corroborating") for a in independent if a.url in supporting]
    return FactCheckReport(
        cluster_id=cluster.id,
        headline=primary.title,
        primary=ref(primary, "primary"),
        sources=sources,
        claims=claims,
        passed=passed,
        reasons=reasons,
    )
