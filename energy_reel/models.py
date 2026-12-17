"""Data contracts passed between pipeline stages (all JSON-serialisable)."""
from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field


class Article(BaseModel):
    id: str
    title: str
    url: str
    source: str            # outlet display name
    domain: str
    tier: int = 2
    published: Optional[datetime] = None
    summary: str = ""
    text: str = ""


class Cluster(BaseModel):
    id: str
    articles: List[Article]
    score: float = 0.0

    @property
    def domains(self) -> set:
        return {a.domain for a in self.articles}


Verdict = Literal["supports", "contradicts", "not_mentioned"]
ClaimStatus = Literal["pending", "verified", "single_source", "unverified", "contradicted"]


class Corroboration(BaseModel):
    source: str
    domain: str
    url: str
    verdict: Verdict
    quote: str = ""


class Claim(BaseModel):
    id: str
    text: str
    kind: Literal["numeric", "event", "technical", "attribution"] = "event"
    attribution: str = "the outlet"
    promotional: bool = False
    evidence: str = ""
    status: ClaimStatus = "pending"
    corroborations: List[Corroboration] = Field(default_factory=list)


class SourceRef(BaseModel):
    name: str
    url: str
    domain: str
    title: str
    role: Literal["primary", "corroborating"]


class FactCheckReport(BaseModel):
    cluster_id: str
    headline: str
    primary: SourceRef
    sources: List[SourceRef]
    claims: List[Claim]
    passed: bool
    reasons: List[str] = Field(default_factory=list)

    @property
    def usable_claims(self) -> List[Claim]:
        return [c for c in self.claims if c.status in ("verified", "single_source")]


class Beat(BaseModel):
    text: str
    broll_query: str = ""


class Script(BaseModel):
    lang: str
    title: str = ""
    beats: List[Beat]
    hashtags: List[str] = Field(default_factory=list)
    claims_used: List[str] = Field(default_factory=list)

    @property
    def full_text(self) -> str:
        return " ".join(b.text.strip() for b in self.beats)

    @property
    def word_count(self) -> int:
        return len(self.full_text.split())


class WordTiming(BaseModel):
    word: str      # original caption word (not the pronunciation-respelled one)
    start: float
    end: float
