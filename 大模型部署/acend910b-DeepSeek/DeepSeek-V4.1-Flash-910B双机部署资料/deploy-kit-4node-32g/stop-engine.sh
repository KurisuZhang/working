#!/usr/bin/env bash
# FILE: stop-engine.sh —— 四机宿主侧停止推理引擎
#   默认：SIGTERM → 最多等 120s → SIGKILL，保持容器运行。
#   --container：docker stop + docker start，杀死容器内全部进程，确保 32GB NPU HBM 彻底释放。
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "[stop] ERROR: 未找到配置文件 ${ENV_FILE}" >&2
  exit 1
fi
source "$ENV_FILE"

if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  echo "[stop] ERROR: NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}" >&2
  exit 1
fi

CONTAINER_NAME="dsv41-node${NODE_RANK}"
note() { echo "[stop] $*"; }

HARD=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --container) HARD=1; shift ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "未知参数: $1（可用 --container）" >&2; exit 2 ;;
  esac
done

if [[ "$HARD" == 1 ]]; then
  note "硬清理：停并重启容器 ${CONTAINER_NAME}（终止容器内全部进程并释放 NPU HBM）"
  docker stop -t 60 "$CONTAINER_NAME" || { echo "[stop] ERROR: docker stop 失败" >&2; exit 1; }
  docker start "$CONTAINER_NAME" || { echo "[stop] ERROR: docker start 失败" >&2; exit 1; }
  note "容器已重启。核对 HBM 回到空载基线（期望 ~2660 / 32768 MB）："
  note "  npu-smi info | grep '0000:'"
  exit 0
fi

state="$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)"
[[ "$state" == "true" ]] || { note "容器 ${CONTAINER_NAME} 未运行，无需停止"; exit 0; }

PATTERN='[v]llm serve|[V]llmWorker|[E]ngineCore|[A]piServer'
if ! docker exec "$CONTAINER_NAME" bash -c "pgrep -f '$PATTERN' >/dev/null 2>&1"; then
  note "容器 ${CONTAINER_NAME} 内没有 vllm 相关进程"
  exit 0
fi

note "向 ${CONTAINER_NAME} 发送 SIGTERM..."
docker exec "$CONTAINER_NAME" bash -c \
  "pkill -TERM -f '[v]llm serve' || true; pkill -TERM -f '[V]llmWorker|[E]ngineCore|[A]piServer' || true"

for _ in $(seq 1 120); do
  if ! docker exec "$CONTAINER_NAME" bash -c "pgrep -f '$PATTERN' >/dev/null 2>&1"; then
    note "引擎已退出（提醒：DP4 必须 4 台全部停止后再同步启动）"
    exit 0
  fi
  sleep 1
done

note "120s 内未退出，发送 SIGKILL..."
docker exec "$CONTAINER_NAME" bash -c \
  "pkill -KILL -f '[v]llm serve' || true; pkill -KILL -f '[V]llmWorker|[E]ngineCore|[A]piServer' || true"
sleep 2
if docker exec "$CONTAINER_NAME" bash -c "pgrep -f '$PATTERN' >/dev/null 2>&1"; then
  echo "[stop] ERROR: 仍有残留进程，请执行：bash stop-engine.sh --container" >&2
  exit 2
fi
note "引擎已强制退出"
