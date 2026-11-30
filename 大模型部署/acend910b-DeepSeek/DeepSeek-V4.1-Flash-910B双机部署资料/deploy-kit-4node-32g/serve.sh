#!/usr/bin/env bash
# 四台 910B4 32GB 容器内共用启动脚本（DP4 / TP8 / EP32，对齐 v0.32.0rc1 全量性能优化，支持 W4A8/W8A8 单参数切换）。
set -euo pipefail

ENV_FILE="${ENV_FILE:-/deploy/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: 容器内未找到配置文件 ${ENV_FILE}，请核对 /deploy 只读挂载" >&2
  exit 1
fi
source "$ENV_FILE"

# vLLM 原生读取 VLLM_API_KEY 环境变量；缺失、为空或占位值时拒绝启动。
if [[ -z "${VLLM_API_KEY:-}" ]]; then
  echo "ERROR: 请在 cluster.env 中设置非空 VLLM_API_KEY" >&2
  exit 1
fi
if [[ "$VLLM_API_KEY" == *"请替换"* || "$VLLM_API_KEY" == *"<"* ]]; then
  echo "ERROR: VLLM_API_KEY 仍为占位值，请设置为真实的共享随机密钥" >&2
  exit 1
fi
export VLLM_API_KEY

if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  echo "ERROR: NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}" >&2
  exit 1
fi

case "${MODEL_VARIANT:-}" in
  w8a8) MODEL_PATH="${MODEL_PATH_W8A8:-}" ;;
  w4a8) MODEL_PATH="${MODEL_PATH_W4A8:-}" ;;
  *)
    echo "ERROR: 不支持的 MODEL_VARIANT=${MODEL_VARIANT:-<空>}（仅支持 w8a8 或 w4a8）" >&2
    exit 1
    ;;
esac

if [[ -z "$MODEL_PATH" ]]; then
  echo "ERROR: 请在 cluster.env 中为 MODEL_VARIANT=${MODEL_VARIANT} 设置对应模型路径" >&2
  exit 1
fi

if [[ ! -f "$MODEL_PATH/config.json" ]]; then
  echo "ERROR: 未找到模型配置文件 ${MODEL_PATH}/config.json（MODEL_VARIANT=${MODEL_VARIANT}）" >&2
  exit 1
fi

TOPOLOGY="${TOPOLOGY:-switch}"
if [[ "$TOPOLOGY" != "switch" && "$TOPOLOGY" != "b2b" ]]; then
  echo "ERROR: TOPOLOGY 必须为 switch 或 b2b，当前值：${TOPOLOGY}" >&2
  exit 1
fi

API_PORT="${API_PORT:-7000}"
DP_RPC_PORT="${DP_RPC_PORT:-13399}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-deepseek-v4.1-flash-1017}"
QUANTIZATION="${QUANTIZATION:-ascend}"
BLOCK_SIZE="${BLOCK_SIZE:-128}"
SEED="${SEED:-1024}"
MODEL_RUNNER_V2="${MODEL_RUNNER_V2:-1}"
ENABLE_DSPARK="${ENABLE_DSPARK:-1}"
DSPARK_NUM_TOKENS="${DSPARK_NUM_TOKENS:-5}"
ENABLE_ASYNC_SCHED="${ENABLE_ASYNC_SCHED:-1}"
ENABLE_PREFIX_CACHE="${ENABLE_PREFIX_CACHE:-1}"
ENABLE_FLASHCOMM1="${ENABLE_FLASHCOMM1:-1}"
ENABLE_SHARED_EXPERT_DP="${ENABLE_SHARED_EXPERT_DP:-1}"
ENABLE_NPUGRAPH_EX="${ENABLE_NPUGRAPH_EX:-true}"
ENABLE_STATIC_KERNEL="${ENABLE_STATIC_KERNEL:-false}"
ENABLE_CPU_BINDING="${ENABLE_CPU_BINDING:-true}"
ENABLE_SWA_REPLAY="${ENABLE_SWA_REPLAY:-0}"
CUDAGRAPH_MODE="${CUDAGRAPH_MODE:-FULL_DECODE_ONLY}"
LOADER_THREADS="${LOADER_THREADS:-64}"
ENABLE_ITER_LOG="${ENABLE_ITER_LOG:-1}"
LOG_STATS_INTERVAL="${LOG_STATS_INTERVAL:-10}"
HCCL_CONNECT_TIMEOUT="${HCCL_CONNECT_TIMEOUT:-1200}"

norm_bool() {
  local name="$1" val="$2"
  case "$val" in
    1|true|TRUE) printf 'true' ;;
    0|false|FALSE) printf 'false' ;;
    *)
      echo "ERROR: ${name} 必须为 0/1 或 false/true，当前值：${val}" >&2
      exit 1
      ;;
  esac
}

