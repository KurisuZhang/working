#!/usr/bin/env bash
set -euo pipefail

# ===== 1. 所有配置集中在这里 =====
# MTP 开关：1 开启，0 关闭；修改后需重新创建容器才能生效。
ENABLE_MTP=1
MTP_TOKENS=1  # 开启时的推测 token 数量，可改为 2 进行对比。

NAME="qwen38-int8-dp2"

IMAGE="m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34"
MODEL_DIR="/data/models/Qwen3.8-27B-INT8-W8A8"
SERVED_MODEL="qwen3.8-27b"

# 可以直接填写，也可以在运行前 export VLLM_API_KEY=...
VLLM_API_KEY="${VLLM_API_KEY:-请填入你的API_KEY}"

TP_SIZE=4
DP_SIZE=2

MAX_MODEL_LEN=65536
MAX_NUM_SEQS=16
MAX_NUM_BATCHED_TOKENS=16384
GPU_MEMORY_UTILIZATION=0.92

# 1：启用图片和视频；0：纯文本
ENABLE_MULTIMODAL=1
MM_VIDEO_FRAMES=8

CACHE_DIR="/data/cache/qwen-int8/native-dp2"
LOG_DIR="/data/logs/qwen-int8"

# ===== 2. 环境检查 =====
: "${MODEL_DIR:?未设置 MODEL_DIR}"
: "${IMAGE:?未设置 IMAGE}"
: "${SERVED_MODEL:?未设置 SERVED_MODEL}"
: "${VLLM_API_KEY:?未设置 VLLM_API_KEY}"

if [[ "$VLLM_API_KEY" == "请填入你的API_KEY" ]]; then
  echo "错误：请填写 VLLM_API_KEY，或通过环境变量传入"
  exit 1
fi

mountpoint -q /data || {
  echo "错误：/data 未挂载"
  exit 1
}

test -s "$MODEL_DIR/config.json" || {
  echo "错误：模型目录不完整：$MODEL_DIR"
  exit 1
}

for n in "$TP_SIZE" "$DP_SIZE" \
         "$MAX_MODEL_LEN" "$MAX_NUM_SEQS" \
         "$MAX_NUM_BATCHED_TOKENS" "$MM_VIDEO_FRAMES"; do
  [[ "$n" =~ ^[1-9][0-9]*$ ]] || {
    echo "错误：并行、长度和批次参数必须为正整数"
    exit 1
  }
done

[[ "$ENABLE_MULTIMODAL" == 0 || "$ENABLE_MULTIMODAL" == 1 ]] || {
  echo "错误：ENABLE_MULTIMODAL 必须为 0 或 1"
  exit 1
}

[[ "$ENABLE_MTP" == 0 || "$ENABLE_MTP" == 1 ]] || {
  echo "错误：ENABLE_MTP 必须为 0 或 1"
  exit 1
}

if [[ "$ENABLE_MTP" == 1 && ! "$MTP_TOKENS" =~ ^[1-9][0-9]*$ ]]; then
  echo "错误：开启 MTP 时，MTP_TOKENS 必须为正整数"
  exit 1
fi

command -v nvidia-smi >/dev/null || {
  echo "错误：找不到 nvidia-smi"
  exit 1
}

GPU_COUNT=$(nvidia-smi --query-gpu=index \
  --format=csv,noheader | wc -l | tr -d ' ')
REQUIRED_GPUS=$((TP_SIZE * DP_SIZE))

if (( GPU_COUNT < REQUIRED_GPUS )); then
  echo "错误：需要 $REQUIRED_GPUS 张 GPU，实际只有 $GPU_COUNT 张"
  exit 1
fi

mkdir -p "$CACHE_DIR" "$LOG_DIR"

if sudo docker container inspect "$NAME" >/dev/null 2>&1; then
  echo "容器 $NAME 已存在，请先停止并删除同名容器"
  exit 1
fi

# ===== 3. 多模态参数 =====
MM_ARGS=()

if [[ "$ENABLE_MULTIMODAL" == 1 ]]; then
  MM_ARGS+=(
    --mm-processor-cache-gb 1
    --limit-mm-per-prompt
    "{\"image\":{\"count\":2,\"width\":448,\"height\":448},\"video\":{\"count\":1,\"num_frames\":$MM_VIDEO_FRAMES,\"width\":448,\"height\":448}}"
    --media-io-kwargs
    "{\"video\":{\"num_frames\":$MM_VIDEO_FRAMES}}"
  )
else
  MM_ARGS+=(--language-model-only)
fi

# ===== 4. MTP 参数 =====
SPEC_ARGS=()
MTP_STATUS="off"

if [[ "$ENABLE_MTP" == 1 ]]; then
  SPEC_ARGS+=(
    --speculative-config
    "{\"method\":\"mtp\",\"num_speculative_tokens\":$MTP_TOKENS}"
  )
  MTP_STATUS="on (tokens=$MTP_TOKENS)"
fi

echo "========== Qwen3.8 INT8 W8A8 =========="
echo "TP=$TP_SIZE DP=$DP_SIZE GPUs=$REQUIRED_GPUS"
echo "Context=$MAX_MODEL_LEN"
echo "Max sequences=$MAX_NUM_SEQS"
echo "Batched tokens=$MAX_NUM_BATCHED_TOKENS"
echo "GPU memory utilization=$GPU_MEMORY_UTILIZATION"
echo "Multimodal=$ENABLE_MULTIMODAL MTP=$MTP_STATUS"
echo "Quantization=compressed-tensors"
echo "Floating-point dtype=half; KV cache dtype=auto"
echo "Attention backend=auto; CUDA Graph=auto"
echo "======================================"

# ===== 5. Docker 启动 =====
sudo docker run -d \
  --name "$NAME" \
  --restart unless-stopped \
  --pull=never \
  --log-driver local \
  --log-opt max-size=50m \
  --log-opt max-file=3 \
  --runtime=nvidia \
  --gpus all \
  --shm-size=16g \
  -p 127.0.0.1:8000:8000 \
  -e "VLLM_API_KEY=$VLLM_API_KEY" \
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
  --quantization compressed-tensors \
  --kv-cache-dtype auto \
  --tensor-parallel-size "$TP_SIZE" \
  --data-parallel-size "$DP_SIZE" \
  --data-parallel-size-local "$DP_SIZE" \
  --max-model-len "$MAX_MODEL_LEN" \
  --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION" \
  --max-num-seqs "$MAX_NUM_SEQS" \
  --max-num-batched-tokens "$MAX_NUM_BATCHED_TOKENS" \
  --enable-prefix-caching \
  --enable-chunked-prefill \
  "${MM_ARGS[@]}" \
  "${SPEC_ARGS[@]}" \
  --reasoning-parser qwen3 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --default-chat-template-kwargs '{"enable_thinking":false}'

# ===== 6. 保存启动参数 =====
sudo docker inspect "$NAME" \
  --format '{{json .Config.Cmd}}' \
  > "$LOG_DIR/$NAME-args.json"

echo
echo "容器已创建：$NAME；模型仍需初始化，请检查日志"
echo "初始化完成后访问 127.0.0.1:8000"
echo "日志：sudo docker logs -f --tail 100 $NAME"
