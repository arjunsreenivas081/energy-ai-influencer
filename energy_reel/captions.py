"""Stage 8: kinetic captions as an ASS subtitle file (burned in by libass during render).

Words are grouped into short chunks; inside a chunk the word being spoken is highlighted and "pops".
A persistent small tag carries the source credit and the AI-presenter disclosure.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from .config import Config, LanguageCfg
from .models import Script, WordTiming

PLAY_W, PLAY_H = 1080, 1920


def ass_color(hex_rgb: str, alpha: int = 0) -> str:
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper().replace("&H", "&H")


def _inline(hex_rgb: str) -> str:
    h = hex_rgb.lstrip("#")
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()


def _t(sec: float) -> str:
    sec = max(0.0, sec)
    cs = int(round(sec * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _esc(w: str) -> str:
    return w.replace("\\", "").replace("{", "(").replace("}", ")")


def chunk_words(words: List[WordTiming], per_chunk: int, max_chars: int) -> List[List[WordTiming]]:
    chunks: List[List[WordTiming]] = []
    cur: List[WordTiming] = []
    for w in words:
        if cur and (len(cur) >= per_chunk or sum(len(x.word) + 1 for x in cur) + len(w.word) > max_chars):
            chunks.append(cur)
            cur = []
        cur.append(w)
        if re.search(r"[.!?:;]$", w.word):
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def beat_windows(script: Script, words: List[WordTiming], total: float) -> List[Tuple[float, float]]:
    """Time span of every beat, derived from the spoken word timings (beat i owns its own words)."""
    starts, idx = [0.0], 0
    for b in script.beats[:-1]:
        idx += len(b.text.split())
        t = words[min(idx, len(words) - 1)].start - 0.05 if words else starts[-1] + 3
        starts.append(max(t, starts[-1] + 0.8))
    ends = starts[1:] + [total]
    return list(zip(starts, ends))


def build_ass(words: List[WordTiming], lang: LanguageCfg, cfg: Config, source_name: str) -> str:
    c = cfg.captions
    up = (lambda s: s.upper()) if lang.uppercase else (lambda s: s)
    tag = f"{lang.labels.get('source', 'Source')}: {source_name}  •  {lang.labels.get('ai', cfg.persona.disclosure)}"
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {PLAY_W}
PlayResY: {PLAY_H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{lang.font},{c.font_size},{ass_color(c.primary)},&H000000FF,{ass_color(c.outline)},&H64000000,-1,0,0,0,100,100,0,0,1,8,2,5,70,70,0,1
Style: Tag,{lang.font},38,{ass_color('#FFFFFF')},&H000000FF,{ass_color('#000000')},&H64000000,-1,0,0,0,100,100,0,0,1,3,1,7,48,48,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines: List[str] = []
    total_end = words[-1].end + 0.4 if words else 1.0
    lines.append(f"Dialogue: 1,{_t(0)},{_t(total_end)},Tag,,0,0,0,,{{\\an7\\pos(48,64)}}{_esc(tag)}")
    chunks = chunk_words(words, c.words_per_chunk, c.max_chars)
    accent = _inline(c.accent)
    for ci, chunk in enumerate(chunks):
        nxt_start = chunks[ci + 1][0].start if ci + 1 < len(chunks) else float("inf")
        for i, w in enumerate(chunk):
            start = w.start
            end = chunk[i + 1].start if i + 1 < len(chunk) else min(w.end + 0.25, nxt_start)
            if end <= start:
                end = start + 0.08
            parts = []
            for j, x in enumerate(chunk):
                word = _esc(up(x.word))
                if j == i:
                    parts.append(f"{{\\c{accent}\\fscx86\\fscy86\\t(0,110,\\fscx112\\fscy112)}}{word}{{\\r}}")
                else:
                    parts.append(word)
            text = f"{{\\an5\\pos({PLAY_W // 2},{c.y})}}" + " ".join(parts)
            lines.append(f"Dialogue: 0,{_t(start)},{_t(end)},Cap,,0,0,0,,{text}")
    return header + "\n".join(lines) + "\n"
