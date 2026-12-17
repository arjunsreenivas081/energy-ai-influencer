"""Stage 4: localise the master script without losing technical accuracy.

Gates on every translation (any failure => retry with feedback, then the language is skipped; we never
publish an unverified translation):
  * beat count preserved (keeps B-roll aligned)          * every number preserved (digits, multiset-equal)
  * protected acronyms/terms preserved or glossary-mapped * output is actually in the target script
  * source outlet credited in Latin script                * blind back-translation + meaning comparison by the LLM
"""
from __future__ import annotations

import json
import logging
import re
from typing import List, Optional

from .config import Config, LanguageCfg
from .errors import QualityGateFailed
from .llm import LLM
from .models import Beat, Script
from .textutil import numbers_in, numbers_multiset, script_ratio

log = logging.getLogger("energy_reel")

SYS_TRANSLATE = (
    "You are a technical translator for short spoken video scripts. Translate the beats into the target language so it "
    "sounds natural when spoken aloud by a presenter (not a literal word-for-word rendering). "
    "NON-NEGOTIABLE: keep the same number of beats, in the same order; keep every number as Western digits exactly as in "
    "the source (same decimal and thousands formatting); do not add, remove, soften or strengthen any fact, hedge or "
    "attribution; keep acronyms and the listed protected terms as given (or use the glossary mapping); keep company and "
    "outlet names in Latin script exactly as written; keep units. Technical terms: use the term working engineers "
    "in that language use, otherwise keep the English term and add a short plain explanation only if the source did.\n"
    'Return {"beats":[{"text":"..."}]} with the same length as the input.'
)

SYS_BACK = (
    "Translate this text into English, faithfully and literally. Do not guess what the original English was. "
    'Return {"back_translation":"..."}'
)

SYS_COMPARE = (
    "Compare an ORIGINAL English script with a BACK-TRANSLATION of a localisation. List every material difference: "
    "changed/missing/added numbers, entities, causal claims, technical meaning, hedging or attribution that was lost "
    "('the company says' -> plain fact), and overstated tone. Ignore pure wording/style differences. "
    'Return {"faithful":true|false,"issues":["..."]}. faithful=false if any material difference exists.'
)

SYS_SHORTEN = (
    "Shorten these translated beats so the spoken length drops to the target word count. Same language, same beat count and "
    "order. You may drop the least important detail but must not change any remaining fact, number, hedge or attribution, "
    "and must keep the source credit in the last beat. "
    'Return {"beats":[{"text":"..."}]}'
)


def _term_re(term: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Z0-9])")


def check_translation(
    src: Script, texts: List[str], lang: LanguageCfg, cfg: Config, source_name: str, allow_drop: bool = False
) -> List[str]:
    issues: List[str] = []
    if len(texts) != len(src.beats):
        return [f"expected exactly {len(src.beats)} beats, got {len(texts)}"]
    if any(not t.strip() for t in texts):
        issues.append("a beat is empty")
    tgt = " ".join(t.strip() for t in texts)

    s_nums, t_nums = numbers_multiset(src.full_text), numbers_multiset(tgt)
    if allow_drop:
        added = t_nums - s_nums
        if added:
            issues.append(f"numbers not in the source: {sorted(added.elements())}")
    elif s_nums != t_nums:
        issues.append(f"numbers differ from the source. source={sorted(s_nums.elements())} translation={sorted(t_nums.elements())}")

    for term in cfg.protected_terms:
        if _term_re(term).search(src.full_text):
            alt = lang.glossary.get(term)
            if not (_term_re(term).search(tgt) or (alt and alt in tgt)):
                issues.append(f"protected term '{term}' missing" + (f" (allowed: '{alt}')" if alt else ""))

    ratio = script_ratio(tgt, lang.script_regex)
    if ratio < 0.6:
        issues.append(f"text does not look like {lang.name} (only {ratio:.0%} in the expected script)")
    if source_name.lower() not in tgt.lower():
        issues.append(f"the source outlet '{source_name}' must be credited in Latin script")
    max_words = int(lang.wps * cfg.script.max_seconds * 1.15)
    if len(tgt.split()) > max_words:
        issues.append(f"too long ({len(tgt.split())} words); keep under {max_words}")
    return issues


