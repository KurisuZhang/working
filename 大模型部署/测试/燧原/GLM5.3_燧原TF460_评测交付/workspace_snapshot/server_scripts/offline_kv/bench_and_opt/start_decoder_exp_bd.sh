#!/bin/bash
# GLM-5.3 离线 decoder —— KV 从 Mooncake store 读
# 机型：8 卡 TP=8，PP 异构 4 stage（与导出的 pp_size=4 对齐）
set -uo pipefail

export PYTHONHASHSEED=100126
export PP_STAGE_COUNT=4
export PP_LAYER_PARTITION=18,20,20,20
export LMCACHE_USE_EXPERIMENTAL=True
export LMCACHE_LOG_LEVEL=INFO
export PD_DEBUG_LOG=1
export VLLM_ENABLE_V1_MULTIPROCESSING=1
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export VLLM_ENGINE_READY_TIMEOUT_S=7200
export TURBO_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export TTCU_AUTOPATCH=1
export LMCACHE_GPU_SRC=/data/ningde/diff/LMCache-GPU
export LMCACHE_CONFIG_FILE=/root/pd/decoder-mooncake.yaml
unset LMCACHE_TTCU_SKIP_VLLM_CP_GATHER TOPS_VISIBLE_DEVICES

PORT=${PORT:-26300}
LOG=/tmp/decoder_exp_bd.log
mkdir -p /root/pd /root/mkc
rm -f "$LOG"

KV_CFG=$(printf '{"kv_connector":"LMCacheTtcuConnectorV1Dynamic","kv_role":"kv_consumer","kv_connector_module_path":"lmcache_ttcu.integration.vllm.lmcache_ttcu_connector_v1","kv_connector_extra_config":{"discard_partial_chunks":false,"skip_last_n_tokens":1,"lmcache_rpc_port":"consumer1","http_port":"%s"}}' "$PORT")

CUDAGRAPH_SIZES='1,2,3,4,5,6,7,8,12,16,20,24,28,32,36,40,44,48,52,56,60,64,68,72,76,80,84,88,92,96,100,104,108,112,116,120,124,128'

setsid bash -c "echo \$\$ > /root/pd/dec.pid; exec /usr/local/bin/vllm serve /data/models/glm-5.3 \
  --host 0.0.0.0 --port ${PORT} --served-model-name vllm \
  --tensor-parallel-size 8 --trust-remote-code \
  --dtype bfloat16 --quantization fp8 \
  --kv-cache-dtype fp8_ds_mla --block-size 256 \
  --max-model-len 32000 --gpu-memory-utilization 0.85 \
  --max-num-seqs 64 --max-num-batched-tokens 8192 \
  --no-enable-log-requests --enable-prefix-caching \
  --compilation-config '{\"cudagraph_mode\":\"FULL_DECODE_ONLY\",\"cudagraph_capture_sizes\":[${CUDAGRAPH_SIZES}]}' \
  --kv-transfer-config '${KV_CFG}'" \
  < /dev/null > "$LOG" 2>&1 &

sleep 3
echo "  decoder pid=$(cat /root/pd/dec.pid 2>/dev/null)  port=${PORT}  cards=0-7(TP=8)"
echo "  log=$LOG"
