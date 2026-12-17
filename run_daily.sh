#!/usr/bin/env bash
cd "$(dirname "$0")"
mkdir -p output
.venv/bin/python -m energy_reel run "$@" >> output/scheduler.log 2>&1
