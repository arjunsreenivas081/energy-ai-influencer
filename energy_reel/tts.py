"""Stage 5: text-to-speech with word-level timestamps (drives captions, B-roll cuts and lip-sync).

ElevenLabs `with-timestamps` returns per-character timings; we fold them into per-word timings.
The same cloned/chosen voice is reused for every language so the presenter sounds consistent.
"""
from __future__ import annotations

import base64
import logging
import math
import re
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import numpy as np

from .config import Config, LanguageCfg
from .errors import PermanentError, QualityGateFailed, TransientError, with_retry
from .http import Http
from .media import duration
from .models import Script, WordTiming

log = logging.getLogger("energy_reel")


@dataclass
class TTSResult:
    audio_path: Path
    words: List[WordTiming]
    duration: float


def apply_pronunciations(text: str, mapping: dict) -> str:
    """Replace whole tokens (ignoring surrounding punctuation) with spoken-friendly respellings.
    Replacements must be single tokens so word counts stay aligned with the on-screen captions."""
    out = []
    for tok in text.split():
        m = re.match(r"^([\W_]*)(.*?)([\W_]*)$", tok, re.UNICODE)
        pre, core, post = m.groups() if m else ("", tok, "")
        rep = mapping.get(core)
        if rep:
            if re.search(r"\s", rep):
                raise PermanentError(f"pronunciation for '{core}' must be a single token")
            tok = f"{pre}{rep}{post}"
        out.append(tok)
    return " ".join(out)


def words_from_chars(chars: List[str], starts: List[float], ends: List[float], display_words: List[str]) -> List[WordTiming]:
    """Fold character alignment into words. If the provider's word count disagrees with ours
    (rare text normalisation), spread our words proportionally over the spoken span."""
    words, cur, s0, e0 = [], "", None, None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if cur:
                words.append((cur, s0, e0))
                cur, s0 = "", None
            continue
        if s0 is None:
            s0 = s
        cur += ch
        e0 = e
    if cur:
        words.append((cur, s0, e0))
    if len(words) == len(display_words):
        return [WordTiming(word=d, start=float(s), end=float(e)) for d, (_, s, e) in zip(display_words, words)]
    log.warning("alignment word count %d != script word count %d; using proportional timing", len(words), len(display_words))
    t0, t1 = (words[0][1] if words else 0.0), (words[-1][2] if words else 0.0)
    return proportional_words(display_words, t0, t1)


def proportional_words(display_words: List[str], t0: float, t1: float) -> List[WordTiming]:
    weights = [max(1, len(w)) + 2 for w in display_words]
    total = sum(weights)
    out, t = [], t0
    for w, wt in zip(display_words, weights):
        d = (t1 - t0) * wt / total
        out.append(WordTiming(word=w, start=round(t, 3), end=round(t + d, 3)))
        t += d
    return out


class ElevenLabsTTS:
    def __init__(self, cfg: Config, http: Http):
        self.cfg, self.http = cfg, http
        self.key = cfg.secret(cfg.tts.api_key_env)

    def synthesize(self, script: Script, lang: LanguageCfg, out_dir: Path) -> TTSResult:
        voice = lang.voice_id or self.cfg.secret(self.cfg.tts.voice_id_env)
        display = script.full_text.split()
        spoken = apply_pronunciations(script.full_text, self.cfg.tts.pronunciations.get(lang.code, {}))
        r = self.http.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps",
            params={"output_format": "mp3_44100_128"},
            headers={"xi-api-key": self.key, "Content-Type": "application/json"},
            json={
                "text": spoken,
                "model_id": self.cfg.tts.model_id,
                "voice_settings": {
                    "stability": self.cfg.tts.stability,
                    "similarity_boost": self.cfg.tts.similarity_boost,
                    "style": self.cfg.tts.style,
                    "use_speaker_boost": True,
                },
            },
            timeout=180,
        )
        body = r.json()
        audio = out_dir / "voice.mp3"
        audio.write_bytes(base64.b64decode(body["audio_base64"]))
        al = body.get("alignment") or body.get("normalized_alignment")
        dur = duration(audio)
        if al:
            words = words_from_chars(al["characters"], al["character_start_times_seconds"], al["character_end_times_seconds"], display)
        else:
            words = proportional_words(display, 0.0, dur)
        return TTSResult(audio, words, dur)


