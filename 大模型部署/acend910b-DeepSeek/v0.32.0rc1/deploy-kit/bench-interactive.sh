#!/usr/bin/env bash
# FILE: bench-interactive.sh —— 在任一台宿主机执行；调用本机现有容器中的 vllm bench。
#
# 数据集：random —— 固定长度的随机 token 文本，不是真实语料，也不评测模型质量。
# 多轮测量：默认每轮带新的 cache_salt，避免同一种子生成的相同 prompt 命中服务端
#           prefix cache（否则第二轮会明显更快，被误读成"性能更好"）。
#           想复现缓存命中：BENCH_CACHE_SALT=fixed bash bench-interactive.sh
set -euo pipefail
cd -- "$(dirname -- "$0")"
source "${ENV_FILE:-./cluster.env}"
# shellcheck disable=SC1091
source ./model-path.sh
apply_model_path || exit 2
: "${VLLM_API_KEY:?请先在 cluster.env 中配置 API 密钥}"
: "${NODE0_IP:?请先配置主节点地址}"
: "${LOG_DIR:?请先配置日志目录}"
[[ "$NODE_RANK" == 0 || "$NODE_RANK" == 1 ]] || {
  echo 'NODE_RANK 必须是 0 或 1' >&2; exit 1;
}
CONTAINER_NAME="dsv41-032-node${NODE_RANK}"

# 输入合法整数；回车使用默认值。随机种子允许 0。
read_number() {
  local target="$1" label="$2" default="$3" minimum="$4" maximum="$5" value
  read -r -p "$label [$default]: " value || {
    echo '输入结束，取消测试。' >&2; exit 1;
  }
  value="${value:-$default}"
  [[ "$value" =~ ^[0-9]{1,10}$ ]] || {
    echo "$label 必须是整数。" >&2; exit 1;
  }
  value=$((10#$value))
  (( value >= minimum && value <= maximum )) || {
    echo "${label} 必须在 ${minimum}～${maximum} 之间。" >&2; exit 1;
  }
  printf -v "$target" '%s' "$value"
}

read_number NUM_PROMPTS '总请求数' 100 1 2147483647
read_number CONCURRENCY '最大并发数' 8 1 2147483647
read_number SEED '随机种子' 42 0 4294967295
read_number PORT '第一台 API 端口' 7000 1 65535
read_number INPUT_LEN '每请求输入 token 数' 1024 1 2147483647
read_number OUTPUT_LEN '每请求输出 token 数' 128 1 2147483647

if (( CONCURRENCY > NUM_PROMPTS )); then
  echo '提示：并发上限高于总请求数，实际并发不会超过总请求数。'
fi
RUN_ID="bench-$(date +%Y%m%d-%H%M%S)-$$"
if [[ "${BENCH_CACHE_SALT:-}" == "fixed" ]]; then
  CACHE_SALT="bench-fixed-salt"
  echo '注意：BENCH_CACHE_SALT=fixed，多轮之间会命中 prefix cache，数字偏乐观。'
else
  CACHE_SALT="${BENCH_CACHE_SALT:-$RUN_ID-$RANDOM$RANDOM}"
fi
mkdir -p "$LOG_DIR/bench"
printf '\n目标：http://%s:%s/v1/chat/completions\n' "$NODE0_IP" "$PORT"
printf '请求=%s，并发上限=%s，种子=%s，输入=%s，输出=%s tokens\n' \
  "$NUM_PROMPTS" "$CONCURRENCY" "$SEED" "$INPUT_LEN" "$OUTPUT_LEN"
echo '使用随机文本，关闭思考，ignore_eos=true；不是模型质量评测。'
printf 'cache_salt=%s（每轮不同，用于绕开 prefix cache；置 BENCH_CACHE_SALT=fixed 可复现命中）\n' "$CACHE_SALT"
echo "结果：$LOG_DIR/bench/$RUN_ID.json"
echo "日志：$LOG_DIR/bench/$RUN_ID.log"

# 密钥在容器内从配置读取，通过 OPENAI_API_KEY 给 bench，不拼进命令行。
# 仅运行客户端压测，不重启或修改推理服务。容器内 /root/logs 对应宿主 LOG_DIR。
docker exec -i "$CONTAINER_NAME" bash -c '
  set -euo pipefail
  source /deploy/cluster.env
  : "${VLLM_API_KEY:?请先配置 API 密钥}"
  export OPENAI_API_KEY="$VLLM_API_KEY"
  export PYTHONUNBUFFERED=1
  unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
  exec vllm bench serve \
    --backend openai-chat \
    --host "$NODE0_IP" \
    --port "$4" \
    --endpoint /v1/chat/completions \
    --model deepseek-v4.1-flash-1017 \
    --tokenizer "$MODEL_PATH" \
    --tokenizer-mode deepseek_v41 \
    --dataset-name random \
    --num-prompts "$1" \
    --max-concurrency "$2" \
    --seed "$3" \
    --random-input-len "$5" \
    --random-output-len "$6" \
    --random-range-ratio 0 \
    --random-prefix-len 0 \
    --request-rate inf \
    --ignore-eos \
    --extra-body "{\"temperature\":0,\"chat_template_kwargs\":{\"enable_thinking\":false},\"cache_salt\":\"$8\"}" \
    --save-result \
    --result-dir /root/logs/bench \
    --result-filename "$7.json"
' bench "$NUM_PROMPTS" "$CONCURRENCY" "$SEED" "$PORT" \
  "$INPUT_LEN" "$OUTPUT_LEN" "$RUN_ID" "$CACHE_SALT" 2>&1 | tee "$LOG_DIR/bench/$RUN_ID.log"
