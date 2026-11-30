#!/usr/bin/env bash
# FILE: bench-interactive.sh —— 在 4 台任一宿主机执行；调用本机现有容器中的 vllm bench serve。
#
# 数据集：random —— 固定长度的随机 token 文本，不是真实语料，也不评测模型质量。
# 多轮测量：默认每轮带新的 cache_salt，避免同一种子生成的相同 prompt 命中服务端
#           prefix cache（否则第二轮会明显更快，被误读成"性能更好"）。
#           想复现缓存命中：BENCH_CACHE_SALT=fixed bash bench-interactive.sh
#           想开启思考模式测速：BENCH_THINKING=1 bash bench-interactive.sh
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: 未找到配置文件 ${ENV_FILE}，请先在 /data/dp-v41-flash 中准备 cluster.env" >&2
  exit 1
fi
source "$ENV_FILE"

if [[ -z "${VLLM_API_KEY:-}" || "$VLLM_API_KEY" == *"请替换"* || "$VLLM_API_KEY" == *"<"* ]]; then
  echo "ERROR: 请先在 cluster.env 中配置有效的 VLLM_API_KEY" >&2
  exit 1
fi
if [[ -z "${NODE0_IP:-}" || -z "${LOG_DIR:-}" ]]; then
  echo "ERROR: 请先在 cluster.env 中配置 NODE0_IP 与 LOG_DIR" >&2
  exit 1
fi
if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  echo "ERROR: NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}" >&2
  exit 1
fi

case "${MODEL_VARIANT:-}" in
  w8a8) MODEL_PATH="${MODEL_PATH_W8A8:-}" ;;
  w4a8) MODEL_PATH="${MODEL_PATH_W4A8:-}" ;;
  *)
    echo "ERROR: 不支持的 MODEL_VARIANT=${MODEL_VARIANT:-<空>}（仅支持 w8a8 或 w4a8）" >&2
    exit 1
    ;;
esac
if [[ -z "$MODEL_PATH" ]]; then
  echo "ERROR: 请在 cluster.env 中为 MODEL_VARIANT=${MODEL_VARIANT} 设置对应模型路径" >&2
  exit 1
fi

CONTAINER_NAME="dsv41-node${NODE_RANK}"
DEFAULT_PORT="${API_PORT:-7000}"
DEFAULT_CONCURRENCY="${MAX_NUM_SEQS:-4}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-deepseek-v4.1-flash-1017}"

