#!/usr/bin/env bash
set -euo pipefail
source /deploy/cluster.env
# vLLM 原生读取此环境变量；缺失或为空时拒绝启动。
: "${VLLM_API_KEY:?请在 cluster.env 中设置非空 VLLM_API_KEY}"
export VLLM_API_KEY
[[ "$NODE_RANK" == 0 || "$NODE_RANK" == 1 ]]
[[ -f "$MODEL_PATH/config.json" ]]
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export ASCEND_RT_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export VLLM_USE_V2_MODEL_RUNNER="$MODEL_RUNNER_V2"
export VLLM_ENGINE_READY_TIMEOUT_S=36000
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=3000
if [[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ]]; then
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
fi
args=(serve "$MODEL_PATH" --host 0.0.0.0 --port 7000
      --served-model-name deepseek-v4.1-flash-1017
      --data-parallel-address "$NODE0_IP" --data-parallel-rpc-port 13399
      --data-parallel-size 2 --data-parallel-size-local 1
      --tensor-parallel-size 8 --enable-expert-parallel
      --max-model-len "$MAX_MODEL_LEN" --max-num-seqs "$MAX_NUM_SEQS"
      --max-num-batched-tokens "$MAX_BATCHED_TOKENS"
      --gpu-memory-utilization "$MEMORY_UTIL" --block-size 128
      --quantization ascend --tokenizer-mode deepseek_v41
      --reasoning-parser deepseek_v41 --tool-call-parser deepseek_v41
      --enable-auto-tool-choice --trust-remote-code
      --safetensors-load-strategy lazy
      --model-loader-extra-config '{"enable_multithread_load":true,"num_threads":128}'
      --additional-config '{"enable_cpu_binding":true,"ascend_compilation_config":{"enable_npugraph_ex":false,"enable_static_kernel":false}}'
      --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY"}')
if [[ "$NODE_RANK" == 1 ]]; then
  args+=(--headless --data-parallel-start-rank 1)
fi
if [[ "$ENABLE_DSPARK" == 1 ]]; then
  args+=(--speculative-config '{"method":"dspark","num_speculative_tokens":5,"enforce_eager":true}')
fi
exec vllm "${args[@]}"

