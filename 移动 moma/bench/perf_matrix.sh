#!/usr/bin/env bash
# 对外部 MaaS 服务跑《模型准出标准 V6.0》§2 性能测试，只采集原始数据
#   P-001~P-007 场景 × 并发阶梯，每档落一个 vllm 原生结果 JSON + 完整日志
# 用法：
#   export OPENAI_API_KEY=xxx
#   export SERVICE_URL=http://10.157.127.7:7000   # 不含 /v1
#   export MODEL=deepseek-v4.1-flash-1017
#   export TOKENIZER_DIR=/data/bench-tokenizer
#
#   SCALE=smoke    ./perf_matrix.sh          # 2 档 × 1 请求，只跑短的，几分钟
#   SCALE=quick    ./perf_matrix.sh          # 4 档到 64 并发，约 40-60 分钟
#   SCALE=standard ./perf_matrix.sh          # 标准要求（9 档到 256），约 3-4 小时
#   ./perf_matrix.sh P-001 P-006             # 只跑指定场景（配合任意 SCALE）
set -uo pipefail

export OPENAI_API_KEY=${OPENAI_API_KEY:-${VLLM_API_KEY:-}}
: "${OPENAI_API_KEY:?请先设置 OPENAI_API_KEY}"

SERVICE_URL=${SERVICE_URL:?请设置 SERVICE_URL}
MODEL=${MODEL:?请设置 MODEL}
TOKENIZER_DIR=${TOKENIZER_DIR:?请设置 TOKENIZER_DIR}

# ---- 端点为 chat 还是 completions：标准按 OpenAI Chat 口径，默认 chat ----
BACKEND=${BACKEND:-openai-chat}
ENDPOINT=${ENDPOINT:-/v1/chat/completions}
TOKENIZER_MODE=${TOKENIZER_MODE:-deepseek_v41}

# ---- 阶梯与覆盖：按 SCALE 选档，单个变量可覆盖 ----
#   smoke    链路验证：2 档、每档 1 个请求、只跑最短的两条场景（几分钟）
#   quick    缩水版：4 档到 64 并发、每档 2 个请求（约 40-60 分钟）
#   standard 标准要求：9 档到 256 并发、每档 并发×4（约 3-4 小时）
SCALE=${SCALE:-standard}
case "$SCALE" in
  smoke)    DEF_CONCS="1 8";                       DEF_REQ=1; DEF_COOL=5  ;;
  quick)    DEF_CONCS="1 4 8 16 32 64";                 DEF_REQ=2; DEF_COOL=15 ;;
  standard) DEF_CONCS="1 2 4 8 16 32 64 128 256";  DEF_REQ=4; DEF_COOL=45 ;;
  *) echo "SCALE 只能是 smoke | quick | standard" >&2; exit 2 ;;
esac
CONCS=${CONCS:-$DEF_CONCS}
REQ_PER_CONC=${REQ_PER_CONC:-$DEF_REQ}
COOLDOWN=${COOLDOWN:-$DEF_COOL}
SUCCESS_FLOOR=${SUCCESS_FLOOR:-90} # 跌破即停并记拐点；设 0 则不判、跑满全部档位
MIN_PROMPTS=${MIN_PROMPTS:-8}       # 单档最少请求数：低档位样本太少时 1 个失败就会跌破 90%
HEALTH_PROBE=${HEALTH_PROBE:-1}     # 每个场景开始前先探活，服务挂了直接跳过而不是记成"拐点=1"
HEALTH_RETRY=${HEALTH_RETRY:-3}     # 探活失败的重试次数（上一篇场景压饱和后常见需要等一会儿）
HEALTH_WAIT=${HEALTH_WAIT:-30}      # 每次重试前等多少秒
PCTILES=${PCTILES:-50,95,99}

for f in config.json tokenizer.json tokenizer_config.json; do
  [[ -r "$TOKENIZER_DIR/$f" ]] || { echo "缺少或无法读取：$TOKENIZER_DIR/$f" >&2; exit 2; }
