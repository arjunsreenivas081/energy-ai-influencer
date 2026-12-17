
"""Stage 3: write the ~60-second English master script from VERIFIED claims only."""
from __future__ import annotations

import json
import logging
import re
from typing import List

from .config import Config
from .errors import QualityGateFailed
from .llm import LLM
from .models import Beat, FactCheckReport, Script
from .textutil import contains_any, numbers_in

log = logging.getLogger("energy_reel")

TARGET_WORDS = "145-155"


SYS_SCRIPT = (
    "You write scripts for a vertical short-form video presented by an AI character. "
    "STRICT RULES: use ONLY the supplied verified claims; never add facts, numbers, names or context from memory. "
    "Every number must appear exactly as in the claims (digits). Attribute company/marketing claims "
    "('the company says', 'according to <outlet>'); claims marked single_source must be explicitly hedged. "
    "Mention the source outlet by name once, near the end. No hype words. "
    "Structure: beat 1 is a hook of at most 14 words that states the news; then 4-6 explanatory beats "
    "(explain any technical term in plain words); the last beat credits the source and invites a follow. "
    "Each beat is 1-2 short spoken sentences. For every beat give `broll_query`: 2-4 concrete, generic, filmable words "
    "(e.g. 'offshore drilling platform') with NO brand or person names. "
    "IMPORTANT LENGTH REQUIREMENT: Write a complete spoken script of 145-155 words. "
    "Do not produce a short summary. Develop every verified claim with useful explanation while staying strictly "
    "within the supplied evidence. Count the spoken words across ALL beats before returning the answer. "
    "If the draft is below 145 words, expand explanations using only the supplied verified claims. "
    "Do not invent details to increase length. "
    "Also return a short `title`, 6-8 relevant `hashtags`, and `claims_used` (ids).\n"
    'Return {"title":"...","hashtags":["#..."],"claims_used":["c1"],"beats":[{"text":"...","broll_query":"..."}]}'
)


def word_bounds(cfg: Config, wps: float):
    return (
        int(cfg.script.min_seconds * wps),
        int(cfg.script.max_seconds * wps),
        int(cfg.script.target_seconds * wps),
    )


def check_script(s: Script, report: FactCheckReport, cfg: Config) -> List[str]:
    issues: List[str] = []
    lang = cfg.lang("en")
    lo, hi, _ = word_bounds(cfg, lang.wps)

    if not (cfg.script.beats_min <= len(s.beats) <= cfg.script.beats_max):
        issues.append(
            f"use {cfg.script.beats_min}-{cfg.script.beats_max} beats (got {len(s.beats)})"
        )

    if any(not b.text.strip() for b in s.beats):
        issues.append("a beat is empty")

    if any(not b.broll_query.strip() for b in s.beats):
        issues.append("every beat needs a broll_query")

    if s.beats and len(s.beats[0].text.split()) > 18:
        issues.append("hook (beat 1) must be at most 14 words")

    if not cfg.dry_run:
        if s.word_count < lo:
            issues.append(
                f"too short: {s.word_count} words, need at least {lo}; "
                "target 145-155 words. Expand explanations using verified claims only."
            )
        if s.word_count > hi:
            issues.append(f"too long: {s.word_count} words, need at most {hi}")

    usable = {c.id: c for c in report.usable_claims}

    if not s.claims_used or any(i not in usable for i in s.claims_used):
        issues.append("claims_used must be a non-empty subset of the verified claim ids")

    allowed = {
        n
        for i in s.claims_used if i in usable
        for n in numbers_in(usable[i].text)
    }

    extra = [n for n in numbers_in(s.full_text) if n not in allowed]

    if extra:
        issues.append(
            f"numbers not present in the verified claims: {sorted(set(extra))}"
        )

    hype = contains_any(s.full_text, cfg.script.banned_phrases)

    if hype:
        issues.append(f"remove hype wording: {hype}")

    if report.primary.name.lower() not in s.full_text.lower():
        issues.append(f"credit the source by name: '{report.primary.name}'")

    return issues


def _clean_tags(tags: List[str], limit: int) -> List[str]:
    out, seen = [], set()

    for t in tags:
        t = "#" + re.sub(r"[^\w]", "", str(t).lstrip("#"))

        if len(t) > 1 and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)

    return out[:limit]


def write_english_script(report: FactCheckReport, cfg: Config, llm: LLM) -> Script:
    lang = cfg.lang("en")
    lo, hi, target = word_bounds(cfg, lang.wps)

    claims = [
        {
            "id": c.id,
            "claim": c.text,
            "attribution": c.attribution,
            "status": c.status,
            "promotional": c.promotional,
        }
        for c in report.usable_claims
    ]

    feedback: List[str] = []
    last_issues: List[str] = []

    for attempt in range(1, cfg.script.max_attempts + 1):
        user = (
            f"Presenter persona: {cfg.persona.name}. Style: {cfg.persona.style_guide}\n"
            f"Source outlet to credit: {report.primary.name}\n"
            f"Story headline: {report.headline}\n"
            f"REQUIRED SCRIPT LENGTH: Aim for {TARGET_WORDS} spoken words.\n"
            f"Absolute allowed range: {lo}-{hi} words.\n"
            f"Target duration: approximately {cfg.script.target_seconds} seconds.\n"
            f"Use {cfg.script.beats_min}-{cfg.script.beats_max} beats.\n"
            "Do not return a brief summary. Give enough explanation to reach the target length.\n"
            "Use only the verified claims below. Never invent facts or repeat information just to add words.\n"
            f"Verified claims:\n{json.dumps(claims, ensure_ascii=False, indent=1)}\n"
        )

        if feedback:
            user += (
                "\nYour previous attempt was rejected. Fix ALL of these issues:\n- "
                + "\n- ".join(feedback)
                + "\nReturn a complete revised script, not a shorter summary."
            )

        data = llm.json(
            "write_script",
            SYS_SCRIPT,
            user,
            payload={"claims": claims, "feedback": feedback},
        )

        script = Script(
            lang="en",
            title=str(data.get("title", report.headline))[:120],
            beats=[
                Beat(
                    text=str(b.get("text", "")).strip(),
                    broll_query=str(b.get("broll_query", "")).strip(),
                )
                for b in data.get("beats", [])
            ],
            hashtags=_clean_tags(data.get("hashtags", []), 12),
            claims_used=[str(i) for i in data.get("claims_used", [])],
        )

        last_issues = check_script(script, report, cfg)

        if not last_issues:
            log.info(
                "script accepted on attempt %d (%d words)",
                attempt,
                script.word_count,
            )
            return script

        log.warning("script attempt %d rejected: %s", attempt, last_issues)
        feedback = last_issues

    raise QualityGateFailed("English script failed quality gates", last_issues)
