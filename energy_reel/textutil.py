"""Text helpers shared by every stage: number extraction, quote matching, script detection."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Iterable, List, Set

_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
_THOUSANDS_EN = re.compile(r"^\d{1,3}(,\d{3})+$")
_THOUSANDS_IN = re.compile(r"^\d{1,2}(,\d{2})*,\d{3}$")


def ascii_digits(s: str) -> str:
    """Map any Unicode decimal digit (Malayalam, Devanagari, Arabic-Indic...) to ASCII."""
    out = []
    for ch in s:
        if ch.isdigit() and not ch.isascii():
            try:
                out.append(str(unicodedata.decimal(ch)))
                continue
            except ValueError:
                pass
        out.append(ch)
    return "".join(out)


def _canon(tok: str) -> str:
    if "," in tok and "." in tok:
        # 1,234.5 (en) vs 1.234,5 (es): whichever separator comes last is the decimal mark
        if tok.rfind(",") > tok.rfind("."):
            tok = tok.replace(".", "").replace(",", ".")
        else:
            tok = tok.replace(",", "")
    elif "," in tok:
        if _THOUSANDS_EN.match(tok) or _THOUSANDS_IN.match(tok):
            tok = tok.replace(",", "")
        else:
            tok = tok.replace(",", ".")
    elif tok.count(".") > 1:
        tok = tok.replace(".", "")  # 1.234.567 (es thousands)
    try:
        d = Decimal(tok).normalize()
    except InvalidOperation:
        return tok
    s = format(d, "f")
    return s


def numbers_in(text: str) -> List[str]:
    """All numbers in a string, canonicalised ('3,5' and '3.50' -> '3.5'; '1,000' -> '1000')."""
    return [_canon(m.group(0)) for m in _NUM_RE.finditer(ascii_digits(text))]


def numbers_multiset(text: str) -> Counter:
    return Counter(numbers_in(text))


def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    for a, b in (("‘", "'"), ("’", "'"), ("“", '"'), ("”", '"'), ("–", "-"), ("—", "-")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def quote_in_text(quote: str, text: str) -> bool:
    """True if `quote` appears verbatim in `text` (modulo case, whitespace, curly quotes, dashes)."""
    q = norm_text(quote).strip(" .…")
    return len(q) >= 12 and q in norm_text(text)


def split_sentences(text: str) -> List[str]:
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return [p.strip() for p in parts if p.strip()]


def shingles(text: str, n: int = 5) -> Set[str]:
    toks = re.findall(r"\w+", norm_text(text))
    return {" ".join(toks[i : i + n]) for i in range(max(0, len(toks) - n + 1))}


def jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def script_ratio(text: str, regex: str) -> float:
    """Share of letters/marks in `text` that belong to the language's expected script."""
    pat = re.compile(regex)
    total = hits = 0
    for ch in text:
        if unicodedata.category(ch)[0] in ("L", "M"):
            total += 1
            if pat.match(ch):
                hits += 1
    return hits / total if total else 0.0


def sha(s: str, n: int = 16) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:n]


def slug(s: str, n: int = 48) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()
    return s[:n] or "story"


def tokens(text: str) -> List[str]:
    return text.split()


def content_words(text: str, min_len: int = 5) -> Set[str]:
    return {w for w in re.findall(r"[^\W\d_]+", norm_text(text)) if len(w) >= min_len}


def contains_any(text: str, phrases: Iterable[str]) -> List[str]:
    t = norm_text(text)
    return [p for p in phrases if norm_text(p) in t]
