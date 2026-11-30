#!/usr/bin/env bash
set -euo pipefail
KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VIDEO_ROOT="${VIDEO_ROOT:-/data/video-ai}"
exec python3 "$KIT_DIR/videoai.py" --root "$VIDEO_ROOT" run "$@"
