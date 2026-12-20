#!/usr/bin/env bash
# FILE: run_l600_sglang.example.sh —— 燧原 L600 单机 8 卡压测启动模板（直接复用已有镜像 sglang_client:v1）
#
# 注意事项：
#   1. 严格复用 L600 本地已有镜像 sglang_client:v1（不新拉镜像、不修改原镜像名），所有产物写入 /data/catl；
#   2. 若需常驻容器免重复启停，可先执行：
#        docker run -d --name sglang-bench-cpu --network host --restart unless-stopped \
#          --entrypoint bash \
#          -e HF_ENDPOINT=https://hf-mirror.com -e HF_HOME=/data/catl/hf_cache \
#          -v /data/catl:/data/catl -v /data/models:/data/models:ro \
#          sglang_client:v1 -c "sleep infinity"
#   3. 上机后先做一次接口自检：
#        docker exec sglang-bench-cpu python3 /data/catl/bench-kit/sglang_bench_adapter.py self-check
#   4. 正式开跑前务必先带 DRY_RUN=1 预览：
#        DRY_RUN=1 CONCURRENCIES="4,128" bash /data/catl/bench-kit/run_l600_sglang.example.sh
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

export HARDWARE_NAME="${HARDWARE_NAME:-Enflame-L600-1x8}"
export NUM_CARDS="${NUM_CARDS:-8}"
export NUM_NODES="${NUM_NODES:-1}"
export DP_SIZE="${DP_SIZE:-1}"
export PRECISION="${PRECISION:-FP8}"
export ENGINE="${ENGINE:-vllm-ttcu-030}"

# 压测客户端固定复用 L600 本地已有镜像 sglang_client:v1（内置上游 sglang 0.5.19）
export BENCH_CLIENT="sglang"
export BENCH_IMAGE="${BENCH_IMAGE:-sglang_client:v1}"
# 默认使用常驻容器 docker-exec；若未起常驻容器，可设 EXEC_MODE=docker-run
export EXEC_MODE="${EXEC_MODE:-docker-exec}"
export DOCKER_CONTAINER="${DOCKER_CONTAINER:-sglang-bench-cpu}"

# 若 L600 服务端跑 vLLM (vllm_ttcu_030)，推荐 BACKEND=vllm-chat（与 910B 原始 chunk ITL 完全同口径）；
# 若 L600 服务端跑 SGLang，可改 BACKEND=sglang-oai-chat 并可选设 SGLANG_CACHE_REPORT=1。
export BACKEND="${BACKEND:-vllm-chat}"
export SERVICE_URL="${SERVICE_URL:-http://127.0.0.1:8000}"
export MODEL="${MODEL:-deepseek-v4.1-flash-1017}"
export TOKENIZER_DIR="${TOKENIZER_DIR:-/data/models/DeepSeek-V4.1-Flash-1017}"
export OPENAI_API_KEY="${OPENAI_API_KEY:-EMPTY}"

# 轨道：speed_bench（主轨）| prefix_rep_paired（随机算力基线）| gsp_native（SGLang 原生对表轨）
export TRACK="${TRACK:-speed_bench}"
export DATASET_DIR="${DATASET_DIR:-/data/catl/datasets/track_b_speedbench}"
export MODES="${MODES:-pure-p,pure-d,colocated,cold-p}"
export CONCURRENCIES="${CONCURRENCIES:-1,4,8,16,32,64,128}"
export OUT_ROOT="${OUT_ROOT:-/data/catl/results/l600}"

if [[ -f "$SCRIPT_DIR/run_bench_suite.sh" ]]; then
  SUITE_SH="$SCRIPT_DIR/run_bench_suite.sh"
elif [[ -f "$SCRIPT_DIR/bench-kit/run_bench_suite.sh" ]]; then
  SUITE_SH="$SCRIPT_DIR/bench-kit/run_bench_suite.sh"
else
  SUITE_SH="/data/catl/bench-kit/run_bench_suite.sh"
fi
exec bash "$SUITE_SH"
