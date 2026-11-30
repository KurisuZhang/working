#!/usr/bin/env bash
set -euo pipefail
VIDEO_ROOT="${1:-/data/video-ai}"
source "$VIDEO_ROOT/miniforge3/etc/profile.d/conda.sh"
ENV_PREFIX="$VIDEO_ROOT/miniforge3/envs/video-h3"
if [[ ! -x "$ENV_PREFIX/bin/python" ]]; then
  conda create --prefix "$ENV_PREFIX" python=3.12 -y
fi
[[ -x "$ENV_PREFIX/bin/python" ]] || { echo "环境没有创建在预期路径：$ENV_PREFIX" >&2; exit 1; }
