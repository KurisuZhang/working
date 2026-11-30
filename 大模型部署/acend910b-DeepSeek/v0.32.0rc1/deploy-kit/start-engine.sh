#!/usr/bin/env bash
# FILE: start-engine.sh —— 宿主侧幂等启动（先 node0，再 node1）
# 做三件事：门禁校验 → docker exec -d 启动 → 打印如何看日志/验证就绪
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1090
source "${CLUSTER_ENV:-$SCRIPT_DIR/cluster.env}"

die() { echo "[start] ERROR: $*" >&2; exit 1; }
note() { echo "[start] $*"; }

CONTAINER_NAME="dsv41-032-node${NODE_RANK}"
PATCH_SCRIPT=${PATCH_SCRIPT:-/deploy/patch-allgather.py}

# node1 依赖 node0 的 DP 协调端口。这里只告警不阻断（两端几乎同时启动时可能暂时没开）。
if [[ "$NODE_RANK" == 1 ]]; then
  if ! timeout 3 bash -c "exec 3<>/dev/tcp/${NODE0_IP}/13399" 2>/dev/null; then
    note "WARN: 连不上 node0(${NODE0_IP}) 的 DP 协调端口 13399。"
    note "      若 node0 还没启动，请先起 node0；顺序反了会在 HCCL 阶段报 store->get('0') Failed to recv。"
  fi
fi
today=$(TZ="${LOG_TZ:-Asia/Shanghai}" date +%F)
logf="$LOG_DIR/serve-node${NODE_RANK}/current.log"

# ---- 1. 容器在跑 ----
state=$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)
[[ "$state" == "true" ]] || die "容器 $CONTAINER_NAME 不存在或未运行（先 bash create-container.sh）"

# ---- 2. DSpark 必须开启（避免静默降级成无投机）----
if [[ "${ENABLE_DSPARK:-0}" != "1" && "${ALLOW_DSPARK_OFF:-0}" != "1" ]]; then
  die "ENABLE_DSPARK!=1：本方案要求开启 DSpark（num_speculative_tokens=${SPEC_NUM_TOKENS:-?}）。
  确实要关闭请显式设置 ALLOW_DSPARK_OFF=1，并重新做性能与质量验收。"
fi

# ---- 3. 不能重复启动（用 [v] 技巧避免 pgrep 匹配到自己）----
# 不只查 "vllm serve"：上次崩溃残留的 worker 仍会占着 HBM，直接起新引擎会在
# init_device 报 "Free memory on device ... less than desired"。
if docker exec "$CONTAINER_NAME" bash -c "pgrep -f '[v]llm serve|[V]llmWorker|[E]ngineCore|[A]piServer' >/dev/null 2>&1"; then
  die "容器内仍有 vllm 相关进程（可能是上次残留，HBM 未释放）。
  先执行：bash stop-engine.sh --container
  再按 node0 → node1 顺序重启。"
fi
legacy_container="dsv41-node${NODE_RANK}"
if [[ "$(docker inspect -f '{{.State.Running}}' "$legacy_container" 2>/dev/null)" == true ]] &&
   docker exec "$legacy_container" bash -c "pgrep -f '[v]llm serve' >/dev/null 2>&1"; then
  die "旧容器 $legacy_container 的引擎仍在运行。请按手册 13.4 切换。"
fi

# ---- 4. 背靠背兜底：补丁门禁 ----
if [[ "${TOPOLOGY:-switch}" == "b2b" ]]; then
  docker exec "$CONTAINER_NAME" python3 "$PATCH_SCRIPT" --verify >/dev/null 2>&1 \
    || die "TOPOLOGY=b2b 但容器内未打 ALLGATHER 补丁。先执行：
  docker exec $CONTAINER_NAME python3 $PATCH_SCRIPT"
fi

# ---- 5. 日志目录 ----
mkdir -p "$LOG_DIR"
docker exec "$CONTAINER_NAME" mkdir -p /root/logs

# ---- 6. 启动（容器内 serve-bg.sh 负责 serve.sh + logsplit 管道）----
docker exec -d "$CONTAINER_NAME" bash /deploy/serve-bg.sh

note "已提交后台启动: $CONTAINER_NAME"
note "下一步：90 秒内在对端也执行 start-engine.sh；只起一端会卡在 DP 集合通信（Watchdog feed timeout）。"
note "今日日志: $LOG_DIR/serve-node${NODE_RANK}/$today.log （软链 ${logf}）"
note "查看:     tail -n 100 -f \"$logf\""
note "就绪判定: curl -s -o /dev/null -w 'HTTP %{http_code}\\n' http://${NODE0_IP}:7000/health"
if [[ "$NODE_RANK" == 1 ]]; then
  note "node1 是 headless：不要当 API 入口，也不要等它自己 ready 才启动 node0。"
fi
