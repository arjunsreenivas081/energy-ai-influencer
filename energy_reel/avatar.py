"""Stage 6: the lip-synced AI presenter.

Every avatar clip is a 9:16 video of the presenter on a pure-green (#00FF00) background; the renderer chroma-keys
it over the B-roll. Two providers:
  * HeyGen  - photoreal/consistent avatar (same avatar_id every day) driven by OUR audio, so voice, captions and
              mouth movement are all in sync.
  * local   - a stylised robot mascot whose mouth follows the audio loudness. Needs no API, so a vendor outage
              degrades the look of the day's Reel instead of cancelling it.
"""
from __future__ import annotations

import logging
import math
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw

from .config import Config
from .errors import PermanentError, PipelineError
from .http import Http
from .media import run

log = logging.getLogger("energy_reel")

GREEN = (0, 255, 0)
W, H, FPS = 540, 960, 24
HEAD_Y = 380  # top of the head canvas in the 540x960 frame


# =============================================================================================== HeyGen
class HeyGenAvatar:
    """HeyGen v2 flow: upload audio asset -> generate video with `voice.type=audio` -> poll -> download.
    Endpoints/fields follow HeyGen's public API as last known; verify against current docs when deploying."""

    def __init__(self, cfg: Config, http: Http):
        self.cfg, self.http = cfg, http
        self.key = cfg.secret(cfg.avatar.api_key_env)
        self.avatar_id = cfg.secret(cfg.avatar.avatar_id_env)

    def generate(self, audio_path: Path, out_path: Path) -> Path:
        h = {"X-Api-Key": self.key}
        mime = "audio/mpeg" if audio_path.suffix == ".mp3" else "audio/wav"
        up = self.http.post("https://upload.heygen.com/v1/asset", headers={**h, "Content-Type": mime}, data=audio_path.read_bytes(), timeout=180)
        asset_id = up.json()["data"]["id"]
        body = {
            "video_inputs": [
                {
                    "character": {"type": "avatar", "avatar_id": self.avatar_id, "avatar_style": "normal"},
                    "voice": {"type": "audio", "audio_asset_id": asset_id},
                    "background": {"type": "color", "value": "#00FF00"},
                }
            ],
            "dimension": {"width": self.cfg.avatar.width, "height": self.cfg.avatar.height},
        }
        r = self.http.post("https://api.heygen.com/v2/video/generate", headers={**h, "Content-Type": "application/json"}, json=body, attempts=2)
        video_id = r.json()["data"]["video_id"]
        log.info("HeyGen video %s submitted", video_id)

        deadline = time.time() + self.cfg.avatar.timeout_minutes * 60
        while time.time() < deadline:
            s = self.http.get("https://api.heygen.com/v1/video_status.get", params={"video_id": video_id}, headers=h).json()["data"]
            status = s.get("status")
            if status == "completed":
                self._download(s["video_url"], out_path)
                return out_path
            if status == "failed":
                raise PipelineError(f"HeyGen rendering failed: {s.get('error')}")
            time.sleep(self.cfg.avatar.poll_seconds)
        raise PipelineError(f"HeyGen did not finish within {self.cfg.avatar.timeout_minutes} minutes")

    def _download(self, url: str, out: Path) -> None:
        r = self.http.get(url, stream=True, timeout=120)
        with open(out, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


# ============================================================================================ local mascot
def _hex(c: str):
    c = c.lstrip("#")
    return tuple(int(c[i : i + 2], 16) for i in (0, 2, 4))


def audio_envelope(audio_path: Path, fps: int, n_frames: int) -> np.ndarray:
    """Per-video-frame loudness 0..1, smoothed with fast attack / slower release (looks like speech)."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(audio_path), "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
        capture_output=True,
    )
    if p.returncode != 0:
        raise PermanentError(f"cannot decode audio for lip-sync: {p.stderr.decode()[-300:]}")
    x = np.frombuffer(p.stdout, dtype=np.float32)
    hop, win = 16000 / fps, int(0.04 * 16000)
    rms = np.zeros(n_frames, dtype=np.float32)
    for i in range(n_frames):
        c = int(i * hop + hop / 2)
        seg = x[max(0, c - win // 2) : c + win // 2]
        rms[i] = float(np.sqrt(np.mean(seg**2))) if len(seg) else 0.0
    ref = np.percentile(rms[rms > 1e-4], 90) if np.any(rms > 1e-4) else 1.0
    raw = np.clip(rms / max(ref, 1e-6), 0, 1.2)
    out, v = np.zeros_like(raw), 0.0
    for i, r in enumerate(raw):
        v = v + (0.65 if r > v else 0.28) * (r - v)
        out[i] = v
    return np.clip(out, 0, 1)


class LocalMascot:
    """'Volt' - a friendly robot presenter drawn with Pillow; mouth opening follows the audio envelope."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.body = self._static_body()

    def _static_body(self) -> Image.Image:
        s = 2
        im = Image.new("RGB", (W * s, H * s), GREEN)
        d = ImageDraw.Draw(im)
        dy = HEAD_Y - 300  # whole character sits lower so captions can live above the head
        d.rounded_rectangle((90 * s, (735 + dy) * s, 450 * s, (1100 + dy) * s), radius=90 * s, fill=_hex("#1B2A49"))
        d.rounded_rectangle((130 * s, (790 + dy) * s, 410 * s, (960 + dy) * s), radius=50 * s, fill=_hex("#2B4170"))
        bolt = [(290, 800), (235, 870), (268, 870), (248, 945), (315, 850), (280, 850)]
        d.polygon([(x * s, (y + dy) * s) for x, y in bolt], fill=_hex("#FFD400"))
        d.rectangle((232 * s, (660 + dy) * s, 308 * s, (745 + dy) * s), fill=_hex("#55627D"))
        return im.resize((W, H), Image.LANCZOS)

    def _head(self, open_: float, blink: float, glow: float) -> Image.Image:
        s = 2
        im = Image.new("RGBA", (420 * s, 440 * s), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        cx = 210 * s
        # antenna + glowing bolt
        d.line((cx, 98 * s, cx, 52 * s), fill=_hex("#8AA0C0"), width=7 * s)
        r = int((22 + 8 * glow) * s)
        d.ellipse((cx - r, 30 * s - r, cx + r, 30 * s + r), fill=(255, 212, 0, 70))
        bolt = [(222, 6), (198, 40), (212, 40), (200, 70), (230, 34), (214, 34)]
        d.polygon([(x * s, y * s) for x, y in bolt], fill=_hex("#FFD400"))
        # ears, head, visor
        d.rounded_rectangle((20 * s, 200 * s, 44 * s, 290 * s), radius=10 * s, fill=_hex("#8AA0C0"))
        d.rounded_rectangle((376 * s, 200 * s, 400 * s, 290 * s), radius=10 * s, fill=_hex("#8AA0C0"))
        d.rounded_rectangle((40 * s, 100 * s, 380 * s, 380 * s), radius=70 * s, fill=_hex("#E9EEF5"), outline=_hex("#B8C4D6"), width=4 * s)
        d.rounded_rectangle((70 * s, 140 * s, 350 * s, 330 * s), radius=55 * s, fill=_hex("#0E1A2E"))
        # eyes
        for ex in (142, 278):
            ry = max(3, 30 * (1 - blink)) * s
            d.ellipse((ex * s - 26 * s, 205 * s - ry, ex * s + 26 * s, 205 * s + ry), fill=_hex("#35E0FF"))
            if blink < 0.5:
                d.ellipse((ex * s - 10 * s, 193 * s - 8 * s, ex * s - 2 * s, 193 * s), fill=(255, 255, 255, 230))
        # cheeks
        for ex in (96, 324):
            d.ellipse((ex * s - 14 * s, 262 * s - 8 * s, ex * s + 14 * s, 262 * s + 8 * s), fill=(214, 96, 128, 255))
        # mouth
        mw = (56 + 34 * open_) * s
        mh = (6 + 44 * open_) * s
        my = 290 * s
        d.rounded_rectangle((cx - mw / 2, my - mh / 2, cx + mw / 2, my + mh / 2), radius=int(min(mh / 2, 24 * s)), fill=_hex("#FF5C7A"))
        return im.resize((420, 440), Image.LANCZOS)

    def generate(self, audio_path: Path, out_path: Path, total_seconds: float) -> Path:
        n = int(math.ceil(total_seconds * FPS))
        env = audio_envelope(audio_path, FPS, n)
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
            "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv", str(out_path),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for i in range(n):
                t = i / FPS
                o = float(env[i])
                phase = t % 3.4
                blink = 1.0 - abs(phase - 3.28) / 0.12 if 3.16 <= phase <= 3.40 else 0.0
                bob = (math.sin(t * 2.1) * 3 + o * 4)
                glow = 0.5 + 0.5 * math.sin(t * 5)
                frame = self.body.copy()
                head = self._head(o, max(0.0, min(1.0, blink)), glow)
                frame.paste(head, (60 + int(math.sin(t * 1.3) * 3), HEAD_Y - int(bob)), head)
                proc.stdin.write(frame.tobytes())
            proc.stdin.close()
            err = proc.stderr.read().decode()
            if proc.wait() != 0:
                raise PermanentError(f"mascot encode failed: {err[-400:]}")
        finally:
            if proc.poll() is None:
                proc.kill()
        return out_path


# ============================================================================================== dispatcher
def build_avatar(
    cfg: Config,
    http: Http,
    audio_path: Path,
    out_dir: Path,
    total_seconds: float,
    alert: Optional[Callable[[str, str, str], None]] = None,
) -> Tuple[Path, str]:
    """Returns (video path, kind) where kind is 'heygen' or 'local'."""
    out = out_dir / "avatar.mp4"
    if not cfg.dry_run and cfg.avatar.provider == "heygen":
        try:
            return HeyGenAvatar(cfg, http).generate(audio_path, out), "heygen"
        except Exception as e:
            if cfg.avatar.fallback != "local":
                raise
            if alert:
                alert("warn", "HeyGen avatar failed - using local mascot fallback", f"{type(e).__name__}: {e}")
            log.warning("HeyGen failed (%s); falling back to local mascot", e)
    return LocalMascot(cfg).generate(audio_path, out, total_seconds), "local"
