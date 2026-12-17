"""Typed configuration (pydantic) + tiny .env loader. Secrets come from the environment only."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .errors import PermanentError


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Persona(_M):
    name: str = "Volt"
    disclosure: str = "AI-generated presenter"
    style_guide: str = ""


class RunCfg(_M):
    output_dir: str = "output"
    state_file: str = "state/state.json"
    lookback_hours: int = 36
    max_story_attempts: int = 4
    lock_ttl_minutes: int = 180


class LanguageCfg(_M):
    code: str
    name: str
    enabled: bool = True
    wps: float = 2.4
    script_regex: str = r"[A-Za-zÀ-ɏ]"
    font: str = "Noto Sans"
    uppercase: bool = False
    voice_id: Optional[str] = None
    ig_user_id_env: Optional[str] = None
    ig_token_env: Optional[str] = None
    glossary: Dict[str, str] = Field(default_factory=dict)
    labels: Dict[str, str] = Field(default_factory=lambda: {"source": "Source", "ai": "AI-generated presenter"})


class Feed(_M):
    name: str
    url: str
    tier: int = 2


class Keywords(_M):
    ai: List[str] = Field(default_factory=list)
    energy: List[str] = Field(default_factory=list)
    boost: List[str] = Field(default_factory=list)


class SourcesCfg(_M):
    cluster_threshold: float = 0.38
    max_per_feed: int = 30
    exclude_title_patterns: List[str] = Field(default_factory=list)
    deep_scan_limit: int = 40     # energy articles whose BODY is read to find AI coverage (0 = off)
    feeds: List[Feed] = Field(default_factory=list)
    keywords: Keywords = Field(default_factory=Keywords)


class FactCheckCfg(_M):
    min_independent_sources: int = 2
    allow_single_tier1: bool = True
    min_verified_claims: int = 3
    max_claims_extracted: int = 10
    max_claims_used: int = 7
    max_articles: int = 4
    min_text_chars: int = 400
    syndication_similarity: float = 0.5
    reject_on_contradiction: bool = True


class ScriptCfg(_M):
    target_seconds: int = 60
    min_seconds: int = 48
    max_seconds: int = 70
    max_attempts: int = 3
    beats_min: int = 5
    beats_max: int = 8
    banned_phrases: List[str] = Field(default_factory=list)


class LLMCfg(_M):
    provider: str = "gemini"            # gemini | groq | openai | anthropic
    model: str = "gemini-2.5-flash"
    max_tokens: int = 8192
    api_key_env: str = "GEMINI_API_KEY"
    base_url: str = ""                  # only for openai-compatible servers
    fallback_models: List[str] = Field(default_factory=list)  # tried in order if the main model name is not found (404)
    min_interval_seconds: float = 8.0   # spacing between calls; keeps free tiers under their requests/minute cap


class TTSCfg(_M):
    provider: str = "edge"              # edge (free) | elevenlabs (paid)
    model_id: str = "eleven_multilingual_v2"
    api_key_env: str = "ELEVENLABS_API_KEY"
    voice_id_env: str = "ELEVENLABS_VOICE_ID"
    stability: float = 0.5
    similarity_boost: float = 0.8
    style: float = 0.2
    edge_voices: Dict[str, str] = Field(default_factory=dict)  # provider=edge: language code -> voice name
    edge_rate: str = "+0%"                                      # speaking speed, e.g. "-5%" or "+8%"
    pronunciations: Dict[str, Dict[str, str]] = Field(default_factory=dict)


class AvatarCfg(_M):
    provider: str = "heygen"
    fallback: str = "local"
    api_key_env: str = "HEYGEN_API_KEY"
    avatar_id_env: str = "HEYGEN_AVATAR_ID"
    width: int = 720
    height: int = 1280
    poll_seconds: int = 10
    timeout_minutes: int = 25


class BrollCfg(_M):
    provider: str = "pexels"
    api_key_env: str = "PEXELS_API_KEY"
    cache_dir: str = "assets/cache/broll"
    credit_in_caption: bool = True
    fallback_queries: List[str] = Field(default_factory=list)


class CaptionCfg(_M):
    words_per_chunk: int = 3
    max_chars: int = 22
    font_size: int = 84
    primary: str = "#FFFFFF"
    accent: str = "#FFD400"
    outline: str = "#000000"
    y: int = 540


class RenderCfg(_M):
    width: int = 1080
    height: int = 1920
    fps: int = 30
    crf: int = 20
    preset: str = "medium"
    tail_seconds: float = 0.6
    music_file: Optional[str] = None
    music_volume: float = 0.07
    avatar_y_offset: int = 0
    chroma_key: str = "0x00FF00"
    chroma_similarity: float = 0.2
    chroma_blend: float = 0.08
    fonts_dir: Optional[str] = None


class PublishCfg(_M):
    enabled: bool = True
    graph_base: str = "https://graph.facebook.com"
    graph_version: str = "v22.0"
    user_id_env: str = "IG_USER_ID"
    token_env: str = "IG_ACCESS_TOKEN"
    share_to_feed: bool = True
    post_sources_comment: bool = True
    max_hashtags: int = 8
    base_hashtags: List[str] = Field(default_factory=list)
    status_poll_seconds: int = 8
    status_timeout_minutes: int = 12
    gap_between_posts_minutes: int = 0


class AlertsCfg(_M):
    webhook_env: str = "ALERT_WEBHOOK_URL"
    healthcheck_env: str = "HEALTHCHECK_URL"
    on_success: bool = True


class Config(_M):
    persona: Persona = Field(default_factory=Persona)
    run: RunCfg = Field(default_factory=RunCfg)
    languages: List[LanguageCfg]
    protected_terms: List[str] = Field(default_factory=list)
    sources: SourcesCfg = Field(default_factory=SourcesCfg)
    factcheck: FactCheckCfg = Field(default_factory=FactCheckCfg)
    script: ScriptCfg = Field(default_factory=ScriptCfg)
    llm: LLMCfg = Field(default_factory=LLMCfg)
    tts: TTSCfg = Field(default_factory=TTSCfg)
    avatar: AvatarCfg = Field(default_factory=AvatarCfg)
    broll: BrollCfg = Field(default_factory=BrollCfg)
    captions: CaptionCfg = Field(default_factory=CaptionCfg)
    render: RenderCfg = Field(default_factory=RenderCfg)
    publish: PublishCfg = Field(default_factory=PublishCfg)
    alerts: AlertsCfg = Field(default_factory=AlertsCfg)

    # runtime-only (not from YAML)
    dry_run: bool = False
    root: Path = Path(".")

    # ---- helpers -------------------------------------------------------
    def lang(self, code: str) -> LanguageCfg:
        for l in self.languages:
            if l.code == code:
                return l
        raise PermanentError(f"Language '{code}' is not configured")

    def active_languages(self, only: Optional[List[str]] = None) -> List[LanguageCfg]:
        langs = [l for l in self.languages if l.enabled]
        if only:
            langs = [l for l in langs if l.code in only]
        return langs

    def path(self, p: str) -> Path:
        pp = Path(p)
        return pp if pp.is_absolute() else self.root / pp

    def secret(self, env_name: str, required: bool = True) -> Optional[str]:
        v = os.environ.get(env_name, "").strip()
        if not v and required:
            raise PermanentError(f"Missing required environment variable {env_name}")
        return v or None

    @classmethod
    def load(cls, path: str = "config.yaml", dry_run: bool = False) -> "Config":
        p = Path(path).resolve()
        with open(p, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        cfg = cls(**data)
        cfg.root = p.parent
        cfg.dry_run = dry_run
        return cfg


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env reader (KEY=VALUE, # comments). Existing environment variables win."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v