# 输入合法整数；回车使用默认值。随机种子允许 0。
read_number() {
  local target="$1" label="$2" default="$3" minimum="$4" maximum="$5" value
  read -r -p "${label} [${default}]: " value || {
    echo '输入结束，取消测试。' >&2
    exit 1
  }
  value="${value:-$default}"
  [[ "$value" =~ ^[0-9]{1,10}$ ]] || {
    echo "${label} 必须是整数。" >&2
    exit 1
  }
  value=$((10#$value))
  (( value >= minimum && value <= maximum )) || {
    echo "${label} 必须在 ${minimum}～${maximum} 之间。" >&2
    exit 1
  }
  printf -v "$target" '%s' "$value"
}

printf '当前节点：dsv41-node%s | 模型变体：%s | 服务最大长度：%s | 服务并发上限：%s\n' \
  "$NODE_RANK" "$MODEL_VARIANT" "${MAX_MODEL_LEN:-未知}" "${MAX_NUM_SEQS:-未知}"
echo '提示：摸底单路速度可设 总请求数=4、并发=1；测 4 机 DP4 满载吞吐可设 总请求数=16、并发=4。'

read_number NUM_PROMPTS '总请求数' 16 1 2147483647
read_number CONCURRENCY '最大并发数' "$DEFAULT_CONCURRENCY" 1 2147483647
read_number SEED '随机种子' 42 0 4294967295
read_number PORT '第一台 API 端口' "$DEFAULT_PORT" 1 65535
read_number INPUT_LEN '每请求输入 token 数' 1024 1 2147483647
read_number OUTPUT_LEN '每请求输出 token 数' 128 1 2147483647

if (( CONCURRENCY > NUM_PROMPTS )); then
  echo '提示：并发上限高于总请求数，实际并发不会超过总请求数。'
fi
if [[ "${MAX_MODEL_LEN:-}" =~ ^[1-9][0-9]*$ ]] && (( INPUT_LEN + OUTPUT_LEN > MAX_MODEL_LEN )); then
  echo "警告：输入(${INPUT_LEN}) + 输出(${OUTPUT_LEN}) 超过当前 MAX_MODEL_LEN(${MAX_MODEL_LEN})，请求可能返回 HTTP 400。" >&2
fi

if [[ "${BENCH_THINKING:-0}" == "1" ]]; then
  ENABLE_THINKING=true
  THINKING_DESC='开启思考（BENCH_THINKING=1）'
else
  ENABLE_THINKING=false
  THINKING_DESC='关闭思考'
fi

RUN_ID="bench-${MODEL_VARIANT}-$(date +%Y%m%d-%H%M%S)-$$"
if [[ "${BENCH_CACHE_SALT:-}" == "fixed" ]]; then
  CACHE_SALT="bench-fixed-salt"
  echo '注意：BENCH_CACHE_SALT=fixed，多轮之间会命中 prefix cache，数字偏乐观。'
else
  CACHE_SALT="${BENCH_CACHE_SALT:-$RUN_ID-$RANDOM$RANDOM}"
fi

mkdir -p "$LOG_DIR/bench"
printf '\n目标：http://%s:%s/v1/chat/completions（model=%s，variant=%s）\n' \
  "$NODE0_IP" "$PORT" "$SERVED_MODEL_NAME" "$MODEL_VARIANT"
printf '请求=%s，并发上限=%s，种子=%s，输入=%s，输出=%s tokens\n' \
  "$NUM_PROMPTS" "$CONCURRENCY" "$SEED" "$INPUT_LEN" "$OUTPUT_LEN"
printf '使用随机文本，%s，ignore_eos=true；不是模型质量评测。\n' "$THINKING_DESC"
printf 'cache_salt=%s（每轮不同，用于绕开 prefix cache；置 BENCH_CACHE_SALT=fixed 可复现命中）\n' "$CACHE_SALT"
echo "结果：${LOG_DIR}/bench/${RUN_ID}.json"
echo "日志：${LOG_DIR}/bench/${RUN_ID}.log"

# 密钥在容器内从 /deploy/cluster.env 读取，通过 OPENAI_API_KEY 传给 bench，不拼进命令行。
# 仅运行客户端压测，不重启或修改推理服务。容器内 /root/logs 对应宿主 LOG_DIR。
docker exec -i "$CONTAINER_NAME" bash -c '
  set -euo pipefail
  source /deploy/cluster.env
  if [[ -z "${VLLM_API_KEY:-}" ]]; then
    echo "ERROR: 容器内 /deploy/cluster.env 未配置 VLLM_API_KEY" >&2
    exit 1
  fi
  case "${MODEL_VARIANT:-}" in
    w8a8) MODEL_PATH="${MODEL_PATH_W8A8:-}" ;;
    w4a8) MODEL_PATH="${MODEL_PATH_W4A8:-}" ;;
    *) echo "ERROR: 不支持的 MODEL_VARIANT=${MODEL_VARIANT:-<空>}" >&2; exit 1 ;;
  esac
  SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-deepseek-v4.1-flash-1017}"
  export OPENAI_API_KEY="$VLLM_API_KEY"
  export PYTHONUNBUFFERED=1
  unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
  exec vllm bench serve \
    --backend openai-chat \
    --host "$NODE0_IP" \
    --port "$4" \
    --endpoint /v1/chat/completions \
    --model "$SERVED_MODEL_NAME" \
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
    --extra-body "{\"temperature\":0,\"chat_template_kwargs\":{\"enable_thinking\":$9},\"cache_salt\":\"$8\"}" \
    --save-result \
    --result-dir /root/logs/bench \
    --result-filename "$7.json"
' bench "$NUM_PROMPTS" "$CONCURRENCY" "$SEED" "$PORT" \
  "$INPUT_LEN" "$OUTPUT_LEN" "$RUN_ID" "$CACHE_SALT" "$ENABLE_THINKING" \
  2>&1 | tee "$LOG_DIR/bench/$RUN_ID.log"