class EdgeTTS:
    """FREE Microsoft Edge neural voices via the `edge-tts` package (no API key). Gives real word boundaries.
    Unofficial endpoint: fine for a hobby channel, but it can change or rate-limit, so errors are retried."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        try:
            import edge_tts  # noqa: F401
        except ImportError as e:
            raise PermanentError("edge-tts is not installed: run  python -m pip install edge-tts") from e

    def _voice(self, lang: LanguageCfg) -> str:
        v = lang.voice_id or self.cfg.tts.edge_voices.get(lang.code)
        if not v:
            raise PermanentError(f"no Edge voice configured for '{lang.code}' (tts.edge_voices in config.yaml)")
        return v

    @staticmethod
    def _timings(boundaries: list, display: List[str], total: float) -> List[WordTiming]:
        """boundaries: [(start_s, end_s)] from the service. Use them only if they line up 1:1 with our words."""
        if len(boundaries) == len(display):
            return [WordTiming(word=w, start=round(s, 3), end=round(e, 3)) for w, (s, e) in zip(display, boundaries)]
        log.warning("Edge returned %d word boundaries for %d words; using proportional timing", len(boundaries), len(display))
        t0 = boundaries[0][0] if boundaries else 0.0
        t1 = boundaries[-1][1] if boundaries else total
        return proportional_words(display, t0, max(t1, t0 + 0.5))

    def synthesize(self, script: Script, lang: LanguageCfg, out_dir: Path) -> TTSResult:
        import asyncio

        import edge_tts

        display = script.full_text.split()
        spoken = apply_pronunciations(script.full_text, self.cfg.tts.pronunciations.get(lang.code, {}))
        voice = self._voice(lang)
        audio_path = out_dir / "voice.mp3"

        async def go() -> list:
            comm = edge_tts.Communicate(spoken, voice, rate=self.cfg.tts.edge_rate, boundary="WordBoundary")
            bounds, chunks = [], []
            async for ch in comm.stream():
                if ch["type"] == "audio":
                    chunks.append(ch["data"])
                elif ch["type"] == "WordBoundary":
                    s = ch["offset"] / 1e7
                    bounds.append((s, s + ch["duration"] / 1e7))
            if not chunks:
                raise TransientError("Edge TTS returned no audio")
            audio_path.write_bytes(b"".join(chunks))
            return bounds

        def once() -> list:
            try:
                return asyncio.run(go())
            except TransientError:
                raise
            except Exception as e:  # network errors, service hiccups
                raise TransientError(f"Edge TTS failed: {type(e).__name__}: {e}") from e

        bounds = with_retry(once, attempts=4, base=3.0, label="edge tts")
        dur = duration(audio_path)
        return TTSResult(audio_path, self._timings(bounds, display, dur), dur)


class MockTTS:
    """Deterministic 'babble' audio: one tone burst per word, timed by word length. Lets the whole
    pipeline (captions, lip-sync, render) be tested offline. Not intelligible speech."""

    SR = 24000

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def synthesize(self, script: Script, lang: LanguageCfg, out_dir: Path) -> TTSResult:
        display = script.full_text.split()
        rng = np.random.default_rng(7)
        chunks, words, t = [], [], 0.0
        lead = 0.25
        chunks.append(np.zeros(int(lead * self.SR), dtype=np.float32))
        t += lead
        for w in display:
            n_letters = len(re.sub(r"[\W_]", "", w)) or 1
            d = float(np.clip(0.09 + 0.045 * n_letters, 0.16, 0.85))
            f0 = 105 + (sum(map(ord, w)) % 70)
            n = int(d * self.SR)
            x = np.arange(n) / self.SR
            syll = 0.55 + 0.45 * np.abs(np.sin(math.pi * x * (3 + n_letters / 3)))
            env = np.minimum(1, x / 0.02) * np.minimum(1, (d - x) / 0.04) * syll
            wave_ = (np.sin(2 * math.pi * f0 * x) + 0.4 * np.sin(2 * math.pi * 2 * f0 * x) + 0.05 * rng.standard_normal(n))
            chunks.append((0.35 * env * wave_).astype(np.float32))
            words.append(WordTiming(word=w, start=round(t, 3), end=round(t + d, 3)))
            t += d
            gap = 0.28 if re.search(r"[.!?:]$", w) else 0.14 if w.endswith(",") else 0.06
            chunks.append(np.zeros(int(gap * self.SR), dtype=np.float32))
            t += gap
        audio = np.concatenate(chunks)
        path = out_dir / "voice.wav"
        with wave.open(str(path), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(self.SR)
            f.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
        return TTSResult(path, words, len(audio) / self.SR)


def make_tts(cfg: Config, http: Http):
    if cfg.dry_run:
        return MockTTS(cfg)
    if cfg.tts.provider == "edge":
        return EdgeTTS(cfg)
    if cfg.tts.provider == "elevenlabs":
        return ElevenLabsTTS(cfg, http)
    raise PermanentError(f"Unknown TTS provider {cfg.tts.provider}")