def _llm_audit(src: Script, texts: List[str], lang: LanguageCfg, llm: LLM) -> List[str]:
    back = llm.json(
        "backtranslate", SYS_BACK, " ".join(texts),
        payload={"source_beats": [{"text": b.text} for b in src.beats], "target_beats": texts},
    ).get("back_translation", "")
    verdict = llm.json(
        "compare_meaning", SYS_COMPARE,
        f"ORIGINAL:\n{src.full_text}\n\nBACK-TRANSLATION ({lang.name}->English):\n{back}",
        payload={"source_beats": [{"text": b.text} for b in src.beats], "back_translation": back},
    )
    return [] if verdict.get("faithful") is True else [str(i) for i in verdict.get("issues", ["meaning drift detected"])] or ["meaning drift detected"]


def localize(
    src: Script,
    lang: LanguageCfg,
    cfg: Config,
    llm: LLM,
    source_name: str,
    attempts: int = 3,
) -> Script:
    if lang.code == src.lang:
        return src
    target_words = int(lang.wps * cfg.script.target_seconds)
    feedback: List[str] = []
    issues: List[str] = []
    for attempt in range(1, attempts + 1):
        user = (
            f"Target language: {lang.name} ({lang.code}). Aim for about {target_words} words in total.\n"
            f"Protected terms (keep as is): {cfg.protected_terms}\n"
            f"Glossary overrides for this language: {json.dumps(lang.glossary, ensure_ascii=False)}\n"
            f"Source outlet (keep in Latin script): {source_name}\n"
            f"Beats to translate:\n{json.dumps([{'text': b.text} for b in src.beats], ensure_ascii=False, indent=1)}"
        )
        if feedback:
            user += "\n\nYour previous translation was rejected. Fix ALL of these:\n- " + "\n- ".join(feedback)
        data = llm.json(
            "translate", SYS_TRANSLATE, user,
            payload={"lang": lang.code, "beats": [{"text": b.text} for b in src.beats], "feedback": feedback},
        )
        texts = [str(b.get("text", "")).strip() for b in data.get("beats", [])]
        issues = check_translation(src, texts, lang, cfg, source_name)
        if not issues:
            issues = _llm_audit(src, texts, lang, llm)
        if not issues:
            log.info("%s translation accepted on attempt %d", lang.code, attempt)
            return Script(
                lang=lang.code,
                title=src.title,
                beats=[Beat(text=t, broll_query=src.beats[i].broll_query) for i, t in enumerate(texts)],
                hashtags=src.hashtags,
                claims_used=src.claims_used,
            )
        log.warning("%s translation attempt %d rejected: %s", lang.code, attempt, issues)
        feedback = issues
    raise QualityGateFailed(f"{lang.code} translation failed quality gates", issues)


def shorten(
    current: Script, src: Script, lang: LanguageCfg, cfg: Config, llm: LLM, source_name: str, target_ratio: float
) -> Script:
    """Condense an over-long localisation (measured from real audio duration) and re-run the safety gates."""
    words = current.word_count
    target = max(10, int(words * target_ratio))
    data = llm.json(
        "shorten", SYS_SHORTEN,
        f"Language: {lang.name}. Current words: {words}. Target words: about {target}.\n"
        f"Beats:\n{json.dumps([{'text': b.text} for b in current.beats], ensure_ascii=False, indent=1)}",
        payload={"beats": [{"text": b.text} for b in current.beats]},
    )
    texts = [str(b.get("text", "")).strip() for b in data.get("beats", [])]
    issues = check_translation(src, texts, lang, cfg, source_name, allow_drop=True)
    if issues:
        raise QualityGateFailed(f"{lang.code} shortened script failed gates", issues)
    return Script(
        lang=lang.code, title=current.title,
        beats=[Beat(text=t, broll_query=current.beats[i].broll_query) for i, t in enumerate(texts)],
        hashtags=current.hashtags, claims_used=current.claims_used,
    )