done
TOKENIZER_DIR=$(cd "$TOKENIZER_DIR" && pwd)
BENCH_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

case "$(uname -m)" in
  x86_64|amd64) IMAGE=${IMAGE:-vllm/vllm-openai-cpu:v0.30.0-x86_64} ;;
  aarch64|arm64) IMAGE=${IMAGE:-vllm/vllm-openai-cpu:v0.30.0-arm64} ;;
  *) echo "仅支持 Linux x86_64 / ARM64" >&2; exit 2 ;;
esac

OUT_DIR=${OUT_DIR:-$PWD/perf-raw-$(date +%Y%m%d-%H%M%S)}
mkdir -p "$OUT_DIR"; OUT_DIR=$(cd "$OUT_DIR" && pwd)

# 场景表：编号|数据集|输入|输出|前缀|尾部   （prefix_repetition 时输入=前缀+尾部）
SCENARIOS=(
  "P-001|random|512|8192|0|0"
  "P-002|random|4096|1024|0|0"
  "P-003|random|7168|2048|0|0"
  "P-004|random|40960|200|0|0"
  "P-005|random|100000|1024|0|0"
  "P-006|prefix_repetition|40960|200|36864|4096"
  "P-007|prefix_repetition|100000|1024|90000|10000"
)

# 默认跑哪些场景：smoke 只跑最短的两条，其余跑全套；也可命令行指定
if [[ $# -gt 0 ]]; then
  WANT=("$@")
elif [[ "$SCALE" == "smoke" ]]; then
  WANT=(P-002 P-004)
else
  WANT=(${SCENARIOS[@]%%|*})
fi

NSTEP=$(echo $CONCS | wc -w | tr -d ' ')
NPER=0; for c in $CONCS; do NPER=$(( NPER + REQ_PER_CONC * c )); done
echo "服务=$SERVICE_URL  模型=$MODEL"
echo "镜像=$IMAGE  端点=$ENDPOINT"
echo "场景=${WANT[*]}  档位=${NSTEP}（${CONCS}）  每档请求=并发×$REQ_PER_CONC"
echo "每场景请求合计≈${NPER}（单档最少 ${MIN_PROMPTS}）  成功率下限=${SUCCESS_FLOOR}%（0=不判）  档间冷却=${COOLDOWN}s  探活=${HEALTH_PROBE}"
echo "输出目录=$OUT_DIR"
echo

# 跑完一档后算成功率，用于决定是否停爬；stdout 只输出一个数字：0=达标 1=跌破 2=无结果
rate_probe() { # $1=json $2=期望请求数
  python3 - "$1" "$2" "$SUCCESS_FLOOR" <<'PYEOF'
import json, sys
path, want, floor = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
try:
    d = json.load(open(path, encoding="utf-8"))
except Exception:
    print(2); raise SystemExit
done = int(d.get("completed") or 0)
rate = done / want * 100 if want else 0.0
print((1 if (floor > 0 and rate < floor) else 0), done)
PYEOF
}

run_one() { # $1=场景号 $2=数据集 $3=输入 $4=输出 $5=前缀 $6=尾部 $7=并发
  local sid=$1 ds=$2 inlen=$3 outlen=$4 plen=$5 slen=$6 conc=$7
  local n=$(( conc * REQ_PER_CONC ))
  (( n < MIN_PROMPTS )) && n=$MIN_PROMPTS      # 低并发档补足样本，避免 2 个请求里挂 1 个就判死
  local run="${sid}_c${conc}"
  mkdir -p "$OUT_DIR/$sid"

  printf '[%s] %s conc=%-4s prompts=%-5s in=%-6s out=%-5s ds=%s\n' \
         "$(date +%H:%M:%S)" "$sid" "$conc" "$n" "$inlen" "$outlen" "$ds"

  docker run --rm -i --network host \
    -e VLLM_PLUGINS= -e OPENAI_API_KEY -e SERVICE_URL -e MODEL \
    -e BACKEND -e ENDPOINT -e TOKENIZER_MODE \
    -e DATASET="$ds" -e INPUT_LEN="$inlen" -e OUTPUT_LEN="$outlen" \
    -e PREFIX_LEN="$plen" -e SUFFIX_LEN="$slen" -e NUM_PREFIXES=1 \
    -e CONCURRENCY="$conc" -e NUM_PROMPTS="$n" -e RUN_NAME="$run" \
    -e SEED="$conc" \
    -e CACHE_SALT="${sid}-${conc}-$(date +%s)-${RANDOM}" \
    -e PCTILES="$PCTILES" \
    -v "$TOKENIZER_DIR:/tokenizer:ro" \
    -v "$BENCH_DIR:/bench:ro" \
    -v "$OUT_DIR/$sid:/results" \
    --entrypoint bash \
    "$IMAGE" /bench/run_one.sh > "$OUT_DIR/$sid/$run.console" 2>&1
  local rc=$?
  echo "$sid conc=$conc prompts=$n rc=$rc" >> "$OUT_DIR/_ladder.log"
  return 0
}

probe_health() {  # 输出三位 HTTP 状态码；没 curl 就返回 200 视为跳过检查
  command -v curl >/dev/null 2>&1 || { echo 200; return; }
  local code
  code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' \
         -H "Authorization: Bearer ${OPENAI_API_KEY}" \
         "${SERVICE_URL%/}/v1/models" 2>/dev/null)
  echo "${code:-000}"
}

for row in "${SCENARIOS[@]}"; do
  IFS='|' read -r sid ds inlen outlen plen slen <<< "$row"
  keep=1; for w in "${WANT[@]}"; do [[ "$w" == "$sid" ]] && keep=0; done
  [[ $keep -eq 1 ]] && continue

  if [[ "$HEALTH_PROBE" == "1" ]]; then
    hp=$(probe_health); tries=0
    while [[ "$hp" != "200" && $tries -lt $HEALTH_RETRY ]]; do
      tries=$(( tries + 1 ))
      echo "   !! 服务探测 HTTP=${hp}，等 ${HEALTH_WAIT}s 重试（${tries}/${HEALTH_RETRY}）"
      sleep "$HEALTH_WAIT"
      hp=$(probe_health)
    done
    if [[ "$hp" != "200" ]]; then
      case "$hp" in
        404|405)
          echo "   ?? ${SERVICE_URL%/}/v1/models 返回 ${hp}（网关未暴露该接口），跳过探活直接跑 ${sid}" ;;
        *)
          echo "   !! 服务探测失败 HTTP=${hp}，跳过 ${sid}（服务当前不可用，这不是性能结论）"
          echo "${sid} SKIPPED health=${hp}" >> "$OUT_DIR/_ladder.log"
          continue ;;
      esac
    fi
  fi

  for c in $CONCS; do
    run_one "$sid" "$ds" "$inlen" "$outlen" "$plen" "$slen" "$c"
    nreq=$(( c * REQ_PER_CONC )); (( nreq < MIN_PROMPTS )) && nreq=$MIN_PROMPTS
    read -r st dn <<< "$(rate_probe "$OUT_DIR/$sid/${sid}_c${c}.json" "$nreq")"
    if [[ "$st" == "2" ]]; then
      echo "   -> 无结果 JSON，整档疑似崩溃，拐点=${c}，停止上爬"; break
    fi
    if [[ "${dn:-0}" -eq 0 ]]; then
      echo "   -> 整档 0 请求成功（服务侧拒绝/超时），不是性能结论；记录 ${sid} conc=${c} 停止"
      echo "${sid} conc=${c} ZERO_SUCCESS" >> "$OUT_DIR/_ladder.log"
      break
    fi
    [[ "$st" == "1" ]] && { echo "   -> 成功率跌破 ${SUCCESS_FLOOR}%（成功 ${dn} / ${nreq}），拐点=${c}，停止上爬"; break; }
    sleep "$COOLDOWN"
  done
done

echo
echo "采集完成：$OUT_DIR"
echo "原始数据 = $OUT_DIR/P-00x/*.json（vllm 原生指标）+ *.log / *.console（命令行与日志）"
