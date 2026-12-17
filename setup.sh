#!/usr/bin/env bash
# One-time setup for macOS / Linux.  Usage:  bash setup.sh
set -e
cd "$(dirname "$0")"
PY=python3.12; command -v $PY >/dev/null || PY=python3
echo "Using $($PY --version)"
$PY -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
command -v ffmpeg >/dev/null || { echo "[!] ffmpeg missing. macOS: brew install ffmpeg   Ubuntu/Debian: sudo apt install ffmpeg"; exit 1; }
[ -f .env ] || cp .env.example .env
echo "== self-test (offline, ~2 min) =="
.venv/bin/python -m energy_reel run --dry-run --langs en,ml
echo "Setup done. Edit .env (paste GEMINI_API_KEY), then follow FREE_SETUP.md step 4."
