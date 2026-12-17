"""Pre-flight diagnostics: catch missing keys/tools/fonts before a run starts (and in CI)."""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import List, Tuple

from .config import Config

Finding = Tuple[str, str]  # (level, message) level in ok|warn|error


def _env(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def diagnose(cfg: Config, publish: bool = True, online: bool = False) -> List[Finding]:
    out: List[Finding] = []

    def add(level: str, msg: str) -> None:
        out.append((level, msg))

    # tools
    for tool in ("ffmpeg", "ffprobe"):
        add("ok" if shutil.which(tool) else "error", f"{tool} {'found' if shutil.which(tool) else 'NOT FOUND (install ffmpeg)'}")
    if shutil.which("ffmpeg"):
        filters = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        for flt in ("ass", "chromakey", "overlay", "loudnorm"):
            ok = f" {flt} " in filters
            add("ok" if ok else "error", f"ffmpeg filter '{flt}' {'available' if ok else 'MISSING (build with libass)'}")

    # config sanity
    if not any(l.code == "en" for l in cfg.languages):
        add("error", "an 'en' language entry is required (it is the master script)")
    if not cfg.sources.feeds:
        add("error", "no news feeds configured")

    # fonts
    fdir = cfg.path(cfg.render.fonts_dir) if cfg.render.fonts_dir else None
    bundled = bool(fdir and fdir.exists() and any(fdir.glob("*.[tToO][tT][fF]")))
    if bundled:
        add("ok", f"fonts found in {cfg.render.fonts_dir} (used for captions)")
    elif not shutil.which("fc-match"):
        add("warn", f"no fonts in '{cfg.render.fonts_dir}'; Hindi/Malayalam captions may show empty boxes. "
                    f"Put NotoSans*.ttf files there (see FREE_SETUP.md)")
    if bundled:
        pass
    elif shutil.which("fc-match"):
        for l in cfg.active_languages():
            got = subprocess.run(["fc-match", "-f", "%{family}", l.font], capture_output=True, text=True).stdout
            if l.font.lower() not in got.lower():
                add("warn", f"font '{l.font}' for {l.code} not installed; will fall back to '{got.split(',')[0]}' "
                            f"(install fonts-noto-core or put the font in render.fonts_dir)")
            else:
                add("ok", f"font '{l.font}' available for {l.code}")

    if cfg.dry_run:
        add("ok", "dry-run: API keys are not required")
        return out

    # secrets
    req = [(cfg.llm.api_key_env, f"LLM ({cfg.llm.provider})")]
    if cfg.tts.provider == "edge":
        try:
            import edge_tts  # noqa: F401
            add("ok", "edge-tts installed (free voices, no key needed)")
        except ImportError:
            add("error", "edge-tts is not installed: run  python -m pip install edge-tts")
        for l in cfg.active_languages():
            if not (l.voice_id or cfg.tts.edge_voices.get(l.code)):
                add("error", f"no Edge voice set for '{l.code}' (tts.edge_voices)")
    elif cfg.tts.provider == "elevenlabs":
        req.append((cfg.tts.api_key_env, "text-to-speech"))
        if not _env(cfg.tts.voice_id_env) and not all(l.voice_id for l in cfg.active_languages()):
            add("error", f"{cfg.tts.voice_id_env} is not set")
    if publish and cfg.publish.enabled:
        req += [(cfg.publish.user_id_env, "Instagram user id"), (cfg.publish.token_env, "Instagram token")]
    for env, what in req:
        add("ok" if _env(env) else "error", f"{env} ({what}) {'set' if _env(env) else 'MISSING'}")
    if cfg.avatar.provider == "heygen":
        ok = _env(cfg.avatar.api_key_env) and _env(cfg.avatar.avatar_id_env)
        add("ok" if ok else "warn", "HeyGen configured" if ok else "HeyGen not configured -> local mascot will be used")
    if cfg.broll.provider == "pexels":
        ok = _env(cfg.broll.api_key_env)
        add("ok" if ok else "warn", "Pexels configured" if ok else "Pexels not configured -> generated backgrounds will be used")
    add("ok" if _env(cfg.alerts.webhook_env) else "warn", "alert webhook " + ("set" if _env(cfg.alerts.webhook_env) else "not set (failures will only be logged)"))
    return out
