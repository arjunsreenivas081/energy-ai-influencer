"""Small ffmpeg/ffprobe helpers shared by the media stages."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import List, Optional

from .errors import PermanentError

log = logging.getLogger("energy_reel")


def run(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 1800) -> subprocess.CompletedProcess:
    log.debug("run: %s", " ".join(str(c) for c in cmd))
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise PermanentError(f"{cmd[0]} timed out after {timeout}s") from e
    except FileNotFoundError as e:
        raise PermanentError(f"{cmd[0]} is not installed") from e
    if p.returncode != 0:
        raise PermanentError(f"{cmd[0]} failed ({p.returncode}): {p.stderr[-1500:]}")
    return p


def probe(path: Path) -> dict:
    p = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    return json.loads(p.stdout)


def duration(path: Path) -> float:
    return float(probe(path)["format"]["duration"])