NPUGRAPH_EX_JSON="$(norm_bool ENABLE_NPUGRAPH_EX "$ENABLE_NPUGRAPH_EX")"
STATIC_KERNEL_JSON="$(norm_bool ENABLE_STATIC_KERNEL "$ENABLE_STATIC_KERNEL")"
CPU_BINDING_JSON="$(norm_bool ENABLE_CPU_BINDING "$ENABLE_CPU_BINDING")"
FLASHCOMM1_JSON="$(norm_bool ENABLE_FLASHCOMM1 "$ENABLE_FLASHCOMM1")"
SHARED_EXPERT_DP_JSON="$(norm_bool ENABLE_SHARED_EXPERT_DP "$ENABLE_SHARED_EXPERT_DP")"
SWA_REPLAY_JSON="$(norm_bool ENABLE_SWA_REPLAY "$ENABLE_SWA_REPLAY")"
ASYNC_SCHED_JSON="$(norm_bool ENABLE_ASYNC_SCHED "$ENABLE_ASYNC_SCHED")"
PREFIX_CACHE_JSON="$(norm_bool ENABLE_PREFIX_CACHE "$ENABLE_PREFIX_CACHE")"
ITER_LOG_JSON="$(norm_bool ENABLE_ITER_LOG "$ENABLE_ITER_LOG")"

# SWA 有界重放与 FlashComm1 互斥，启用 SWA 重放时自动降级关闭 FlashComm1
if [[ "$SWA_REPLAY_JSON" == "true" && "$FLASHCOMM1_JSON" == "true" ]]; then
  echo "[serve] WARN: ENABLE_SWA_REPLAY 与 enable_flashcomm1 互斥，本次强制 enable_flashcomm1=false" >&2
  FLASHCOMM1_JSON="false"
fi

for bin_name in MODEL_RUNNER_V2 ENABLE_DSPARK; do
  bin_val="${!bin_name}"
  if [[ "$bin_val" != "0" && "$bin_val" != "1" ]]; then
    echo "ERROR: ${bin_name} 必须为 0 或 1，当前值：${bin_val}" >&2
    exit 1
  fi
done

