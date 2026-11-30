#!/usr/bin/env bash
# FILE: bench-throughput.sh —— 在 910B-1 宿主机执行：bash bench-throughput.sh
# 用 ASCII 随机数据集压整个双机服务；客户端跑在本机推理容器里（不额外拉镜像）。
set -euo pipefail
cd -- "$(dirname -- "$0")"
source "${ENV_FILE:-./cluster.env}"
# shellcheck disable=SC1091
source ./model-path.sh
apply_model_path || exit 2
: "${VLLM_API_KEY:?请先在 cluster.env 配置 API 密钥}"
export OPENAI_API_KEY="$VLLM_API_KEY"
export SERVICE_URL=${SERVICE_URL:-http://10.157.127.7:7000}
export MODEL=deepseek-v4.1-flash-1017
export MODEL_PATH
IMAGE=${IMAGE:-quay.io/ascend/vllm-ascend:v0.32.0rc1}

read_positive() {
  local value
  read -r -p "$2 [$3]: " value || { echo '输入结束，取消测试。' >&2; exit 2; }
  value=${value:-$3}
  [[ "$value" =~ ^[1-9][0-9]{0,8}$ ]] || {
    echo "$2 必须是 1～999999999 的整数。" >&2; exit 2;
  }
  printf -v "$1" '%s' "$value"
  export "$1"
}

read_positive INPUT_LEN '1. 输入长度（tokens）' 8192
read_positive OUTPUT_LEN '2. 输出长度（tokens）' 1
read_positive CONCURRENCY '3. 并发数' 8
read_positive NUM_PROMPTS '4. 总请求数' 64

if (( NUM_PROMPTS < CONCURRENCY )); then
  echo '提示：总请求数小于并发上限，实际并发不会超过总请求数。'
fi
export RUN_NAME=random-i$INPUT_LEN-o$OUTPUT_LEN-c$CONCURRENCY-n$NUM_PROMPTS
OUT_DIR=${OUT_DIR:-$PWD/bench-results-$(date +%Y%m%d-%H%M%S)-$$}
mkdir -p "$OUT_DIR"
OUT_DIR=$(cd "$OUT_DIR" && pwd)
echo "数据集=random，输入=${INPUT_LEN}，输出=${OUTPUT_LEN}，并发=${CONCURRENCY}，总请求=${NUM_PROMPTS}"

# 在线压测客户端禁用平台及通用插件，避免初始化 Ascend NPU。
docker run --rm -i --network host -e VLLM_PLUGINS= --entrypoint bash \
  -e OPENAI_API_KEY -e SERVICE_URL -e MODEL -e MODEL_PATH \
  -e INPUT_LEN -e OUTPUT_LEN -e CONCURRENCY -e NUM_PROMPTS -e RUN_NAME \
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver:ro \
  -v "$MODEL_PATH:$MODEL_PATH:ro" \
  -v "$OUT_DIR:/results" \
  "$IMAGE" -s <<'CONTAINER'
set -euo pipefail
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy

vllm bench serve --backend openai \
  --base-url "${SERVICE_URL%/}" --endpoint /v1/completions \
  --model "$MODEL" --tokenizer "$MODEL_PATH" \
  --tokenizer-mode deepseek_v41 \
  --dataset-name random \
  --random-input-len "$INPUT_LEN" --random-output-len "$OUTPUT_LEN" \
  --random-range-ratio 0 --random-prefix-len 0 \
  --num-prompts "$NUM_PROMPTS" --max-concurrency "$CONCURRENCY" \
  --request-rate inf --ignore-eos --seed 42 --ready-check-timeout-sec 0 \
  --extra-body "{\"temperature\":0,\"cache_salt\":\"$RUN_NAME-$RANDOM-$RANDOM\"}" \
  --save-result --result-dir /results --result-filename "$RUN_NAME.json" \
  2>&1 | tee "/results/$RUN_NAME.log"

# 使用服务实际统计的 token 数计算整轮吞吐。
python3 - <<'PY'
import json
import math
import os
from pathlib import Path
d = json.loads((Path('/results') / (os.environ['RUN_NAME'] + '.json')).read_text())
duration = d.get('duration', 0)
if (d.get('failed', 0) or d.get('completed') != int(os.environ['NUM_PROMPTS'])
        or not math.isfinite(duration) or duration <= 0):
    raise SystemExit('测试无效：存在失败请求、成功数不足或耗时异常，请查看日志。')
print('\n===== 本轮吞吐：整个服务 =====')
print(f"输入吞吐：{d['total_input_tokens'] / duration:.2f} tok/s")
print(f"输出吞吐：{d['total_output_tokens'] / duration:.2f} tok/s")
PY
CONTAINER

echo "结果和日志：$OUT_DIR"
