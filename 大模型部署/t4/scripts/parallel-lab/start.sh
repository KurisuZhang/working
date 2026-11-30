#!/usr/bin/env bash
set -euo pipefail
trap 'rc=$?; echo "启动失败：第${LINENO}行，退出码${rc}" >&2' ERR
IMAGE='m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34'
MODE=${1:?用法：bash lab_start.sh baseline|pp|fp8a|fp8b}
case "$MODE" in
  baseline) NAME=qwenlab-base; IDS=0,1,2,3,4,5,6,7; TP=8; PP=1; PORT=18000; MODEL=/data/models/Qwen3.8-27B; BLOCK=qwenlab-pp,qwenlab-fp8a,qwenlab-fp8b ;;
  pp) NAME=qwenlab-pp; IDS=0,1,2,3,4,5,6,7; TP=4; PP=2; PORT=18000; MODEL=/data/models/Qwen3.8-27B; BLOCK=qwenlab-base,qwenlab-fp8a,qwenlab-fp8b ;;
  fp8a) NAME=qwenlab-fp8a; IDS=0,1,2,3; TP=4; PP=1; PORT=18000; MODEL=/data/models/Qwen3.8-27B-FP8; BLOCK=qwenlab-base,qwenlab-pp ;;
  fp8b) NAME=qwenlab-fp8b; IDS=4,5,6,7; TP=4; PP=1; PORT=18001; MODEL=/data/models/Qwen3.8-27B-FP8; BLOCK=qwenlab-base,qwenlab-pp ;;
  *) echo '未知实验名'; exit 1 ;;
esac
mountpoint -q /data || { echo '/data未挂载'; exit 1; }
for f in config.json model.safetensors.index.json tokenizer.json; do
  test -s "$MODEL/$f" || { echo "文件缺失：$MODEL/$f"; exit 1; }
done
if sudo docker container inspect "$NAME" >/dev/null 2>&1; then
  echo "容器$NAME已存在，先查看状态；脚本不自动覆盖。"; exit 1
fi
IFS=, read -ra conflicts <<< "$BLOCK"
for other in "${conflicts[@]}" qwen38-tp8; do
  if [ "$(sudo docker inspect -f '{{.State.Running}}' "$other" 2>/dev/null || true)" = true ]; then
    echo "冲突：$other正在运行，先在本实验节点保存日志并停止它。"; exit 1
  fi
done
UUIDS=$(nvidia-smi --id="$IDS" --query-gpu=uuid --format=csv,noheader | tr -d '\r' | paste -sd, -)
GPU_REQUEST="\"device=$UUIDS\""
STAMP=$(date +%Y%m%d-%H%M%S)
RECORD="/data/logs/vllm/parallel-lab/launch-${MODE}-${STAMP}-$$"
mkdir -p "$RECORD" "/data/cache/vllm-lab/$MODE"
printf 'mode=%s\ngpu_indices=%s\ngpu_uuids=%s\nmodel=%s\ntp=%s\npp=%s\nport=%s\n' \
  "$MODE" "$IDS" "$UUIDS" "$MODEL" "$TP" "$PP" "$PORT" | tee "$RECORD/settings.txt"
quant=()
if [[ "$MODE" == fp8* ]]; then quant=(--quantization fp8); fi
sudo docker run -d --name "$NAME" --label qwen.parallel-lab=1 --pull=never \
  --log-driver local --log-opt max-size=50m --log-opt max-file=3 \
  --runtime=nvidia --gpus "$GPU_REQUEST" --shm-size=8g \
  -p "127.0.0.1:$PORT:8000" \
  -e CUDA_DEVICE_ORDER=PCI_BUS_ID \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e HF_HOME=/cache/huggingface -e XDG_CACHE_HOME=/cache \
  -e VLLM_CACHE_ROOT=/cache/vllm -e TRITON_CACHE_DIR=/cache/triton \
  -e NCCL_DEBUG=INFO -e PYTHONUNBUFFERED=1 \
  --mount "type=bind,src=$MODEL,dst=/model,readonly" \
  --mount "type=bind,src=/data/cache/vllm-lab/$MODE,dst=/cache" \
  --entrypoint python3 "$IMAGE" -m vllm.entrypoints.cli.main serve /model \
  --served-model-name qwen3.8-27b --host 0.0.0.0 --port 8000 \
  --dtype half --tensor-parallel-size "$TP" --pipeline-parallel-size "$PP" \
  --distributed-executor-backend mp --attention-backend TRITON_ATTN \
  --language-model-only --max-model-len 4096 --max-num-seqs 1 \
  --gpu-memory-utilization 0.85 --kv-cache-dtype auto \
  --no-enable-prefix-caching --enforce-eager --disable-custom-all-reduce \
  "${quant[@]}"
sudo docker inspect "$NAME" > "$RECORD/inspect.json"
echo "已提交后台初始化，尚不代表就绪；记录目录：$RECORD"
echo "日志：sudo docker logs -f --tail 100 $NAME"
echo "就绪检查：curl --noproxy '*' -i --max-time 10 http://127.0.0.1:$PORT/health"
