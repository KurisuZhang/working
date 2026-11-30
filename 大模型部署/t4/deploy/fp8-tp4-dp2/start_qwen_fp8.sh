#!/usr/bin/env bash
set -euo pipefail
source /home/nd/qwen_fp8.env
NAME=qwen38-fp8-dp2
mountpoint -q /data || { echo '/data未挂载'; exit 1; }
test -s "$MODEL_DIR/config.json" || { echo 'FP8模型目录不存在或不完整'; exit 1; }
mkdir -p /data/cache/qwen-fp8/native-dp2 /data/logs/qwen-fp8
EXTRA=()
case "$GRAPH_MODE" in
  decode) EXTRA+=(--compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4]}') ;;
  eager) EXTRA+=(--enforce-eager) ;;
  *) echo 'GRAPH_MODE只能为decode或eager'; exit 1 ;;
esac
if [ "$MTP_TOKENS" -gt 0 ]; then
  EXTRA+=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":$MTP_TOKENS}")
fi
sudo docker run -d --name "$NAME" --restart unless-stopped --pull=never \
  --log-driver local --log-opt max-size=50m --log-opt max-file=3 \
  --env-file /home/nd/qwen_api.env \
  --runtime=nvidia --gpus all --shm-size=16g \
  -p 127.0.0.1:8000:8000 \
  -e CUDA_DEVICE_ORDER=PCI_BUS_ID -e OMP_NUM_THREADS=1 \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e HF_HOME=/cache/huggingface -e XDG_CACHE_HOME=/cache \
  -e VLLM_CACHE_ROOT=/cache/vllm -e TRITON_CACHE_DIR=/cache/triton \
  -e NCCL_DEBUG=WARN -e PYTHONUNBUFFERED=1 \
  --mount "type=bind,src=$MODEL_DIR,dst=/model,readonly" \
  --mount type=bind,src=/data/cache/qwen-fp8/native-dp2,dst=/cache \
  --entrypoint python3 "$IMAGE" -m vllm.entrypoints.cli.main serve /model \
  --served-model-name "$SERVED_MODEL" --host 0.0.0.0 --port 8000 \
  --dtype half --quantization fp8 --tensor-parallel-size 4 \
  --data-parallel-size 2 --data-parallel-size-local 2 --data-parallel-backend mp \
  --distributed-executor-backend mp --attention-backend TRITON_ATTN \
  --max-model-len "$MAX_MODEL_LEN" --gpu-memory-utilization "$GPU_MEMORY_UTILIZATION" \
  --max-num-seqs "$MAX_NUM_SEQS" --max-num-batched-tokens "$MAX_NUM_BATCHED_TOKENS" \
  --kv-cache-dtype auto --enable-prefix-caching --mamba-cache-mode align \
  --enable-chunked-prefill --disable-custom-all-reduce \
  --mm-encoder-tp-mode weights --mm-encoder-attn-backend TORCH_SDPA \
  --mm-processor-device cpu --mm-processor-cache-gb 4 \
  --mm-processor-kwargs "{\"size\":{\"longest_edge\":$MM_MAX_PIXELS,\"shortest_edge\":3136}}" \
  --limit-mm-per-prompt '{"image":{"count":2,"width":448,"height":448},"video":{"count":1,"num_frames":8,"width":448,"height":448}}' \
  --media-io-kwargs "{\"video\":{\"num_frames\":$MM_VIDEO_FRAMES}}" \
  --reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_coder \
  --default-chat-template-kwargs '{"enable_thinking":false}' \
  "${EXTRA[@]}"
sudo docker inspect "$NAME" --format '{{json .Config.Cmd}}' > "/data/logs/qwen-fp8/$NAME-args.json"
echo "已后台启动：$NAME；内置DP路由，初始化完成后访问127.0.0.1:8000"
echo "查看日志：sudo docker logs -f --tail 100 $NAME"
