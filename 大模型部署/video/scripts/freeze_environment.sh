#!/usr/bin/env bash
set -euo pipefail
KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VIDEO_ROOT="${VIDEO_ROOT:-/data/video-ai}"
VIDEO_PYTHON="$VIDEO_ROOT/miniforge3/envs/video-h3/bin/python"
snapshot="$VIDEO_ROOT/reports/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$snapshot"
"$VIDEO_PYTHON" -m pip freeze > "$snapshot/requirements-resolved.txt"
git -C "$VIDEO_ROOT/ComfyUI" rev-parse HEAD > "$snapshot/comfyui-commit.txt"
git -C "$VIDEO_ROOT/ComfyUI" status --porcelain > "$snapshot/comfyui-changes.txt"
nvidia-smi -q > "$snapshot/nvidia-smi.txt"
cp "$KIT_DIR/config/models.json" "$KIT_DIR/config/assets.json" "$snapshot/"
"$VIDEO_PYTHON" "$KIT_DIR/videoai.py" --root "$VIDEO_ROOT" verify-models > "$snapshot/model-integrity.json"
if [[ "${1:-}" == "--hash-models" ]]; then
  "$VIDEO_PYTHON" - "$KIT_DIR" "$VIDEO_ROOT" "$snapshot" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from videoai import sha256
root, snapshot = Path(sys.argv[2]), Path(sys.argv[3])
config=json.loads((snapshot/'models.json').read_text())
hashes={name:sha256(root/'models'/name) for name in config['files']}
(snapshot/'model-sha256.json').write_text(json.dumps(hashes,indent=2)+'\n')
PY
fi
echo "已记录环境：$snapshot"
echo '请另行归档实际生成通过的 UI/API JSON、素材、Seed、输出和质量验收记录。'
