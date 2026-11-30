#!/usr/bin/env bash
# FILE: bench-decode.sh —— 四机 DP4 decode 多并发热态 A/B 压测（自动先预热 4 个 DP rank，避免冷 JIT 污染）
#
# 用法（在 910b-1 /data/dp-v41-flash 执行）：
#   LABEL=w4a8-opt bash bench-decode.sh
#   LABEL=w4a8-roce0 CONCURRENCY=1,4,8 REQUESTS=4,16,32 INPUT_LEN=1024 OUTPUT_LEN=512 bash bench-decode.sh
# 结果：$LOG_DIR/bench/decode/summary.csv（追加写入）
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: 未找到配置文件 ${ENV_FILE}" >&2
  exit 1
fi
source "$ENV_FILE"

if [[ -z "${VLLM_API_KEY:-}" || -z "${NODE0_IP:-}" || -z "${LOG_DIR:-}" ]]; then
  echo "ERROR: 请先在 cluster.env 中配置 VLLM_API_KEY、NODE0_IP 与 LOG_DIR" >&2
  exit 1
fi

BENCH_INTERACTIVE="${BENCH_INTERACTIVE:-$SCRIPT_DIR/bench-interactive.sh}"
LABEL="${LABEL:-${MODEL_VARIANT:-run}}"
CONCURRENCY="${CONCURRENCY:-1,4,8}"
REQUESTS="${REQUESTS:-4,16,32}"
INPUT_LEN="${INPUT_LEN:-1}"
OUTPUT_LEN="${OUTPUT_LEN:-1024}"
SEED="${SEED:-42}"
PORT="${PORT:-${API_PORT:-7000}}"
WARMUP="${WARMUP:-4}"
READY_CHECK="${READY_CHECK:-1}"
MODEL_NAME="${SERVED_MODEL_NAME:-deepseek-v4.1-flash-1017}"
SERVICE="http://${NODE0_IP}:${PORT}"

OUTDIR="${LOG_DIR}/bench/decode"
mkdir -p "$OUTDIR"
SUMMARY="${OUTDIR}/summary.csv"
[[ -f "$SUMMARY" ]] || echo 'label,variant,concurrency,requests,input_len,output_len,ttft_ms,tpot_ms,out_tok_s,accept_len,accept_rate,log' > "$SUMMARY"

if [[ "$READY_CHECK" == "1" ]]; then
  printf '就绪检查: %s/health ... ' "$SERVICE"
  health="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "${SERVICE}/health" 2>/dev/null || true)"
  printf '%s\n' "${health:-000}"
  if [[ "$health" != "200" ]]; then
    echo "服务未就绪（/health=${health:-无响应}），请确认 4 台引擎均已启动完成。" >&2
    exit 3
  fi

  if (( WARMUP > 0 )); then
    printf '预热 4 个 DP rank（并行发送 %s 条短请求以消除首次 JIT 编译尖峰）... ' "$WARMUP"
    pids=()
    for _ in $(seq 1 "$WARMUP"); do
      curl -fsS -m 180 -o /dev/null \
        -H "Authorization: Bearer ${VLLM_API_KEY}" -H 'Content-Type: application/json' \
        -d "{\"model\":\"${MODEL_NAME}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":8,\"temperature\":0,\"chat_template_kwargs\":{\"enable_thinking\":false}}" \
        "${SERVICE}/v1/chat/completions" &
      pids+=("$!")
    done
    warm_fail=0
    for pid in "${pids[@]}"; do
      wait "$pid" || warm_fail=$((warm_fail + 1))
    done
    if (( warm_fail > 0 )); then
      echo "失败 (${warm_fail}/${WARMUP})" >&2
      exit 3
    fi
    echo "完成"
  fi
fi

IFS=',' read -r -a concs <<< "$CONCURRENCY"
IFS=',' read -r -a counts <<< "$REQUESTS"
(( ${#concs[@]} >= 1 )) || { echo 'CONCURRENCY 不能为空' >&2; exit 2; }

for idx in "${!concs[@]}"; do
  conc="${concs[$idx]}"
  num="${counts[$idx]:-${counts[${#counts[@]}-1]}}"
  printf '\n=== %s (%s): 并发 %s / 请求 %s / 输入 %s / 输出 %s ===\n' \
    "$LABEL" "${MODEL_VARIANT:-?}" "$conc" "$num" "$INPUT_LEN" "$OUTPUT_LEN"

  if ! printf '%s\n%s\n%s\n%s\n%s\n%s\n' "$num" "$conc" "$SEED" "$PORT" "$INPUT_LEN" "$OUTPUT_LEN" \
      | ENV_FILE="$ENV_FILE" bash "$BENCH_INTERACTIVE" >/dev/null 2>"${OUTDIR}/last-error.log"; then
    echo "压测失败，last-error.log：" >&2
    tail -n 20 "${OUTDIR}/last-error.log" >&2 || true
    exit 1
  fi

  latest="$(ls -1t "${LOG_DIR}"/bench/bench-*.log 2>/dev/null | head -n 1 || true)"
  [[ -n "$latest" ]] || { echo '找不到压测日志，请检查 LOG_DIR/bench' >&2; exit 1; }
  cp "$latest" "${OUTDIR}/decode-${LABEL}-c${conc}.log"

  ttft="$(grep -m1 'Mean TTFT (ms):' "$latest" 2>/dev/null | awk '{print $NF}' || true)"
  tpot="$(grep -m1 'Mean TPOT (ms):' "$latest" 2>/dev/null | awk '{print $NF}' || true)"
  out="$(grep -m1 'Output token throughput (tok/s):' "$latest" 2>/dev/null | awk '{print $NF}' || true)"
  alen="$(grep -m1 'Acceptance length:' "$latest" 2>/dev/null | awk '{print $NF}' || true)"
  arate="$(grep -m1 'Acceptance rate (%):' "$latest" 2>/dev/null | awk '{print $NF}' || true)"
  printf '%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s\n' \
    "$LABEL" "${MODEL_VARIANT:-?}" "$conc" "$num" "$INPUT_LEN" "$OUTPUT_LEN" \
    "${ttft:--}" "${tpot:--}" "${out:--}" "${alen:--}" "${arate:--}" \
    "${OUTDIR}/decode-${LABEL}-c${conc}.log" >> "$SUMMARY"
done

echo
echo "===== 汇总：${SUMMARY} ====="
if command -v column >/dev/null 2>&1; then
  column -s, -t < "$SUMMARY"
else
  cat "$SUMMARY"
fi
