#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${IMAGE:-m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34}"
SERVED_MODEL="${SERVED_MODEL:-qwen3.8-27b}"
API_KEY_FILE="${API_KEY_FILE:-$SCRIPT_DIR/qwen_api.env}"
TOKENIZER_DIR="${TOKENIZER_DIR:-/data/models/Qwen3.8-27B-FP8}"
BENCH_LOG_ROOT="${BENCH_LOG_ROOT:-/data/logs/vllm/interactive-bench}"

ask_number() {
  local label=$1 default=$2 answer
  while true; do
    read -r -p "$label [$default]：" answer
    answer=${answer:-$default}
    if [[ "$answer" =~ ^[1-9][0-9]*$ ]]; then
      REPLY=$answer
      return
    fi
    echo "请输入正整数。"
  done
}

ask_seed() {
  local answer default=${BENCH_SEED:-random}
  while true; do
    read -r -p "随机种子 seed [$default]（random=随机生成）：" answer
    answer=${answer:-$default}
    case "$answer" in
      random|Random|RANDOM)
        REPLY=$(python3 -c 'import secrets; print(secrets.randbits(32))')
        return
        ;;
    esac
    if [[ "$answer" =~ ^(0|[1-9][0-9]{0,9})$ ]] && (( 10#$answer <= 4294967295 )); then
      REPLY=$answer
      return
    fi
    echo "请输入 random 或 0～4294967295 的整数（除 0 外不要加前导零）。"
  done
}

ask_number "请求总数" 12; TOTAL=$REPLY
ask_number "客户端并发数" 4; CONCURRENCY=$REPLY
ask_number "每请求输入 token 数" 1024; INPUT_LEN=$REPLY
ask_number "每请求输出 token 数" 512; OUTPUT_LEN=$REPLY
ask_seed; BENCH_SEED=$REPLY
ask_number "服务端口" 8000; PORT=$REPLY
if (( ${#PORT} > 5 )) || (( 10#$PORT > 65535 )); then
  echo "端口必须在 1 到 65535 之间。" >&2
  exit 1
fi

BASE_URL="http://127.0.0.1:$PORT"
mountpoint -q /data || { echo "错误：/data 未挂载，停止" >&2; exit 1; }
test -s "$TOKENIZER_DIR/tokenizer.json" || { echo "错误：缺少本地 tokenizer：$TOKENIZER_DIR/tokenizer.json" >&2; exit 1; }

AUTH_DOCKER=()
AUTH_CONFIG=()
if [[ -f "$API_KEY_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$API_KEY_FILE"
  KEY="${VLLM_API_KEY:-${OPENAI_API_KEY:-}}"
  test -n "$KEY" || { echo "错误：$API_KEY_FILE 中未找到有效 VLLM_API_KEY" >&2; exit 1; }
  AUTH_DOCKER+=(--env-file "$API_KEY_FILE")
  AUTH_CONFIG+=("header = \"Authorization: Bearer $KEY\"")
  echo "已加载 API Key（来自 ${API_KEY_FILE}）。"
fi

if ! printf '%s\n' ${AUTH_CONFIG[@]+"${AUTH_CONFIG[@]}"} | curl --noproxy '*' --config - -fsS --max-time 10 "$BASE_URL/v1/models" >/dev/null; then
  echo "错误：服务预检失败；若返回 401，请核对 $API_KEY_FILE 与容器内密钥一致。" >&2
  exit 1
fi

OUT="$BENCH_LOG_ROOT/$(date +%Y%m%d-%H%M%S)-$$"
mkdir -p "$OUT"
{
  printf '服务=%s\n模型=%s\n总数=%s\n并发=%s\n输入token=%s\n输出token=%s\n随机种子=%s\n' \
    "$BASE_URL" "$SERVED_MODEL" "$TOTAL" "$CONCURRENCY" "$INPUT_LEN" "$OUTPUT_LEN" "$BENCH_SEED"
} | tee "$OUT/settings.txt"
echo "结果目录：$OUT"
echo "开始压测（纯客户端无 GPU 透传，使用合成随机输入 + ignore_eos，仅用于性能评估）..."

set +e
sudo docker run --rm --pull=never --network host \
  ${AUTH_DOCKER[@]+"${AUTH_DOCKER[@]}"} \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e NO_PROXY=127.0.0.1,localhost \
  --mount "type=bind,src=$TOKENIZER_DIR,dst=/tokenizer,readonly" \
  --mount "type=bind,src=$OUT,dst=/results" \
  --entrypoint bash "$IMAGE" -c \
  'export OPENAI_API_KEY="${VLLM_API_KEY:-${OPENAI_API_KEY:-}}"; exec python3 "$@"' bench \
  -m vllm.entrypoints.cli.main bench serve \
  --backend vllm --base-url "$BASE_URL" --endpoint /v1/completions \
  --model "$SERVED_MODEL" --tokenizer /tokenizer \
  --dataset-name random --random-input-len "$INPUT_LEN" \
  --random-output-len "$OUTPUT_LEN" --random-range-ratio 0 --random-prefix-len 0 \
  --num-prompts "$TOTAL" --max-concurrency "$CONCURRENCY" --request-rate inf \
  --seed "$BENCH_SEED" --temperature 0 --ignore-eos \
  --percentile-metrics ttft,tpot,itl,e2el --metric-percentiles 50,90,99 \
  --save-result --save-detailed --result-dir /results --result-filename result.json \
  2>&1 | tee "$OUT/console.log"
pipeline_status=("${PIPESTATUS[@]}")
rc=${pipeline_status[0]}
if (( rc == 0 && pipeline_status[1] != 0 )); then rc=${pipeline_status[1]}; fi
set -e

printf '%s\n' "$rc" > "$OUT/exit-code.txt"
printf '\n客户端退出码：%s\n结果文件：%s/result.json\n终端日志：%s/console.log\n' "$rc" "$OUT" "$OUT"

if (( rc == 0 )); then
  set +e
  python3 - "$OUT/result.json" "$TOTAL" <<'PYRESULT'
import json
from pathlib import Path
import sys

try:
    result = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    completed = result["completed"]
    failed = result["failed"]
    expected = int(sys.argv[2])
    print(f"结果核对：成功 {completed}，失败 {failed}，计划 {expected}")
    if completed != expected or failed != 0:
        raise ValueError("请求未全部成功，本轮不能作为有效性能结论")
except (OSError, ValueError, KeyError, TypeError) as err:
    print(f"压测核对失败：{err}", file=sys.stderr)
    sys.exit(1)
PYRESULT
  rc=$?
  set -e
fi

printf '%s\n' "$rc" > "$OUT/status.txt"
printf '本轮最终退出码：%s\n' "$rc"
exit "$rc"
