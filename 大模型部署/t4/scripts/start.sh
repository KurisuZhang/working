#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ===== 1. 生产运行参数（可直接修改，也支持启动前用环境变量覆盖） =====
NAME="${NAME:-qwen38-fp8-dp2}"
IMAGE="${IMAGE:-m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34}"
MODEL_DIR="${MODEL_DIR:-/data/models/Qwen3.8-27B-FP8}"
SERVED_MODEL="${SERVED_MODEL:-qwen3.8-27b}"
API_KEY_FILE="${API_KEY_FILE:-$SCRIPT_DIR/qwen_api.env}"

HOST_BIND="${HOST_BIND:-0.0.0.0}"
PORT="${PORT:-8000}"

TP_SIZE="${TP_SIZE:-4}"
DP_SIZE="${DP_SIZE:-2}"

MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-16}"
MAX_NUM_BATCHED_TOKENS="${MAX_NUM_BATCHED_TOKENS:-8096}"
GPU_MEMORY_UTILIZATION="${GPU_MEMORY_UTILIZATION:-0.92}"

# 1：启用图片与视频多模态；0：纯文本模式
ENABLE_MULTIMODAL="${ENABLE_MULTIMODAL:-1}"
MM_VIDEO_FRAMES="${MM_VIDEO_FRAMES:-8}"

# 0：关闭 MTP；正整数：启用 MTP 推测解码 token 数
MTP_TOKENS="${MTP_TOKENS:-0}"

CACHE_DIR="${CACHE_DIR:-/data/cache/qwen-fp8/native-dp2}"
LOG_DIR="${LOG_DIR:-/data/logs/qwen-fp8}"

# ===== 2. 环境与配置检查 =====
mountpoint -q /data || {
  echo "错误：/data 未挂载，请先检查磁盘与 /etc/fstab" >&2
  exit 1
}

for req_file in config.json model.safetensors.index.json; do
  test -s "$MODEL_DIR/$req_file" || {
    echo "错误：模型目录不完整，缺少 $MODEL_DIR/$req_file" >&2
    exit 1
  }
done

test -s "$API_KEY_FILE" || {
  echo "错误：缺少密钥文件 ${API_KEY_FILE}（请先复制 qwen_api.env.example 并生成随机密钥）" >&2
  exit 1
}

RAW_KEY_LINE=$(grep -E '^VLLM_API_KEY=' "$API_KEY_FILE" | tail -n 1 || true)
KEY_VAL="${RAW_KEY_LINE#VLLM_API_KEY=}"
if [[ -z "$KEY_VAL" || "$KEY_VAL" == "CHANGE_ME_GENERATE_WITH_OPENSSL" ]]; then
  echo "错误：$API_KEY_FILE 中的 VLLM_API_KEY 未配置或仍为占位符" >&2
  exit 1
