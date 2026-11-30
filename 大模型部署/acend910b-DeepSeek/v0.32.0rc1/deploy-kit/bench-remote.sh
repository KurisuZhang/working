#!/usr/bin/env bash
# FILE: bench-remote.sh —— 在能够访问推理服务的 Linux 压测服务器运行。
set -euo pipefail

export OPENAI_API_KEY=${OPENAI_API_KEY:-${VLLM_API_KEY:-}}
: "${OPENAI_API_KEY:?请先设置 OPENAI_API_KEY 为推理服务的 API Key}"
export SERVICE_URL=${SERVICE_URL:-http://10.157.127.7:7000}
export MODEL=${MODEL:-deepseek-v4.1-flash-1017}
TOKENIZER_DIR=${TOKENIZER_DIR:-/data/bench-tokenizer}
for file in config.json tokenizer.json tokenizer_config.json; do
  [[ -f "$TOKENIZER_DIR/$file" && -r "$TOKENIZER_DIR/$file" ]] || {
    echo "缺少或无法读取 ${TOKENIZER_DIR}/${file}，请先复制服务端的 tokenizer 和配置文件。" >&2
    exit 2
  }
done
TOKENIZER_DIR=$(cd "$TOKENIZER_DIR" && pwd)

# 仅使用 vLLM 官方 CPU 镜像；通算或 GPU 服务器均作为 HTTP 压测客户端。
case "$(uname -m)" in
  x86_64|amd64) IMAGE=vllm/vllm-openai-cpu:v0.32.0-x86_64 ;;
  aarch64|arm64) IMAGE=vllm/vllm-openai-cpu:v0.32.0-arm64 ;;
  *) echo '本脚本支持 Linux x86_64 或 ARM64 压测服务器。' >&2; exit 2 ;;
esac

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
  echo '提示：实际并发不会超过总请求数。'
fi

export RUN_NAME=random-i$INPUT_LEN-o$OUTPUT_LEN-c$CONCURRENCY-n$NUM_PROMPTS
OUT_DIR=${OUT_DIR:-$PWD/bench-results-$(date +%Y%m%d-%H%M%S)-$$}
mkdir -p "$OUT_DIR"
OUT_DIR=$(cd "$OUT_DIR" && pwd)
echo "服务：${SERVICE_URL}；镜像：${IMAGE}"
echo "数据集=random，输入=${INPUT_LEN}，输出=${OUTPUT_LEN}，并发=${CONCURRENCY}，总请求=${NUM_PROMPTS}"

# 客户端只做分词和 HTTP 压测，禁用插件，不映射加速卡或驱动。
docker run --rm -i --network host -e VLLM_PLUGINS= --entrypoint bash \
  -e OPENAI_API_KEY -e SERVICE_URL -e MODEL \
  -e INPUT_LEN -e OUTPUT_LEN -e CONCURRENCY -e NUM_PROMPTS -e RUN_NAME \
  -v "$TOKENIZER_DIR:/tokenizer:ro" \
  -v "$OUT_DIR:/results" \
  "$IMAGE" -s <<'CONTAINER'
set -euo pipefail
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy

vllm bench serve \
  --backend openai \
  --base-url "${SERVICE_URL%/}" --endpoint /v1/completions \
  --model "$MODEL" --tokenizer /tokenizer --tokenizer-mode deepseek_v41 \
  --dataset-name random \
  --random-input-len "$INPUT_LEN" --random-output-len "$OUTPUT_LEN" \
  --random-range-ratio 0 --random-prefix-len 0 \
  --num-prompts "$NUM_PROMPTS" --max-concurrency "$CONCURRENCY" \
  --request-rate inf --ignore-eos --seed 42 --ready-check-timeout-sec 0 \
  --extra-body "{\"temperature\":0,\"cache_salt\":\"$RUN_NAME-$RANDOM-$RANDOM\"}" \
  --save-result --result-dir /results --result-filename "$RUN_NAME.json" \
  2>&1 | tee "/results/$RUN_NAME.log"

python3 - <<'PY'
import json
import math
import os
from pathlib import Path

path = Path('/results') / (os.environ['RUN_NAME'] + '.json')
d = json.loads(path.read_text())
duration = d.get('duration', 0)
if (d.get('failed', 0) or d.get('completed') != int(os.environ['NUM_PROMPTS'])
        or not math.isfinite(duration) or duration <= 0):
    raise SystemExit('测试无效：存在失败请求、成功数不足或耗时异常，请查看日志。')
print('\n===== 本轮吞吐：整个远程服务 =====')
print(f"输入吞吐：{d['total_input_tokens'] / duration:.2f} tok/s")
print(f"输出吞吐：{d['total_output_tokens'] / duration:.2f} tok/s")
PY
CONTAINER

echo "结果和日志：$OUT_DIR"
