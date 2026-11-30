#!/usr/bin/env bash
# FILE: start-engine.sh —— 四机宿主侧幂等启动（先 node0，立即启动 node1/2/3）
# 做三件事：门禁校验 → docker exec -d 拉起 serve-bg.sh → 输出按天日志与就绪检查路径
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "[start] ERROR: 未找到配置文件 ${ENV_FILE}" >&2
  exit 1
fi
source "$ENV_FILE"

die()  { echo "[start] ERROR: $*" >&2; exit 1; }
note() { echo "[start] $*"; }

if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  die "NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}"
fi

CONTAINER_NAME="dsv41-node${NODE_RANK}"
DP_RPC_PORT="${DP_RPC_PORT:-13399}"
API_PORT="${API_PORT:-7000}"

# headless 节点（rank 1..3）温和探测 node0 的 DP 协调端口（不阻断，方便并行拉起）
if [[ "$NODE_RANK" -gt 0 ]]; then
  if ! timeout 3 bash -c "exec 3<>/dev/tcp/${NODE0_IP}/${DP_RPC_PORT}" 2>/dev/null; then
    note "WARN: 暂未连上 node0(${NODE0_IP}) 的 DP 协调端口 ${DP_RPC_PORT}。"
    note "      请确认 node0 已先执行 start-engine.sh，避免 HCCL 握手超时。"
  fi
fi

# 1. 容器运行检查
state="$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)"
[[ "$state" == "true" ]] || die "容器 ${CONTAINER_NAME} 不存在或未运行（先执行 bash create-container.sh）"

# 2. 容器内 /deploy 挂载检查
docker exec "$CONTAINER_NAME" test -r /deploy/cluster.env -a -r /deploy/serve-bg.sh -a -r /deploy/serve.sh \
  || die "容器 ${CONTAINER_NAME} 内缺少 /deploy 部署脚本，请核对 DEPLOY_DIR 挂载"

# 3. DSpark 门禁（避免静默降级为无投机）
if [[ "${ENABLE_DSPARK:-0}" != "1" && "${ALLOW_DSPARK_OFF:-0}" != "1" ]]; then
  die "ENABLE_DSPARK!=1：默认要求开启 DSpark（DSPARK_NUM_TOKENS=${DSPARK_NUM_TOKENS:-5}）。确实要关闭请显式设 ALLOW_DSPARK_OFF=1。"
fi

# 4. 禁止重复启动 / 残留 worker 占卡检查
if docker exec "$CONTAINER_NAME" bash -c "pgrep -f '[v]llm serve|[V]llmWorker|[E]ngineCore|[A]piServer' >/dev/null 2>&1"; then
  die "容器 ${CONTAINER_NAME} 内仍有 vllm 相关进程（可能上次残留占卡）。请先四台统一执行：bash stop-engine.sh --container"
fi

# 5. 日志目录
mkdir -p "$LOG_DIR"
docker exec "$CONTAINER_NAME" mkdir -p /root/logs

# 6. 后台启动（经 logsplit.py 按天写日志）
docker exec -d "$CONTAINER_NAME" bash /deploy/serve-bg.sh

logf="${LOG_DIR}/serve-node${NODE_RANK}/current.log"
note "已提交后台启动: ${CONTAINER_NAME}（variant=${MODEL_VARIANT:-未知}, max_len=${MAX_MODEL_LEN:-未知}, max_seqs=${MAX_NUM_SEQS:-未知}）"
if [[ "$NODE_RANK" == 0 ]]; then
  note "下一步：请立即在 node1/node2/node3 执行 bash start-engine.sh（不要等 node0 ready）。"
else
  note "node${NODE_RANK} 为 headless 节点，不对外提供 HTTP API。"
fi
note "跟踪日志: tail -n 100 -f \"${logf}\""
note "就绪探测: curl -s -o /dev/null -w 'HTTP %{http_code}\\n' http://${NODE0_IP}:${API_PORT}/health"
