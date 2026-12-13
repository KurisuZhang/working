#!/bin/bash
set -euo pipefail

# start_decoder_offline.sh — D 侧解耦（离线）decoder 启动脚本
#
# 与在线版（LMCache-TPU/examples/pp4_pd/start_decoder.sh）的区别：
#   * 不依赖 MooncakeStore master / xpyd_proxy / P 侧集群 / RDMA IPoIB
#   * KV cache 直接读本地硬盘目录（fs:// 布局，由 LMCache-TPU 侧导出）
#   * vLLM 参数与在线 D 侧一致（TP8 / fp8_ds_mla / skip_last_n_tokens=1 /
#     PP_STAGE_COUNT=4 / max-model-len 与 P 侧对齐 180288）
#
# 用法（镜像容器内执行；vllm 由脚本自动设置 CUDA_VISIBLE_DEVICES）：
#   bash start_decoder_offline.sh --cache-dir /data/d_decouple_export \
#       [--model-path /data/GLM-5.3] [--port 26300] [--gpu 0,1,2,3,4,5,6,7] \
#       [--log decoder_offline.log]
#
# 前置条件：
#   1. 镜像 vllm/vllm-openai:v0.26.0-cu129（含 LMCache 0.5.6 + LMCache-GPU）
#   2. 模型权重位于 --model-path（默认 /data/GLM-5.3，须与生成 cache 时同路径，
#      因 model_name 参与 KV key）
#   3. ${cache-dir}/kv_cache 下已就位导出的 *.data 文件
#   4. PP_LAYER_PARTITION 须与导出该 cache 的 P 侧 VLLM_PP_LAYER_PARTITION
#      一致（默认 18,20,20,20）；不一致会导致 per-stage 层计数错、KV 组装错位
#

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

CACHE_DIR=""
MODEL_PATH="/data/GLM-5.3"
PORT=26300
GPU_IDS="0,1,2,3,4,5,6,7"
PP_STAGE_COUNT=4
# P 侧 PP 层分区（须与导出此 cache 的 P 侧 VLLM_PP_LAYER_PARTITION
# 一致。GLM-5.3 cache 由 [18,20,20,20] 生成）
PP_LAYER_PARTITION="${PP_LAYER_PARTITION:-18,20,20,20}"
KV_CACHE_DTYPE="fp8_ds_mla"
LOG_FILE="decoder_offline.log"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cache-dir)    CACHE_DIR="$2"; shift 2 ;;
        --model-path)   MODEL_PATH="$2"; shift 2 ;;
        --port)         PORT="$2"; shift 2 ;;
        --gpu)          GPU_IDS="$2"; shift 2 ;;
        --log)          LOG_FILE="$2"; shift 2 ;;
        --help|-h)
            sed -n '4,20p' "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown option: $1" >&2; exit 1 ;;
    esac
done

if [[ -z "${CACHE_DIR}" ]]; then
    echo "[ERROR] --cache-dir is required" >&2
    exit 1
fi
if [[ ! -d "${CACHE_DIR}/kv_cache" ]]; then
    echo "[ERROR] ${CACHE_DIR}/kv_cache not found (export first)" >&2
    exit 1
fi

# 全部输出（启动横幅 + vllm 日志）实时双写：终端 + 日志文件
mkdir -p "$(dirname "${LOG_FILE}")"
exec > >(tee "${LOG_FILE}") 2>&1

N_FILES=$(ls "${CACHE_DIR}/kv_cache" | wc -l)
echo "cache dir: ${CACHE_DIR}/kv_cache (${N_FILES} files)"

TP_SIZE=$(echo "${GPU_IDS}" | awk -F',' '{print NF}')

echo "========================================="
echo " Offline Decoder (fs:// mode, PD)"
echo "========================================="
echo " Model:          ${MODEL_PATH}"
echo " PP stages:      ${PP_STAGE_COUNT}"
echo " PP partition:   ${PP_LAYER_PARTITION}"
echo " KV cache dtype: ${KV_CACHE_DTYPE}"
echo " Port:           ${PORT}"
echo " GPUs:           ${GPU_IDS}"
echo " Log file:       ${LOG_FILE}"
echo "========================================="

# 运行时替换配置中的 {CACHE_DIR} 占位符
EFFECTIVE_CONFIG="/tmp/lmserver-decoder-fs-${PORT}.yaml"
sed "s#{CACHE_DIR}#${CACHE_DIR}#" "${SCRIPT_DIR}/lmserver-decoder-fs.yaml" > "${EFFECTIVE_CONFIG}"
echo "effective config: ${EFFECTIVE_CONFIG}"

# PD 还原模式(固定): P 侧交付 cache + 首 token id 两个文件, 客户端把
# 首 token 拼到 prompt 末尾发送(与在线 D 相同的输入结构), skip=1 恰好
# 剪掉该追加 token, lookup 覆盖原始 prompt, 与 P 侧存的 chunk 哈希链
# 对齐; decoder 只重算这 1 个追加 token。
# 首 token 文件须就位: {CACHE_DIR}/first_tokens.json
if [[ ! -f "${CACHE_DIR}/first_tokens.json" ]]; then
    echo "[ERROR] ${CACHE_DIR}/first_tokens.json 不存在 (P 侧交付件, 与 kv_cache/ 并列)" >&2
    exit 1
fi
KV_TRANSFER_CONFIG=$(printf '{"kv_connector":"LMCacheGpuConnectorV1Dynamic","kv_role":"kv_consumer","kv_connector_module_path":"lmcache_gpu.integration.vllm.lmcache_gpu_connector_v1","kv_connector_extra_config":{"discard_partial_chunks":false,"lmcache_rpc_port":"consumer1","skip_last_n_tokens":1,"http_port":"%s"}}' \
    "${PORT}")

export PP_STAGE_COUNT=${PP_STAGE_COUNT}
export LMCACHE_LOG_LEVEL=INFO
# 额外 vllm 参数透传（如验证用 --no-enable-prefix-caching）
EXTRA_ARGS=(${VLLM_EXTRA_ARGS:-})

# 清理上一轮遗留 vllm 进程（沿用在线脚本经验：孤儿 Worker 会占显存）
pkill -9 -f "vllm serve" 2>/dev/null || true
pkill -9 -f "vllm.entrypoints" 2>/dev/null || true
pkill -9 -f "VLLM::" 2>/dev/null || true
sleep 2

echo "Starting offline decoder: TP=${TP_SIZE} on GPU ${GPU_IDS}, port ${PORT}"
env \
  PYTHONHASHSEED=100126 \
  LMCACHE_CONFIG_FILE="${EFFECTIVE_CONFIG}" \
  LMCACHE_PD_VERIFY="${LMCACHE_PD_VERIFY:-0}" \
  PP_STAGE_COUNT=${PP_STAGE_COUNT} \
  PP_LAYER_PARTITION="${PP_LAYER_PARTITION}" \
  LMCACHE_USE_EXPERIMENTAL=True \
  VLLM_ENABLE_V1_MULTIPROCESSING=1 \
  VLLM_WORKER_MULTIPROC_METHOD=spawn \
  CUDA_VISIBLE_DEVICES="${GPU_IDS}" \
  vllm serve "${MODEL_PATH}" \
    --port "${PORT}" \
    --served-model-name vllm \
    --tensor-parallel-size "${TP_SIZE}" \
    --gpu_memory_utilization 0.85 \
    --max-model-len 180288 \
    --kv-cache-dtype "${KV_CACHE_DTYPE}" \
    ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"} \
    --kv-transfer-config "${KV_TRANSFER_CONFIG}"