fi
if [[ "$KEY_VAL" == \"*\" || "$KEY_VAL" == \'*\' ]]; then
  echo "错误：$API_KEY_FILE 中的 VLLM_API_KEY 不要包含引号（docker --env-file 会按字面量读取）" >&2
  exit 1
fi

for n in "$TP_SIZE" "$DP_SIZE" "$PORT" "$MAX_MODEL_LEN" "$MAX_NUM_SEQS" "$MAX_NUM_BATCHED_TOKENS" "$MM_VIDEO_FRAMES"; do
  [[ "$n" =~ ^[1-9][0-9]*$ ]] || {
    echo "错误：并行、端口、上下文和批次参数必须为正整数（当前值：${n}）" >&2
    exit 1
  }
done
(( PORT <= 65535 )) || { echo "错误：PORT 必须在 1..65535 之间" >&2; exit 1; }

[[ "$MTP_TOKENS" =~ ^(0|[1-9][0-9]*)$ ]] || {
  echo "错误：MTP_TOKENS 必须为非负整数" >&2
  exit 1
}

[[ "$ENABLE_MULTIMODAL" == "0" || "$ENABLE_MULTIMODAL" == "1" ]] || {
  echo "错误：ENABLE_MULTIMODAL 必须为 0 或 1" >&2
  exit 1
}

command -v nvidia-smi >/dev/null || { echo "错误：找不到 nvidia-smi" >&2; exit 1; }
GPU_COUNT=$(nvidia-smi --query-gpu=index --format=csv,noheader | wc -l | tr -d ' ')
REQUIRED_GPUS=$((TP_SIZE * DP_SIZE))
if (( GPU_COUNT < REQUIRED_GPUS )); then
  echo "错误：需要 $REQUIRED_GPUS 张 GPU，当前仅检测到 $GPU_COUNT 张" >&2
  exit 1
fi

mkdir -p "$CACHE_DIR" "$LOG_DIR"

if sudo docker container inspect "$NAME" >/dev/null 2>&1; then
  echo "错误：容器 $NAME 已存在。如需修改配置，请先备份日志后执行 stop & rm 再启动。" >&2
  exit 1
fi

# ===== 3. 拼装可选参数 =====
MM_ARGS=()
if [[ "$ENABLE_MULTIMODAL" == "1" ]]; then
  MM_ARGS+=(
    --mm-processor-cache-gb 1
    --limit-mm-per-prompt "{\"image\":{\"count\":2,\"width\":448,\"height\":448},\"video\":{\"count\":1,\"num_frames\":$MM_VIDEO_FRAMES,\"width\":448,\"height\":448}}"
    --media-io-kwargs "{\"video\":{\"num_frames\":$MM_VIDEO_FRAMES}}"
  )
else
  MM_ARGS+=(--language-model-only)
fi

SPEC_ARGS=()
if (( MTP_TOKENS > 0 )); then
  SPEC_ARGS+=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":$MTP_TOKENS}")
fi

echo "========== 启动 Qwen3.8-27B-FP8 =========="
echo "Container   : $NAME"
echo "Topology    : TP=$TP_SIZE x DP=$DP_SIZE ($REQUIRED_GPUS GPUs)"
echo "Context/Seq : MAX_MODEL_LEN=$MAX_MODEL_LEN, MAX_NUM_SEQS=$MAX_NUM_SEQS, BATCHED=$MAX_NUM_BATCHED_TOKENS"
echo "VRAM / MM   : GPU_MEMORY_UTILIZATION=$GPU_MEMORY_UTILIZATION, MULTIMODAL=$ENABLE_MULTIMODAL, MTP=$MTP_TOKENS"
echo "Listen      : ${HOST_BIND}:${PORT} (Bearer Auth via $API_KEY_FILE)"
echo "=========================================="

# ===== 4. 启动容器 =====
sudo docker run -d \
  --name "$NAME" \
  --restart unless-stopped \
  --pull=never \
  --log-driver local \
  --log-opt max-size=50m \
  --log-opt max-file=3 \
  --env-file "$API_KEY_FILE" \
  --runtime=nvidia \
  --gpus all \
  --shm-size=16g \
  -p "${HOST_BIND}:${PORT}:8000" \
  -e CUDA_DEVICE_ORDER=PCI_BUS_ID \
  -e OMP_NUM_THREADS=1 \
  -e HF_HUB_OFFLINE=1 \
  -e TRANSFORMERS_OFFLINE=1 \
  -e HF_HOME=/cache/huggingface \
  -e XDG_CACHE_HOME=/cache \
  -e VLLM_CACHE_ROOT=/cache/vllm \
  -e TRITON_CACHE_DIR=/cache/triton \
  -e NCCL_DEBUG=WARN \
  -e PYTHONUNBUFFERED=1 \
  --mount "type=bind,src=$MODEL_DIR,dst=/model,readonly" \
  --mount "type=bind,src=$CACHE_DIR,dst=/cache" \
  --entrypoint python3 \
  "$IMAGE" \
  -m vllm.entrypoints.cli.main serve /model \
  --served-model-name "$SERVED_MODEL" \
  --host 0.0.0.0 \
  --port 8000 \
  --dtype half \
  --tensor-parallel-size "$TP_SIZE" \
  --data-parallel-size "$DP_SIZE" \
  --data-parallel-size-local "$DP_SIZE" \
  --max-model-len "$MAX_MODEL_LEN" \
  --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION" \
  --max-num-seqs "$MAX_NUM_SEQS" \
  --max-num-batched-tokens "$MAX_NUM_BATCHED_TOKENS" \
  --enable-prefix-caching \
  --enable-chunked-prefill \
  ${MM_ARGS[@]+"${MM_ARGS[@]}"} \
  ${SPEC_ARGS[@]+"${SPEC_ARGS[@]}"} \
  --reasoning-parser qwen3 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --default-chat-template-kwargs '{"enable_thinking":false}'

sudo docker inspect "$NAME" --format '{{json .Config.Cmd}}' > "$LOG_DIR/$NAME-args.json"

echo
echo "容器已提交后台运行：${NAME}（首次无缓存冷启动约需 7–8 分钟，热重启约 2–4 分钟）"
echo "追踪日志：sudo docker logs -f --tail 100 $NAME"
echo "健康检查：curl --noproxy '*' -i --max-time 5 http://127.0.0.1:${PORT}/health"
