#!/usr/bin/env bash
export VLLM_GCU_ENABLE_PARALLEL_COMPUTE=1
export VLLM_GCU_DEEPSEEK_FUSION=1
export VLLM_GCU_ENABLE_SEQUENCE_PARALLEL=1
export TORCH_ECCL_ASYNC_ERROR_HANDLING=0
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export VLLM_ENGINE_READY_TIMEOUT_S=3600
export VLLM_GCU_RANK_LOG_PATH=/tmp/route_b1_rank_logs
mkdir -p "$VLLM_GCU_RANK_LOG_PATH"
export VLLM_USE_V1=1
export PYTORCH_EFML_BASED_GCU_CHECK=1
export PYTORCH_TTCU_ALLOC_CONF=expandable_segments:True
export TORCHGCU_INDUCTOR_ENABLE=0
export TORCH_ECCL_AVOID_RECORD_STREAMS=1
export TOPS_STREAM_SCHEDULE_CREDIT=4
export VLLM_MOE_DP_CHUNK_SIZE=256
export VLLM_GCU_DEEPEP_USE_FP8_DISPATCH=1
export VLLM_GCU_MAX_CHUNKED_PREFILL_WORKSPACE=1
export VLLM_USE_DEEP_GEMM_E8M0=0
export VLLM_DEEP_GEMM_WARMUP=skip
export VLLM_SHARED_EXPERTS_STREAM_TOKEN_THRESHOLD=-1
export TRITON_GCU_COMPILE_TIME=1

vllm serve /data/models/glm-5.3 \
  --host 0.0.0.0 \
  --port 9090 \
  --data-parallel-size 8 \
  --gpu-memory-utilization 0.94 \
  --max-model-len 262144 \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8 \
  --trust-remote-code \
  --enable-expert-parallel \
  --tool-call-parser glm47 \
  --reasoning-parser glm45 \
  --enable-auto-tool-choice \
  --speculative-config '{"method":"mtp","num_speculative_tokens":5}' \
  --compilation_config '{"cudagraph_mode":"FULL_AND_PIECEWISE"}' \
  --additional_config '{"async_scheduling":true,"disable_dp_sampler":true,"set_cpu_affinity":true}' \
  --max-num-seqs 64 \
  --block-size 64 \
  --max-num-batched-tokens 4096 \
  --api-server-count 1 \
  --enable-prompt-tokens-details \
  --enable-prefix-caching \
  --all2all-backend deepep_high_throughput
