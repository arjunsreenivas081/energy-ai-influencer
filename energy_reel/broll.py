"""Stage 7: B-roll. One clip per script beat, matched by the beat's `broll_query`.

Pexels (portrait stock video, free licence) is the default source. If a search finds nothing, the generic fallback
queries are tried; if the API is down or unconfigured, a generated animated gradient is used so a render never blocks.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set, Tuple

from .config import Config
from .http import Http
from .media import run

log = logging.getLogger("energy_reel")

PALETTES = [("0x0b1b3a", "0x1f5f8b"), ("0x2a1245", "0x9b3d6b"), ("0x06312d", "0x2f8f83"), ("0x3a1d0b", "0xb86b1f"), ("0x101828", "0x475569")]


@dataclass
class Clip:
    path: Path
    query: str
    credit: Optional[str] = None
    generated: bool = False


def _label_font() -> Optional[str]:
    if shutil.which("fc-match"):
        p = subprocess.run(["fc-match", "-f", "%{file}", "DejaVu Sans:bold"], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout and Path(p.stdout).exists():
            return p.stdout
    for cand in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/System/Library/Fonts/Helvetica.ttc"):
        if Path(cand).exists():
            return cand
    return None


class GeneratedBroll:
    """Animated gradient background. With label=True (dry-run) the beat's query is written on it so beat/clip
    alignment can be checked by eye."""

    def __init__(self, cfg: Config, size: Tuple[int, int], label: bool = False):
        self.cfg, self.size, self.label = cfg, size, label
        self.font = _label_font() if label else None

    def make(self, query: str, seconds: float, idx: int, out: Path) -> Clip:
        w, h = self.size
        c0, c1 = PALETTES[idx % len(PALETTES)]
        vf = f"gradients=s={w}x{h}:r={self.cfg.render.fps}:d={seconds:.2f}:c0={c0}:c1={c1}:speed=0.03:seed={idx + 3}"
        cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", vf]
        if self.label and self.font:
            txt = re.sub(r"[^A-Za-z0-9 ]", "", query)[:40]
            cmd += ["-vf", f"drawtext=fontfile={self.font}:text='B-ROLL {idx + 1}  {txt}':fontsize={int(h * 0.025)}:fontcolor=white@0.85:x=(w-text_w)/2:y=h*0.12"]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(out)]
        run(cmd)
        return Clip(out, query, None, True)


class PexelsBroll:
    API = "https://api.pexels.com/videos/search"

    def __init__(self, cfg: Config, http: Http):
        self.cfg, self.http = cfg, http
        self.key = cfg.secret(cfg.broll.api_key_env)
        self.cache = cfg.path(cfg.broll.cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)

    def _search(self, query: str, min_seconds: float, used: Set[int]) -> Optional[Tuple[int, dict, dict]]:
        r = self.http.get(
            self.API, headers={"Authorization": self.key},
            params={"query": query, "orientation": "portrait", "size": "medium", "per_page": 12},
        )
        vids = [v for v in r.json().get("videos", []) if v.get("id") not in used]
        # prefer clips long enough for the beat, then shorter ones (they get looped)
        vids.sort(key=lambda v: (v.get("duration", 0) < min_seconds, -min(v.get("duration", 0), 30)))
        for v in vids:
            files = [f for f in v.get("video_files", []) if f.get("file_type") == "video/mp4" and (f.get("height") or 0) >= (f.get("width") or 0)]
            if not files:
                continue
            good = sorted([f for f in files if (f.get("height") or 0) >= 1280], key=lambda f: f["height"])
            pick = good[0] if good else max(files, key=lambda f: f.get("height") or 0)
            return v["id"], v, pick
        return None

    def get(self, query: str, min_seconds: float, used: Set[int]) -> Optional[Clip]:
        queries = [query] + list(self.cfg.broll.fallback_queries)
        for q in queries:
            try:
                hit = self._search(q, min_seconds, used)
            except Exception as e:
                log.warning("Pexels search '%s' failed: %s", q, e)
                return None  # API trouble: do not hammer it with the fallback queries
            if not hit:
                continue
            vid, meta, f = hit
            path = self.cache / f"pexels_{vid}_{f.get('height')}.mp4"
            if not path.exists():
                try:
                    r = self.http.get(f["link"], stream=True, timeout=120)
                    tmp = path.with_suffix(".part")
                    with open(tmp, "wb") as fh:
                        for chunk in r.iter_content(1 << 20):
                            fh.write(chunk)
                    tmp.rename(path)
                except Exception as e:
                    log.warning("download of Pexels video %s failed: %s", vid, e)
                    continue
            used.add(vid)
            return Clip(path, q, f"Pexels / {meta.get('user', {}).get('name', 'contributor')}")
        return None


def fetch_broll(cfg: Config, http: Http, queries: List[str], windows: List[Tuple[float, float]], size: Tuple[int, int], out_dir: Path) -> List[Clip]:
    gen = GeneratedBroll(cfg, size, label=cfg.dry_run)
    pex = None
    if not cfg.dry_run and cfg.broll.provider == "pexels" and cfg.secret(cfg.broll.api_key_env, required=False):
        pex = PexelsBroll(cfg, http)
    used: Set[int] = set()
    clips: List[Clip] = []
    for i, (q, (s, e)) in enumerate(zip(queries, windows)):
        need = max(1.0, e - s)
        clip = pex.get(q, need, used) if pex else None
        if clip is None:
            clip = gen.make(q, need + 0.5, i, out_dir / f"broll_gen_{i}.mp4")
        clips.append(clip)
    return clips
