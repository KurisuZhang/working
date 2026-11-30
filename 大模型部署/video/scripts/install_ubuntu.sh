#!/usr/bin/env bash
set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VIDEO_ROOT="${VIDEO_ROOT:-/data/video-ai}"
if [[ "${1:-}" == "--help" ]]; then
  echo 'Ubuntu x86_64 安装：VIDEO_ROOT=/data/video-ai bash scripts/install_ubuntu.sh'
  echo '只检查系统、不安装：bash scripts/install_ubuntu.sh --check-only'
  echo '此脚本不安装驱动、不重启、不下载模型、不启动服务。'
  exit 0
fi
if [[ "$(uname -s)" != Linux || "$(uname -m)" != x86_64 ]]; then
  echo '仅适用于 Ubuntu x86_64；当前系统不会被修改。' >&2
  exit 1
fi
source /etc/os-release
if [[ "${ID:-}" != ubuntu || ( "${VERSION_ID:-}" != 22.04 && "${VERSION_ID:-}" != 24.04 ) ]]; then
  echo '只支持计划中的 Ubuntu 22.04/24.04。' >&2
  exit 1
fi
command -v nvidia-smi >/dev/null || { echo '请先安装支持 6000D 的 NVIDIA 驱动。' >&2; exit 1; }
driver="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -n 1)"
major="${driver%%.*}"
[[ "$major" =~ ^[0-9]+$ && "$major" -ge 580 ]] || { echo "驱动 $driver 不满足 cu130 的 R580 下限。" >&2; exit 1; }
nvidia-smi --query-gpu=index,name,memory.total,driver_version --format=csv
if [[ "${1:-}" == "--check-only" ]]; then
  echo '系统与驱动版本检查通过；尚未检查 PyTorch 或真实生成。'
  exit 0
fi
[[ $# -eq 0 ]] || { echo '未知参数；使用 --help 查看。' >&2; exit 1; }

sudo apt-get update
sudo apt-get install -y git wget ffmpeg build-essential python3-venv
if [[ ! -d "$VIDEO_ROOT" ]]; then
  sudo install -d -o "$(id -un)" "$VIDEO_ROOT"
fi
[[ -w "$VIDEO_ROOT" ]] || { echo "当前用户不能写入 $VIDEO_ROOT，请管理员授予此目录写权限。" >&2; exit 1; }
mkdir -p "$VIDEO_ROOT/downloads" "$VIDEO_ROOT/reports"
if [[ ! -x "$VIDEO_ROOT/miniforge3/bin/conda" ]]; then
  # Upstream checksum assets include the version; the unversioned alias has none.
  miniforge_version=26.9.4-1
  installer="Miniforge3-${miniforge_version}-Linux-x86_64.sh"
  release_url="https://github.com/conda-forge/miniforge/releases/download/${miniforge_version}"
  (
    cd "$VIDEO_ROOT/downloads"
    echo "Miniforge ${miniforge_version} 下载目录：$PWD"
    wget -O "$installer" "$release_url/$installer"
    wget -O "$installer.sha256" "$release_url/$installer.sha256"
    sha256sum -c "$installer.sha256"
    bash "$installer" -b -p "$VIDEO_ROOT/miniforge3"
  )
fi
source "$VIDEO_ROOT/miniforge3/etc/profile.d/conda.sh"
bash "$KIT_DIR/scripts/create_environment.sh" "$VIDEO_ROOT"
conda activate "$VIDEO_ROOT/miniforge3/envs/video-h3"

if [[ ! -e "$VIDEO_ROOT/ComfyUI" ]]; then
  git clone --branch v0.42.1 --depth 1 https://github.com/Comfy-Org/ComfyUI.git "$VIDEO_ROOT/ComfyUI"
fi
current="$(git -C "$VIDEO_ROOT/ComfyUI" rev-parse HEAD)"
expected="$(git -C "$VIDEO_ROOT/ComfyUI" rev-parse 'v0.42.1^{commit}')"
[[ "$current" == "$expected" ]] || { echo '已有 ComfyUI 不是 v0.42.1，拒绝自动切换或覆盖。' >&2; exit 1; }
[[ -z "$(git -C "$VIDEO_ROOT/ComfyUI" status --porcelain)" ]] || { echo '已有 ComfyUI 含修改，拒绝自动更新环境。' >&2; exit 1; }
python -m pip install --upgrade pip
python -m pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu130
python -m pip install -r "$VIDEO_ROOT/ComfyUI/requirements.txt"
python -m pip install huggingface_hub
python -m pip check
python -m pip freeze > "$VIDEO_ROOT/reports/install-resolved-requirements.txt"
python "$KIT_DIR/scripts/gpu_smoke.py" --expected-gpus 8 > "$VIDEO_ROOT/reports/gpu-smoke.json"
echo "环境安装与 GPU 矩阵测试完成；未下载权重、未运行 H3。"
echo "下一步使用本环境运行：python $KIT_DIR/videoai.py --root $VIDEO_ROOT download-models"
