"""Stage 9: compose the 9:16 Reel with ffmpeg.

   B-roll (one clip per beat, cover-cropped, slightly darkened)
 + presenter (green-screen keyed, anchored bottom)
 + kinetic ASS captions and source/AI tag
 + voice (loudness-normalised) over an optional, very quiet music bed

then validate the file against Instagram Reels requirements before it is allowed anywhere near the publisher.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Tuple

from .broll import Clip
from .config import Config
from .errors import QualityGateFailed
from .media import probe, run

log = logging.getLogger("energy_reel")

MAX_BYTES = 90 * 1024 * 1024  # stay well below Instagram's upload ceiling


def ff_quote(path) -> str:
    """Quote a filesystem path for use inside an ffmpeg filter graph (Windows 'C:\\dir' contains ':' and '\\')."""
    p = str(path).replace("\\", "/").replace(":", "\\:").replace("'", "'\\''")
    return f"'{p}'"


def output_size(cfg: Config) -> Tuple[int, int]:
    return (540, 960) if cfg.dry_run else (cfg.render.width, cfg.render.height)


def render_reel(
    cfg: Config,
    voice: Path,
    voice_seconds: float,
    avatar: Path,
    clips: List[Clip],
    windows: List[Tuple[float, float]],
    ass_file: Path,
    out_path: Path,
    despill: bool = False,
) -> Path:
    r = cfg.render
    W, H = output_size(cfg)
    total = voice_seconds + r.tail_seconds
    work = out_path.parent

    cmd = ["ffmpeg", "-y", "-v", "error"]
    for clip, (s, e) in zip(clips, windows):
        dur = max(0.5, e - s)
        cmd += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(clip.path.resolve())]
    n = len(clips)
    cmd += ["-i", str(avatar.resolve()), "-i", str(voice.resolve())]
    av_i, voice_i = n, n + 1
    music = cfg.path(r.music_file) if r.music_file else None
    if music and music.exists():
        cmd += ["-stream_loop", "-1", "-i", str(music.resolve())]
        music_i = n + 2
    else:
        music_i = None

    f = []
    for i in range(n):
        f.append(
            f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={r.fps},"
            f"format=yuv420p,setpts=PTS-STARTPTS[v{i}]"
        )
    f.append("".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[bg0]")
    f.append("[bg0]eq=brightness=-0.10:saturation=1.05,vignette=PI/5[bg]")
    off = int(r.avatar_y_offset * W / 1080)
    # despill removes green fringing on real footage (HeyGen) but also desaturates any green-ish colour, so it is
    # only enabled for photoreal avatars, not for the flat-colour local mascot.
    spill = ",format=gbrap,despill=type=green,scale=out_color_matrix=bt709:out_range=tv" if despill else ""
    f.append(
        f"[{av_i}:v]scale={W}:{H}:flags=lanczos,fps={r.fps},format=yuva444p,"
        f"chromakey={r.chroma_key}:{r.chroma_similarity}:{r.chroma_blend}{spill},format=yuva420p[av]"
    )
    f.append(f"[bg][av]overlay=x=0:y={off}:eof_action=repeat:format=auto[comp]")
    fonts = cfg.path(r.fonts_dir) if r.fonts_dir else None
    ass_opts = f"ass={ass_file.name}" + (f":fontsdir={ff_quote(fonts.resolve())}" if fonts and fonts.exists() else "")
    f.append(f"[comp]{ass_opts},format=yuv420p[vout]")

    fade_at = max(0.0, total - 0.4)
    voice_chain = f"[{voice_i}:a]aresample=44100,loudnorm=I=-16:TP=-1.5:LRA=11,apad,atrim=0:{total:.3f}"
    if music_i is not None:
        f.append(voice_chain + "[vo]")
        f.append(f"[{music_i}:a]aresample=44100,volume={r.music_volume}[mu]")
        f.append(f"[vo][mu]amix=inputs=2:duration=first:normalize=0,afade=t=out:st={fade_at:.3f}:d=0.4[aout]")
    else:
        f.append(voice_chain + f",afade=t=out:st={fade_at:.3f}:d=0.4[aout]")

    cmd += [
        "-filter_complex", ";".join(f),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast" if cfg.dry_run else r.preset, "-crf", str(r.crf),
        "-maxrate", "10M", "-bufsize", "20M", "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(r.fps),
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100",
        "-movflags", "+faststart", "-t", f"{total:.3f}", str(out_path.resolve()),
    ]
    run(cmd, cwd=work, timeout=3600)
    return out_path


def validate_reel(path: Path, cfg: Config) -> dict:
    """Instagram Reels: H.264 + AAC, 9:16, 3-90 s (we also enforce our own ~60 s editorial ceiling), < 90 MB."""
    info = probe(path)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    dur = float(info["format"]["duration"])
    size = int(info["format"]["size"])
    issues = []
    if not v or v.get("codec_name") != "h264":
        issues.append("video must be H.264")
    if not a or a.get("codec_name") != "aac":
        issues.append("audio track (AAC) missing")
    if v and abs(v["width"] / v["height"] - 9 / 16) > 0.01:
        issues.append(f"aspect ratio is {v['width']}x{v['height']}, need 9:16")
    if not (3 <= dur <= 90):
        issues.append(f"duration {dur:.1f}s outside 3-90s")
    if dur > cfg.script.max_seconds + cfg.render.tail_seconds + 2:
        issues.append(f"duration {dur:.1f}s exceeds the editorial ceiling")
    if size > MAX_BYTES:
        issues.append(f"file is {size / 1e6:.0f} MB (> {MAX_BYTES / 1e6:.0f} MB)")
    if issues:
        raise QualityGateFailed("rendered Reel failed validation", issues)
    return {"width": v["width"], "height": v["height"], "duration": round(dur, 2), "size_mb": round(size / 1e6, 2)}


def make_cover(video: Path, out: Path, at: float = 1.5) -> Path:
    run(["ffmpeg", "-y", "-v", "error", "-ss", str(at), "-i", str(video), "-frames:v", "1", "-q:v", "3", str(out)])
    return out
