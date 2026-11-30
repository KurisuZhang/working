#!/usr/bin/env bash
# FILE: stop-engine.sh —— 停引擎
#   默认：SIGTERM → 最多等 120 s → SIGKILL，容器保持运行，便于立刻重启。
#   --container：docker stop + docker start，杀掉容器内全部进程，强制释放 HBM。
#                引擎崩溃、或出现 "Free memory on device ... less than desired"（worker 残留占显存）时用。
set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1090
source "${CLUSTER_ENV:-$SCRIPT_DIR/cluster.env}"

CONTAINER_NAME="dsv41-032-node${NODE_RANK}"
note() { echo "[stop] $*"; }

HARD=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --container) HARD=1; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数: $1（可用 --container）" >&2; exit 2 ;;
  esac
done

if [[ "$HARD" == 1 ]]; then
  note "硬清理：停止并重新启动容器 ${CONTAINER_NAME}（杀死容器内全部进程，释放 HBM）"
  docker stop -t 60 "$CONTAINER_NAME" || { echo "[stop] ERROR: docker stop 失败" >&2; exit 1; }
  docker start "$CONTAINER_NAME" || { echo "[stop] ERROR: docker start 失败" >&2; exit 1; }
  note "容器已重启。确认 HBM 回到基线："
  note "  docker exec ${CONTAINER_NAME} npu-smi info | grep '0000:'   # 每行末尾是 HBM used/total（期望 ~3441 / 65536）"
  exit 0
fi

state=$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)
[[ "$state" == "true" ]] || { note "容器未运行，无需停止"; exit 0; }

# 不只匹配 "vllm serve"：崩溃后残留的 worker / engine-core / api-server 也会占着 HBM。
PATTERN='[v]llm serve|[V]llmWorker|[E]ngineCore|[A]piServer'

if ! docker exec "$CONTAINER_NAME" bash -c "pgrep -f '$PATTERN' >/dev/null 2>&1"; then
  note "容器内没有 vllm 相关进程"
  exit 0
fi

note "发送 SIGTERM（vLLM 会拒绝新请求并结束在跑请求）"
docker exec "$CONTAINER_NAME" bash -c \
  "pkill -TERM -f '[v]llm serve' || true; pkill -TERM -f '[V]llmWorker|[E]ngineCore|[A]piServer' || true"

for _ in $(seq 1 120); do
  if ! docker exec "$CONTAINER_NAME" bash -c "pgrep -f '$PATTERN' >/dev/null 2>&1"; then
    note "引擎已退出"
    note "提醒：DP2 必须两端一起停、再一起起。只停/只起一端会让对端卡在集合通信，"
    note "      表现为几分钟后 Watchdog 'feed timeout' 并 dump 栈。"
    exit 0
  fi
  sleep 1
done

note "120 s 内未退出，发送 SIGKILL"
docker exec "$CONTAINER_NAME" bash -c \
  "pkill -KILL -f '[v]llm serve' || true; pkill -KILL -f '[V]llmWorker|[E]ngineCore|[A]piServer' || true"
sleep 2
if docker exec "$CONTAINER_NAME" bash -c "pgrep -f '$PATTERN' >/dev/null 2>&1"; then
  echo "[stop] ERROR: 仍有 vllm 相关进程，HBM 可能仍被占住：" >&2
  docker exec "$CONTAINER_NAME" bash -c "pgrep -af '$PATTERN'" >&2 || true
  echo "[stop] 处理：bash stop-engine.sh --container （停并重启容器，强制释放）" >&2
  exit 2
fi
note "引擎已强制退出"
