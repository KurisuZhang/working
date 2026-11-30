#!/usr/bin/env bash
set -euo pipefail

cd /data/rag
action=${1:-}
case "$action" in
  prepare|start|persistence) ;;
  *) echo "用法：bash deploy.sh {prepare|start|persistence}" >&2; exit 2 ;;
esac

exec 9>.deploy.lock
flock -n 9 || { echo "另一个部署步骤正在运行"; exit 1; }

check_db() {
  curl -fsS --max-time 10 http://127.0.0.1:9091/healthz >/dev/null
  curl -fsS --max-time 15 http://127.0.0.1:19530/v2/vectordb/collections/list \
    -H 'Content-Type: application/json' -d '{}' |
    python3 -c '
import json, sys
res = json.load(sys.stdin)
if res.get("code") != 0 or not isinstance(res.get("data"), list):
    sys.exit(f"Milvus 响应异常：{res}")
print("Milvus 已就绪，集合：", res["data"])
'
}

model_ready() {
  [[ -s $1/tokenizer.json && -s $1/config.json ]] &&
    [[ -s $1/model.safetensors || -s $1/pytorch_model.bin ]]
}

if [[ $action == prepare ]]; then
  if ! docker compose version >/dev/null 2>&1; then
    apt-get update
    apt-get install -y --no-install-recommends docker-compose-v2 ||
      apt-get install -y --no-install-recommends docker-compose-plugin
  fi
  docker compose version
  mkdir -p models storage/{etcd,minio,milvus} cache/{pip,modelscope} tmp
  export MODELSCOPE_CACHE=$PWD/cache/modelscope PIP_CACHE_DIR=$PWD/cache/pip
  export TMPDIR=$PWD/tmp PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
  if ! python3 -m venv venv; then
    apt-get update
    apt-get install -y python3-venv
    python3 -m venv venv
  fi
  venv/bin/python -m pip install modelscope 'pymilvus>=2.6,<2.7' requests
  for model in bge-m3 bge-reranker-large; do
    dir="models/$model"
    if ! model_ready "$dir"; then
      venv/bin/modelscope download --model "BAAI/$model" --local_dir "$PWD/$dir"
    fi
    if ! model_ready "$dir"; then
      echo "模型文件不完整：$dir" >&2
      exit 1
    fi
    echo "模型就绪：$dir"
  done
  if [[ ! -e .env ]]; then
    secret=$(openssl rand -hex 24)
    (umask 077; printf 'RAG_MINIO_PASSWORD=%s\n' "$secret" > .env)
    unset secret
  fi
  docker compose config --quiet
  docker compose pull --policy missing
  docker compose up -d --wait --wait-timeout 300 milvus
  check_db
  exit 0
fi

if [[ $action == persistence ]]; then
  # Verify the sample already exists before cycling storage services.
  venv/bin/python test_rag.py --read-only
  docker compose stop milvus etcd minio
  docker compose up -d --force-recreate --wait --wait-timeout 300 etcd minio milvus
  venv/bin/python test_rag.py --read-only
  exit 0
fi

check_db
gpus=(6 7)
services=(embedding reranker)
rendered=$(docker compose config --format json)
gpu_uuids=()
for i in 0 1; do
  gpu=${gpus[i]}
  service=${services[i]}
  expected=$(python3 -c '
import json, sys
s = json.load(sys.stdin)["services"][sys.argv[1]]
print(s["deploy"]["resources"]["reservations"]["devices"][0]["device_ids"][0])
' "$service" <<< "$rendered")
  actual=$(nvidia-smi -i "$gpu" --query-gpu=uuid --format=csv,noheader)
  [[ $actual == "$expected" ]] || { echo "GPU $gpu 的 UUID 与 Compose 不符"; exit 1; }
  gpu_uuids+=("$expected")
  unit="wan-comfyui@$gpu.service"
  if systemctl is-active --quiet "$unit"; then
    curl -fsS --max-time 5 "http://127.0.0.1:$((8188 + gpu))/queue" |
      python3 -c '
import json, sys
q = json.load(sys.stdin)
running, pending = len(q["queue_running"]), len(q["queue_pending"])
print(f"{sys.argv[1]}：运行中 {running}，排队 {pending}")
sys.exit(bool(running or pending))
' "$unit"
  fi
done
unset rendered

# The local Wan form server builds its backend list from GPU_COUNT on startup.
# Its task watchers live in memory, so check all eight queues before restarting it.
if systemctl is-active --quiet wan-webui.service; then
  web_pid=$(systemctl show wan-webui.service -p MainPID --value)
  if ! grep -zFxq 'GPU_COUNT=6' "/proc/$web_pid/environ"; then
    for gpu in {0..7}; do
      if systemctl is-active --quiet "wan-comfyui@$gpu.service"; then
        curl -fsS --max-time 5 "http://127.0.0.1:$((8188 + gpu))/queue" |
          python3 -c 'import json,sys; q=json.load(sys.stdin); sys.exit(bool(q["queue_running"] or q["queue_pending"]))' ||
          { echo "GPU $gpu 队列繁忙或不可读，稍后重试 start"; exit 1; }
      fi
    done
    install -d /etc/systemd/system/wan-webui.service.d
    printf '[Service]\nEnvironment=GPU_COUNT=6\n' > /etc/systemd/system/wan-webui.service.d/90-rag-gpus.conf
    systemctl daemon-reload
    systemctl restart wan-webui.service
    web_pid=$(systemctl show wan-webui.service -p MainPID --value)
    grep -zFxq 'GPU_COUNT=6' "/proc/$web_pid/environ" ||
      { echo "Wan 分发器的 GPU_COUNT 设置未生效"; exit 1; }
  fi
fi

for gpu in "${gpus[@]}"; do
  unit="wan-comfyui@$gpu.service"
  if [[ $(systemctl is-enabled "$unit" 2>/dev/null || true) != masked ]]; then
    systemctl disable --now "$unit"
    systemctl mask "$unit"
  else
    systemctl stop "$unit"
  fi
done

for i in 0 1; do
  gpu=${gpus[i]}
  service=${services[i]}
  allowed=""
  cid=$(docker compose ps -q "$service")
  if [[ -n $cid ]]; then
    allowed=$(docker top "$cid" -eo pid | awk 'NR>1 {print $1}')
  fi
  pids=$(nvidia-smi -i "$gpu" --query-compute-apps=pid --format=csv,noheader,nounits)
  for pid in $pids; do
    if ! grep -Fxq "$pid" <<< "$allowed"; then
      echo "GPU $gpu 仍有其他计算进程 $pid，请核对归属后重试。" >&2
      exit 1
    fi
  done
done

docker compose up -d --wait --wait-timeout 300
for i in 0 1; do
  visible=$(docker compose exec -T --interactive=false "${services[i]}" nvidia-smi --query-gpu=uuid --format=csv,noheader)
  [[ $visible == "${gpu_uuids[i]}" ]] || { echo "${services[i]} 的可见 GPU 异常：$visible"; exit 1; }
  echo "${services[i]} 使用 GPU ${gpus[i]} ($visible)"
done
docker compose ps
venv/bin/python test_rag.py
