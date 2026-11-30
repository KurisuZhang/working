#!/usr/bin/env bash
# FILE: bench-decode.sh —— decode A/B 快速对比（1 token 输入 → N token 输出）
#
# 为什么不用手工跑 bench-interactive：调参要反复重启+复测，这里一次跑完多档并发，
# 自动把 TPOT / 输出吞吐 / 投机接受长度落成 CSV，方便逐行对比。
#
# 用法（在 910B-1 的部署目录）：
#   LABEL=baseline bash bench-decode.sh
#   LABEL=E1-hccl0 bash bench-decode.sh
#   LABEL=E1 CONCURRENCY=1,8,32 REQUESTS=8,24,96 bash bench-decode.sh
# 结果：$LOG_DIR/bench/decode/summary.csv（每点一行，追加）
set -euo pipefail
cd -- "$(dirname -- "$0")"
source "${ENV_FILE:-./cluster.env}"
# shellcheck disable=SC1091
source ./model-path.sh
apply_model_path || exit 2
: "${VLLM_API_KEY:?请先配置 API 密钥}"
: "${NODE0_IP:?请先配置主节点地址}"
: "${LOG_DIR:?请先配置日志目录}"

BENCH_INTERACTIVE=${BENCH_INTERACTIVE:-./bench-interactive.sh}
LABEL=${LABEL:-baseline}
CONCURRENCY=${CONCURRENCY:-1,8,32}
REQUESTS=${REQUESTS:-8,24,96}
INPUT_LEN=${INPUT_LEN:-1}
OUTPUT_LEN=${OUTPUT_LEN:-1024}
SEED=${SEED:-42}
PORT=${PORT:-7000}

OUTDIR="$LOG_DIR/bench/decode"
mkdir -p "$OUTDIR"
SUMMARY="$OUTDIR/summary.csv"
[[ -f "$SUMMARY" ]] || echo 'label,concurrency,requests,tpot_ms,out_tok_s,accept_len,accept_rate,log' > "$SUMMARY"

READY_CHECK=${READY_CHECK:-1}
MODEL_NAME=${MODEL_NAME:-deepseek-v4.1-flash-1017}
SERVICE="http://${NODE0_IP}:${PORT}"

# 就绪门禁：/health 只能证明 API server 起来了，必须发一次真实请求才能证明引擎在跑。
# DP2 场景下，只重启一端会导致 DP 组凑不齐、请求永远挂起；这道检查能让它 15 秒内失败而不是卡住。
if [[ "$READY_CHECK" == "1" ]]; then
  printf '就绪检查: %s/health ... ' "$SERVICE"
  health=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$SERVICE/health" 2>/dev/null || true)
  printf '%s\n' "${health:-000}"
  if [[ "$health" != "200" ]]; then
    echo "服务未就绪（/health=${health:-无响应}）。先确认两端引擎都在运行且日志出现 Application startup complete。" >&2
    echo "DP2 必须两台同时重启：只重启 node0 会一直等 node1 的 8 个 rank。" >&2
    exit 3
  fi
  printf '推理冒烟: model=%s ... ' "$MODEL_NAME"
  code=$(curl -s -o /dev/null -m 15 -w '%{http_code}' \
    -H "Authorization: Bearer ${VLLM_API_KEY}" -H 'Content-Type: application/json' \
    -d "{\"model\":\"${MODEL_NAME}\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":1}" \
    "$SERVICE/v1/chat/completions" 2>/dev/null || true)
  printf '%s\n' "${code:-000}"
  if [[ "$code" != "200" ]]; then
    echo "引擎在超时内没有返回（HTTP ${code:-000}）。典型原因：DP 组不完整（只重启了一端）、权重仍在加载、或引擎已卡死。" >&2
    echo "看两端日志: tail -n 50 $LOG_DIR/serve-node0/current.log 与 node1 同路径" >&2
    exit 3
  fi
fi

IFS=',' read -r -a concs <<< "$CONCURRENCY"
IFS=',' read -r -a counts <<< "$REQUESTS"
(( ${#concs[@]} >= 1 )) || { echo 'CONCURRENCY 不能为空' >&2; exit 2; }

for idx in "${!concs[@]}"; do
  conc=${concs[$idx]}
  num=${counts[$idx]:-${counts[${#counts[@]}-1]}}
  printf '\n=== %s: 并发 %s / 请求 %s / 输入 %s / 输出 %s ===\n' \
    "$LABEL" "$conc" "$num" "$INPUT_LEN" "$OUTPUT_LEN"

  # bench-interactive 的 6 个输入：请求数、并发、种子、端口、输入长度、输出长度
  if ! printf '%s\n%s\n%s\n%s\n%s\n%s\n' "$num" "$conc" "$SEED" "$PORT" "$INPUT_LEN" "$OUTPUT_LEN" \
      | bash "$BENCH_INTERACTIVE" >/dev/null 2>"$OUTDIR/last-error.log"; then
    echo "压测失败。last-error.log:" >&2
    tail -n 20 "$OUTDIR/last-error.log" >&2 || true
    exit 1
  fi

  latest=$(ls -1t "$LOG_DIR"/bench/bench-*.log 2>/dev/null | head -n 1 || true)
  [[ -n "$latest" ]] || { echo '找不到压测日志，检查 LOG_DIR/bench' >&2; exit 1; }
  cp "$latest" "$OUTDIR/decode-$LABEL-c$conc.log"

  tpot=$(grep -m1 'Mean TPOT (ms):' "$latest" 2>/dev/null | awk '{print $NF}' || true)
  out=$(grep -m1 'Output token throughput (tok/s):' "$latest" 2>/dev/null | awk '{print $NF}' || true)
  alen=$(grep -m1 'Acceptance length:' "$latest" 2>/dev/null | awk '{print $NF}' || true)
  arate=$(grep -m1 'Acceptance rate (%):' "$latest" 2>/dev/null | awk '{print $NF}' || true)
  printf '%s,%s,%s,%s,%s,%s,%s,%s\n' \
    "$LABEL" "$conc" "$num" "${tpot:--}" "${out:--}" "${alen:--}" "${arate:--}" \
    "$OUTDIR/decode-$LABEL-c$conc.log" >> "$SUMMARY"
done

echo
echo "===== 汇总：$SUMMARY ====="
if command -v column >/dev/null 2>&1; then
  column -s, -t < "$SUMMARY"
else
  cat "$SUMMARY"
fi
echo
echo "对比提示：同一 label 内每点至少跑 2 轮取第 2 轮；不同 label 只改一个参数。"
