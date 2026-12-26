#!/usr/bin/env bash
export VLLM_GCU_ENABLE_PARALLEL_COMPUTE=1
export VLLM_GCU_DEEPSEEK_FUSION=1
export VLLM_GCU_ENABLE_SEQUENCE_PARALLEL=1
export TORCH_ECCL_ASYNC_ERROR_HANDLING=0
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export VLLM_ENGINE_READY_TIMEOUT_S=3600
export VLLM_GCU_RANK_LOG_PATH=/tmp/route_b3_final_rank_logs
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
  --gpu-memory-utilization 0.955 \
  --max-model-len 102400 \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8 \
  --trust-remote-code \
  --enable-expert-parallel \
  --tool-call-parser glm47 \
  --reasoning-parser glm45 \
  --enable-auto-tool-choice \
  --speculative-config '{"method":"mtp","num_speculative_tokens":3}' \
  --compilation_config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,3,4,8,12,16,20,24,28,32,36,40,44,48,52,56,60,64,68,72,76,80,84,88,92,96,100,104,108,112,116,120,124,128,132,136,140,144,148,152,156,160,164,168,172,176,180,184,188,192,196,200,204,208,212,216,220,224,228,232,236,240,244,248,252,256]}' \
  --additional_config '{"async_scheduling":true,"disable_dp_sampler":true,"set_cpu_affinity":true}' \
  --max-num-seqs 64 \
  --block-size 64 \
  --max-num-batched-tokens 384 \
  --api-server-count 1 \
  --enable-prompt-tokens-details \
  --enable-prefix-caching \
  --all2all-backend deepep_low_latency
