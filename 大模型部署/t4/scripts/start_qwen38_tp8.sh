#!/usr/bin/env bash
set -euo pipefail
trap 'rc=$?; printf "启动失败：第%s行，退出码%s\n" "$LINENO" "$rc" >&2' ERR
INFER_IMAGE='m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34'
NAME=qwen38-tp8
MODEL_DIR=/data/models/Qwen3.8-27B
MAX_MODEL_LEN=${MAX_MODEL_LEN:-4096}
[[ "$MAX_MODEL_LEN" =~ ^[1-9][0-9]*$ ]] || { echo 'MAX_MODEL_LEN必须是正整数'; exit 1; }
mountpoint -q /data || { echo '/data未挂载，停止'; exit 1; }
for f in config.json model.safetensors.index.json; do
  test -s "$MODEL_DIR/$f" || { echo "缺少模型文件：$MODEL_DIR/$f"; exit 1; }
done
if sudo docker container inspect "$NAME" >/dev/null 2>&1; then
  echo "同名容器已存在；本次未修改或重启它。先查看状态："
  sudo docker ps -a --filter "name=^/${NAME}$"
  echo '应用新参数须先保存日志、停止并删除旧容器，再运行脚本。'
  exit 1
fi
sudo mkdir -p /data/logs/vllm /data/cache/vllm
sudo docker run -d --name "$NAME" --pull=never \
  --log-driver local --log-opt max-size=50m --log-opt max-file=3 \
  --runtime=nvidia --gpus all --shm-size=8g \
  -p 127.0.0.1:8000:8000 \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e HF_HOME=/cache/huggingface -e XDG_CACHE_HOME=/cache \
  -e VLLM_CACHE_ROOT=/cache/vllm -e TRITON_CACHE_DIR=/cache/triton \
  -e NCCL_DEBUG=INFO -e PYTHONUNBUFFERED=1 \
  --mount "type=bind,src=$MODEL_DIR,dst=/model,readonly" \
  --mount type=bind,src=/data/cache/vllm,dst=/cache \
  --entrypoint python3 \
  "$INFER_IMAGE" -m vllm.entrypoints.cli.main serve /model \
  --served-model-name qwen3.8-27b --host 0.0.0.0 --port 8000 \
  --dtype half --tensor-parallel-size 8 --distributed-executor-backend mp \
  --attention-backend TRITON_ATTN --language-model-only \
  --max-model-len "$MAX_MODEL_LEN" --max-num-seqs 1 \
  --gpu-memory-utilization 0.85 --kv-cache-dtype auto \
  --enable-prefix-caching --enforce-eager --disable-custom-all-reduce
sudo docker inspect "$NAME" > /data/logs/vllm/tp8-container-inspect.json
echo '容器已提交后台运行；模型尚需初始化，容器ID不代表API已就绪。'
echo '查看日志：sudo docker logs -f --tail 100 qwen38-tp8（Ctrl+C仅退出日志查看）'
echo '健康检查：curl --max-time 5 -i http://127.0.0.1:8000/health'
