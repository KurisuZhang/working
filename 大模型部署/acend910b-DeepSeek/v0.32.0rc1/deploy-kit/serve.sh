#!/usr/bin/env bash
# FILE: serve.sh —— 容器内前台启动 vLLM Ascend（node0 = head/API，node1 = headless）
# 参数基线：vllm-ascend v0.32.0rc1 官方 DeepSeek-V4.1-Flash A2 双机共置（DP2/TP8/EP16）
# 注意：本脚本只负责组装并 exec vllm；后台化与日志按天切分见 serve-bg.sh / logsplit.py
set -euo pipefail

die() { echo "[serve] ERROR: $*" >&2; exit 1; }
note() { echo "[serve] $*"; }

CLUSTER_ENV=${CLUSTER_ENV:-/deploy/cluster.env}
PATCH_SCRIPT=${PATCH_SCRIPT:-/deploy/patch-allgather.py}
[[ -r "$CLUSTER_ENV" ]] || die "缺少配置文件: $CLUSTER_ENV"
# shellcheck disable=SC1090
source "$CLUSTER_ENV"

# MODEL_PATH 容错解析：容器内同样生效（模型目录按解析后的真实路径只读挂载）。
DEPLOY_ROOT=$(cd -- "$(dirname -- "$CLUSTER_ENV")" && pwd)
[[ -r "$DEPLOY_ROOT/model-path.sh" ]] || die "部署包不完整：缺少 $DEPLOY_ROOT/model-path.sh"
# shellcheck disable=SC1091
source "$DEPLOY_ROOT/model-path.sh"
apply_model_path || die "模型不可读（见上方候选与处理建议）"

# ---------- 配置校验：不确定就显式失败，不静默降级 ----------
: "${VLLM_API_KEY:?请在 cluster.env 中设置非空 VLLM_API_KEY}"
export VLLM_API_KEY
[[ "${NODE_RANK:-}" == 0 || "${NODE_RANK:-}" == 1 ]] || die "NODE_RANK 必须是 0 或 1"
[[ "${TOPOLOGY:-}" == switch || "${TOPOLOGY:-}" == b2b ]] || die "TOPOLOGY 必须是 switch 或 b2b"
for v in MAX_MODEL_LEN MAX_NUM_SEQS MAX_BATCHED_TOKENS SPEC_NUM_TOKENS LOG_STATS_INTERVAL LOG_KEEP_DAYS; do
  [[ "${!v:-}" =~ ^[1-9][0-9]*$ ]] || die "$v 必须是正整数（当前: ${!v:-<未设置>}）"
done
for v in MODEL_RUNNER_V2 ENABLE_DSPARK ENABLE_ASYNC_SCHED ENABLE_PREFIX_CACHE \
         ENABLE_FLASHCOMM1 ENABLE_SHARED_EXPERT_DP ENABLE_NPUGRAPH_EX \
         ENABLE_STATIC_KERNEL ENABLE_SWA_REPLAY ENABLE_ITER_LOG; do
  [[ "${!v:-}" == 0 || "${!v:-}" == 1 ]] || die "$v 必须是 0 或 1（当前: ${!v:-<未设置>}）"
done
case "${MEMORY_UTIL:-}" in
  0.*|1|1.0) ;;
  *) die "MEMORY_UTIL 应为 0.x 或 1（当前: ${MEMORY_UTIL:-<未设置>}）" ;;
esac
command -v vllm >/dev/null 2>&1 || die "容器内找不到 vllm 命令"

# ---------- 网络与集合通信 ----------
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
export no_proxy="127.0.0.1,localhost,${NODE0_IP},${LOCAL_IP}"
export NO_PROXY="$no_proxy"
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export HCCL_BUFFSIZE=1024
export HCCL_CONNECT_TIMEOUT=1200
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export ASCEND_RT_VISIBLE_DEVICES="${ASCEND_RT_VISIBLE_DEVICES:-0,1,2,3,4,5,6,7}"

if [[ "${HCCL_INTRA_ROCE_OVERRIDE:-}" == "0" || "${HCCL_INTRA_ROCE_OVERRIDE:-}" == "1" ]]; then
  # 调优项 T0：显式覆盖（两台必须一致），用于对比节点内走 RoCE 还是 HCCS
  export HCCL_INTRA_ROCE_ENABLE="$HCCL_INTRA_ROCE_OVERRIDE"
  note "HCCL_INTRA_ROCE_ENABLE=$HCCL_INTRA_ROCE_ENABLE（由 HCCL_INTRA_ROCE_OVERRIDE 覆盖，TOPOLOGY=$TOPOLOGY）"
elif [[ "$TOPOLOGY" == switch ]]; then
  # 官方 A2 口径：节点内 HCCL 也走 RoCE（需要 8 个 NPU 口经交换机互达）
  export HCCL_INTRA_ROCE_ENABLE=1
else
  export HCCL_INTRA_ROCE_ENABLE=0
fi

