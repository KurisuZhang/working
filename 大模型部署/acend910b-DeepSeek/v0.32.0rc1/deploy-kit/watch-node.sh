#!/usr/bin/env bash
# 宿主侧观测：node0 分别跟踪两个 DP engine 的请求与 token 进度，
# 两机都记录本机进程、最后的迭代日志和宿主内存。--once 采集异常返回 1。
set -uo pipefail
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "${CLUSTER_ENV:-$SCRIPT_DIR/cluster.env}"

INTERVAL=10
STALL_SECONDS=120
ONCE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --interval) INTERVAL=${2:?}; shift 2 ;;
    --stall-seconds) STALL_SECONDS=${2:?}; shift 2 ;;
    --once) ONCE=1; shift ;;
    -h|--help) echo "watch-node.sh [--interval 秒] [--stall-seconds 秒] [--once]"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done
for seconds in "$INTERVAL" "$STALL_SECONDS"; do
  [[ "$seconds" =~ ^[1-9][0-9]*$ ]] || { echo '采样间隔、告警阈值必须是正整数' >&2; exit 2; }
done

CONTAINER_NAME="dsv41-032-node${NODE_RANK}"
LOG_ROOT="$LOG_DIR/serve-node${NODE_RANK}"
OUT_DIR="$LOG_DIR/monitor"
SERVICE="http://127.0.0.1:7000"
mkdir -p "$OUT_DIR" || exit 1
export TZ="${LOG_TZ:-Asia/Shanghai}"
last_progress=("" "")
since=(0 0)
marked=(0 0)
last_npu=$SECONDS
trap 'exit 0' INT TERM

record() { printf '%s %s\n' "$ts" "$*" >> "$out" || exit 1; }
collect_error() { record "COLLECTION ERROR $*"; failed=1; }

track_engine() {
  local id=$1 running=$2 waiting=$3 kv=$4 prompt=$5 generated=$6
  local progress="$prompt/$generated"
  record "engine=$id running=$running waiting=$waiting kv=$kv prompt_tokens=$prompt generation_tokens=$generated"
  if (( running == 0 && waiting == 0 )); then
    last_progress[$id]=""
  elif [[ "${last_progress[$id]}" != "$progress" ]]; then
    last_progress[$id]=$progress
    since[$id]=$SECONDS
    marked[$id]=0
  elif (( SECONDS - since[id] >= STALL_SECONDS && marked[id] == 0 )); then
    record "STALL DETECTED engine=$id running=$running waiting=$waiting token 计数连续 $((SECONDS - since[id])) 秒未前进"
    marked[$id]=1
  fi
}

while :; do
  ts=$(date '+%F %T')
  out="$OUT_DIR/watch-node${NODE_RANK}-${ts%% *}.log"
  failed=0
  alive=yes
  if ! docker exec "$CONTAINER_NAME" bash -c "pgrep -f '[v]llm serve' >/dev/null" 2>/dev/null; then
    alive=no
    collect_error "容器引擎进程不可见 container=$CONTAINER_NAME"
  fi
  iter=$(tail -n 400 "$LOG_ROOT/current.log" 2>/dev/null | grep -o 'Iteration([0-9]*' | tail -n 1 | tr -dc '0-9')
  mem=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null)
  shm=$(df -Pk /dev/shm 2>/dev/null | awk 'NR==2 {print $4}')
  record "node=$NODE_RANK alive=$alive local_iter=${iter:--} MemAvailable_KiB=${mem:--} shm_free_KiB=${shm:--}"

  if [[ "$NODE_RANK" == 0 ]]; then
    health=$(curl --noproxy '*' -s -m 3 -o /dev/null -w '%{http_code}' "$SERVICE/health") || health=000
    record "health=$health"
    [[ "$health" == 200 ]] || collect_error "health=$health"
    if ! metrics=$(curl --noproxy '*' -fsS -m 3 "$SERVICE/metrics"); then
      collect_error "无法读取 /metrics"
      last_progress=("" "")
    elif ! rows=$(python3 "$SCRIPT_DIR/watch-metrics.py" <<< "$metrics") || [[ -z "$rows" ]]; then
      collect_error "无法解析 /metrics"
      last_progress=("" "")
    else
      while read -r id status running waiting kv prompt generated; do
        if [[ "$status" != OK ]]; then
          collect_error "engine=$id 缺失或无效的指标=$running"
          last_progress[$id]=""
        elif [[ "$alive" == yes && "$health" == 200 ]]; then
          track_engine "$id" "$running" "$waiting" "$kv" "$prompt" "$generated"
        else
          last_progress[$id]=""
        fi
      done <<< "$rows"
    fi
  fi

  if (( SECONDS - last_npu >= 60 )) && command -v npu-smi >/dev/null 2>&1; then
    record "---- npu-smi ----"
    npu-smi info >> "$out" 2>&1 || collect_error "npu-smi info 失败"
    last_npu=$SECONDS
  fi
  (( ONCE == 0 )) || exit "$failed"
  sleep "$INTERVAL"
done