for int_name in API_PORT DP_RPC_PORT MAX_MODEL_LEN MAX_NUM_SEQS MAX_BATCHED_TOKENS BLOCK_SIZE DSPARK_NUM_TOKENS LOG_STATS_INTERVAL HCCL_CONNECT_TIMEOUT; do
  int_val="${!int_name:-}"
  if [[ ! "$int_val" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: ${int_name} 必须为正整数，当前值：${int_val:-<空>}" >&2
    exit 1
  fi
done

if [[ ! "$LOADER_THREADS" =~ ^[0-9]+$ ]]; then
  echo "ERROR: LOADER_THREADS 必须为非负整数（0 表示省略多线程配置），当前值：${LOADER_THREADS}" >&2
  exit 1
fi
if [[ ! "$SEED" =~ ^[0-9]+$ ]]; then
  echo "ERROR: SEED 必须为非负整数，当前值：${SEED}" >&2
  exit 1
fi

# ---------- 网络与集合通信 ----------
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
export no_proxy="127.0.0.1,localhost,${NODE0_IP},${LOCAL_IP}"
export NO_PROXY="$no_proxy"
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export HCCL_CONNECT_TIMEOUT="$HCCL_CONNECT_TIMEOUT"
export ASCEND_RT_VISIBLE_DEVICES="${ASCEND_RT_VISIBLE_DEVICES:-0,1,2,3,4,5,6,7}"
# 32GB 单卡场景启用可扩展内存段以降低 HBM 碎片率
export PYTORCH_NPU_ALLOC_CONF="${PYTORCH_NPU_ALLOC_CONF:-expandable_segments:True}"

if [[ "${HCCL_INTRA_ROCE_OVERRIDE:-}" == "0" || "${HCCL_INTRA_ROCE_OVERRIDE:-}" == "1" ]]; then
  export HCCL_INTRA_ROCE_ENABLE="$HCCL_INTRA_ROCE_OVERRIDE"
elif [[ "$TOPOLOGY" == "switch" ]]; then
  export HCCL_INTRA_ROCE_ENABLE=1
else
  export HCCL_INTRA_ROCE_ENABLE=0
fi

if [[ -n "${HCCL_OP_EXPANSION_MODE:-}" ]]; then
  export HCCL_OP_EXPANSION_MODE
fi
if [[ -n "${HCCL_BUFFSIZE:-}" ]]; then
  export HCCL_BUFFSIZE
fi

# ---------- 引擎运行与观测 ----------
export VLLM_USE_V2_MODEL_RUNNER="$MODEL_RUNNER_V2"
export VLLM_ENGINE_READY_TIMEOUT_S="${VLLM_ENGINE_READY_TIMEOUT_S:-36000}"
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS="${VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS:-3000}"
export VLLM_LOG_STATS_INTERVAL="$LOG_STATS_INTERVAL"
export PYTHONUNBUFFERED=1
export TZ="${LOG_TZ:-Asia/Shanghai}"

if [[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ]]; then
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
fi

additional_cfg="{\"enable_cpu_binding\":${CPU_BINDING_JSON},\"enable_flashcomm1\":${FLASHCOMM1_JSON},\"enable_shared_expert_dp\":${SHARED_EXPERT_DP_JSON},\"ascend_compilation_config\":{\"enable_npugraph_ex\":${NPUGRAPH_EX_JSON},\"enable_static_kernel\":${STATIC_KERNEL_JSON}}}"
compilation_cfg="{\"cudagraph_mode\":\"${CUDAGRAPH_MODE}\"}"

args=(
  serve "$MODEL_PATH"
  --served-model-name "$SERVED_MODEL_NAME"
  --data-parallel-address "$NODE0_IP"
  --data-parallel-rpc-port "$DP_RPC_PORT"
  --data-parallel-size 4
  --data-parallel-size-local 1
  --tensor-parallel-size 8
  --enable-expert-parallel
  --seed "$SEED"
  --max-model-len "$MAX_MODEL_LEN"
  --max-num-seqs "$MAX_NUM_SEQS"
  --max-num-batched-tokens "$MAX_BATCHED_TOKENS"
  --gpu-memory-utilization "$MEMORY_UTIL"
  --block-size "$BLOCK_SIZE"
  --quantization "$QUANTIZATION"
  --tokenizer-mode deepseek_v41
  --reasoning-parser deepseek_v41
  --tool-call-parser deepseek_v41
  --enable-auto-tool-choice
  --trust-remote-code
  --safetensors-load-strategy lazy
  --engram-config '{"cpu_offload":true,"dp_shared_memory":true}'
  --additional-config "$additional_cfg"
  --compilation-config "$compilation_cfg"
)

if [[ "$LOADER_THREADS" -gt 0 ]]; then
  args+=(--model-loader-extra-config "{\"enable_multithread_load\":true,\"num_threads\":${LOADER_THREADS}}")
fi

if [[ "$ASYNC_SCHED_JSON" == "true" ]]; then
  args+=(--async-scheduling)
fi
if [[ "$PREFIX_CACHE_JSON" == "true" ]]; then
  args+=(--enable-prefix-caching)
fi
if [[ "$ITER_LOG_JSON" == "true" ]]; then
  args+=(--enable-logging-iteration-details)
fi
if [[ "$SWA_REPLAY_JSON" == "true" ]]; then
  args+=(--swa-bounded-replay)
fi

if [[ "$NODE_RANK" == 0 ]]; then
  args+=(--host 0.0.0.0 --port "$API_PORT")
else
  args+=(--headless --data-parallel-start-rank "$NODE_RANK")
fi

if [[ -n "${KV_CACHE_DTYPE:-}" ]]; then
  args+=(--kv-cache-dtype "$KV_CACHE_DTYPE")
fi

if [[ "$ENABLE_DSPARK" == 1 ]]; then
  args+=(--speculative-config "{\"method\":\"dspark\",\"num_speculative_tokens\":${DSPARK_NUM_TOKENS},\"enforce_eager\":true}")
fi

printf '[%s] launching DeepSeek-V4.1-Flash: node_rank=%s local_ip=%s node0_ip=%s nic=%s variant=%s model=%s dp=4 tp=8 ep=32 max_len=%s max_seqs=%s max_batched=%s mem_util=%s dspark=%s graph=%s npugraph_ex=%s flashcomm1=%s shared_expert_dp=%s async=%s intra_roce=%s hccl_buf=%s\n' \
  "$(date -Iseconds 2>/dev/null || date)" \
  "$NODE_RANK" "$LOCAL_IP" "$NODE0_IP" "$NIC_NAME" \
  "$MODEL_VARIANT" "$MODEL_PATH" \
  "$MAX_MODEL_LEN" "$MAX_NUM_SEQS" "$MAX_BATCHED_TOKENS" "$MEMORY_UTIL" \
  "$ENABLE_DSPARK" "$CUDAGRAPH_MODE" "$NPUGRAPH_EX_JSON" "$FLASHCOMM1_JSON" \
  "$SHARED_EXPERT_DP_JSON" "$ASYNC_SCHED_JSON" "$HCCL_INTRA_ROCE_ENABLE" "${HCCL_BUFFSIZE:-default}"

exec vllm "${args[@]}"