# ---------- 引擎超时与观测 ----------
export VLLM_USE_V2_MODEL_RUNNER="$MODEL_RUNNER_V2"
export VLLM_ENGINE_READY_TIMEOUT_S=36000          # 权重 781 GB，加载远超默认 600 s
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=3000    # 长上下文 prefill 留足时间
export VLLM_LOG_STATS_INTERVAL="$LOG_STATS_INTERVAL"
export PYTHONUNBUFFERED=1
export TZ="${LOG_TZ:-Asia/Shanghai}"   # 引擎日志时间戳用本地时间

if [[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ]]; then
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
fi

# ---------- 背靠背兜底门禁（交换机组网不会走到这里）----------
if [[ "$TOPOLOGY" == b2b ]]; then
  if ! python3 "$PATCH_SCRIPT" --verify >/dev/null 2>&1; then
    die "TOPOLOGY=b2b 需要 ALLGATHER 补丁，但当前未打：请在容器内执行 python3 $PATCH_SCRIPT"
  fi
fi

# ---------- SWA 有界重放与 FlashComm1 互斥 ----------
FC=$ENABLE_FLASHCOMM1
if [[ "$ENABLE_SWA_REPLAY" == 1 && "$ENABLE_FLASHCOMM1" == 1 ]]; then
  note "WARN: ENABLE_SWA_REPLAY=1 与 enable_flashcomm1 不兼容，本次强制 enable_flashcomm1=false"
  FC=0
fi

to_bool() { if [[ "$1" == 1 ]]; then printf 'true'; else printf 'false'; fi; }

ADDITIONAL_CONFIG=$(printf '{"ascend_compilation_config":{"enable_npugraph_ex":%s,"enable_static_kernel":%s},"enable_cpu_binding":true,"enable_flashcomm1":%s,"enable_shared_expert_dp":%s}' \
  "$(to_bool "$ENABLE_NPUGRAPH_EX")" "$(to_bool "$ENABLE_STATIC_KERNEL")" \
  "$(to_bool "$FC")" "$(to_bool "$ENABLE_SHARED_EXPERT_DP")")

args=(serve "$MODEL_PATH"
      --host 0.0.0.0 --port 7000
      --served-model-name deepseek-v4.1-flash-1017
      --data-parallel-address "$NODE0_IP" --data-parallel-rpc-port 13399
      --data-parallel-size 2 --data-parallel-size-local 1
      --tensor-parallel-size 8 --enable-expert-parallel
      --seed 1024
      --max-model-len "$MAX_MODEL_LEN"
      --max-num-seqs "$MAX_NUM_SEQS"
      --max-num-batched-tokens "$MAX_BATCHED_TOKENS"
      --gpu-memory-utilization "$MEMORY_UTIL"
      --block-size 128
      --quantization ascend
      --tokenizer-mode deepseek_v41
      --reasoning-parser deepseek_v41
      --tool-call-parser deepseek_v41
      --enable-auto-tool-choice
      --trust-remote-code
      --safetensors-load-strategy lazy
      --engram-config '{"cpu_offload":true,"dp_shared_memory":true}'
      --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY"}'
      --additional-config "$ADDITIONAL_CONFIG")

if [[ "$ENABLE_ASYNC_SCHED" == 1 ]]; then args+=(--async-scheduling); fi
if [[ "$ENABLE_PREFIX_CACHE" == 1 ]]; then args+=(--enable-prefix-caching); fi
if [[ "$ENABLE_ITER_LOG" == 1 ]]; then args+=(--enable-logging-iteration-details); fi
if [[ "$ENABLE_SWA_REPLAY" == 1 ]]; then args+=(--swa-bounded-replay); fi
if [[ "$ENABLE_DSPARK" == 1 ]]; then
  args+=(--speculative-config "{\"method\":\"dspark\",\"num_speculative_tokens\":${SPEC_NUM_TOKENS},\"enforce_eager\":true}")
fi
if [[ "$NODE_RANK" == 1 ]]; then
  args+=(--headless --data-parallel-start-rank 1)
fi

# ---------- 启动前把关键决策写进日志，事后可核对实际生效的配置 ----------
note "NODE_RANK=$NODE_RANK TOPOLOGY=$TOPOLOGY HCCL_INTRA_ROCE_ENABLE=$HCCL_INTRA_ROCE_ENABLE"
note "DSPARK=$ENABLE_DSPARK SPEC_TOKENS=$SPEC_NUM_TOKENS MRV2=$MODEL_RUNNER_V2 ITER_LOG=$ENABLE_ITER_LOG"
note "ACTIVE: max_model_len=$MAX_MODEL_LEN max_num_seqs=$MAX_NUM_SEQS batched_tokens=$MAX_BATCHED_TOKENS mem_util=$MEMORY_UTIL"
note "ACTIVE: engram_cpu_offload=true dp_shared_memory_requested=true local_dp_ranks=1 flashcomm1=$FC npugraph_ex=$ENABLE_NPUGRAPH_EX static_kernel=$ENABLE_STATIC_KERNEL"
note "exec: vllm ${args[*]}"

exec vllm "${args[@]}"
