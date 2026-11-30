#!/usr/bin/env bash
# 固定输入 8K、输出 1K；仅在 node0 运行。保持服务器配置不变。
set -euo pipefail
: "${OPENAI_API_KEY:?请先设置OPENAI_API_KEY}"
CONCURRENCY=${1:?用法：bench-throughput.sh 并发 [总请求数] [seed] [标签]}
[[ "$CONCURRENCY" =~ ^[1-9][0-9]*$ ]] || exit 2
(( CONCURRENCY <= 4096 )) || exit 2
NUM_PROMPTS=${2:-$((CONCURRENCY*8))}
BENCH_SEED=${3:-101}
TAG=${4:-measure}
SERIES=${THROUGHPUT_SERIES:-fixed8k1k-v1}
[[ "$NUM_PROMPTS" =~ ^[1-9][0-9]*$ ]] || exit 2
[[ "$BENCH_SEED" =~ ^(0|[1-9][0-9]*)$ ]] || exit 2
[[ "$TAG" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
[[ "$SERIES" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
if [[ $# -lt 2 ]] && (( NUM_PROMPTS < 64 )); then NUM_PROMPTS=64; fi
if (( NUM_PROMPTS < CONCURRENCY )); then
  echo '总请求数不能小于并发数。' >&2
  exit 2
fi
command -v python3 >/dev/null
IN_LEN=8192
OUT_LEN=1024
CACHE_SALT=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
RUN_ID=${TAG}-c${CONCURRENCY}-n${NUM_PROMPTS}-seed${BENCH_SEED}-$(date +%Y%m%d-%H%M%S)-${CACHE_SALT:0:12}
SERIES_DIR=/data/glm52-deploy/ctx-bench/throughput/$SERIES
HOST_RESULT=$SERIES_DIR/$RUN_ID
RESULT_DIR=/deploy/ctx-bench/throughput/$SERIES/$RUN_ID
mkdir -p "$SERIES_DIR"
mkdir "$HOST_RESULT"
printf 'P=%s O=%s C=%s N=%s seed=%s series=%s\n' \
  "$IN_LEN" "$OUT_LEN" "$CONCURRENCY" "$NUM_PROMPTS" "$BENCH_SEED" "$SERIES" | tee "$HOST_RESULT/case.txt"
# case.env 仅留档，不 source：该文件不会改变本脚本的输入、输出和并发。
if [[ -f /data/glm52-deploy/ctx-bench/case.env ]]; then
  cp /data/glm52-deploy/ctx-bench/case.env "$HOST_RESULT/case.env"
fi
cp "$0" "$HOST_RESULT/script.sh"
export CONCURRENCY NUM_PROMPTS BENCH_SEED IN_LEN OUT_LEN RESULT_DIR CACHE_SALT
set +e
docker exec -e OPENAI_API_KEY -e CONCURRENCY -e NUM_PROMPTS -e BENCH_SEED \
  -e IN_LEN -e OUT_LEN -e RESULT_DIR -e CACHE_SALT glm52 bash -c '
exec vllm bench serve \
  --backend openai \
  --host 127.0.0.1 --port 8000 \
  --endpoint /v1/completions \
  --model /models/glm52 \
  --tokenizer /models/glm52 \
  --served-model-name glm-52 \
  --dataset-name random \
  --random-input-len "$IN_LEN" \
  --random-output-len "$OUT_LEN" \
  --random-range-ratio 0 \
  --random-prefix-len 0 \
  --num-prompts "$NUM_PROMPTS" \
  --max-concurrency "$CONCURRENCY" \
  --request-rate inf \
  --ignore-eos --temperature 0 \
  --extra-body "{\"cache_salt\":\"$CACHE_SALT\"}" \
  --seed "$BENCH_SEED" \
  --percentile-metrics ttft,tpot,itl,e2el \
  --metric-percentiles 50,95,99 \
  --save-result --save-detailed \
  --result-dir "$RESULT_DIR" \
  --result-filename result.json
' 2>&1 | tee "$HOST_RESULT/benchmark.log"
PIPE_RC=("${PIPESTATUS[@]}")
BENCH_RC=${PIPE_RC[0]}
LOG_RC=${PIPE_RC[1]}
printf '%s\n' "$BENCH_RC" > "$HOST_RESULT/exit-code.txt"
python3 - "$HOST_RESULT" "$SERIES_DIR/summary.csv" "$CONCURRENCY" "$NUM_PROMPTS" "$BENCH_SEED" "$TAG" "$BENCH_RC" "$LOG_RC" <<'PY'
import csv
import json
import math
import sys
from pathlib import Path

folder, summary, concurrency, count, seed, tag, bench_rc, log_rc = sys.argv[1:]
p = Path(folder)
n = int(count)
problems = []
data = {}
if int(bench_rc): problems.append('benchmark exit=' + bench_rc)
if int(log_rc): problems.append('tee exit=' + log_rc)
try:
    data = json.loads((p / 'result.json').read_text())
except (OSError, ValueError) as exc:
    problems.append('无法读取 result.json: ' + str(exc))
inputs = data.get('input_lens', [])
outputs = data.get('output_lens', [])
errors = data.get('errors', [])
duration = data.get('duration', 0)
if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
    problems.append('duration 无效')
    duration = 0
if data.get('completed') != n or data.get('failed', 0) != 0:
    problems.append('成功请求数不足或有失败请求')
if len(errors) != n or any(errors): problems.append('errors 缺失或有错误')
if len(inputs) != n or any(not isinstance(x, (int, float)) or not 8176 <= x <= 8208 for x in inputs):
    problems.append('实际输入偏离 8192（允许 tokenizer 往返误差 ±16）')
if len(outputs) != n or any(x != 1024 for x in outputs):
    problems.append('并非每条输出都为 1024')
valid = not problems
# 从实际详细 token 数及整轮耗时计算吞吐，避免取瞬时 Peak 指标。
output_total = sum(x for x in outputs if isinstance(x, (int, float)))
input_total = sum(x for x in inputs if isinstance(x, (int, float)))
row = dict(run_id=p.name, tag=tag, valid=valid, concurrency=concurrency,
           num_prompts=n, seed=seed, completed=data.get('completed', ''),
           duration_s=duration, output_tok_s=output_total/duration if duration else '',
           total_tok_s=(input_total+output_total)/duration if duration else '',
           request_rps=data.get('completed', 0)/duration if duration else '',
           p95_ttft_ms=data.get('p95_ttft_ms', ''),
           p95_tpot_ms=data.get('p95_tpot_ms', ''),
           p95_e2el_ms=data.get('p95_e2el_ms', ''),
           reason='; '.join(problems), result_dir=folder)
# 同一系列串行运行，避免多个测试相互抢占资源或同时追加 CSV。
summary = Path(summary)
header = not summary.exists() or summary.stat().st_size == 0
with summary.open('a', newline='') as f:
    writer = csv.DictWriter(f, fieldnames=list(row))
    if header: writer.writeheader()
    writer.writerow(row)
(p / 'validation.json').write_text(json.dumps(row, ensure_ascii=False, indent=2) + '\n')
print('有效测试：', valid, '；输出吞吐：', row['output_tok_s'], 'tok/s')
if problems: print('原因：' + '; '.join(problems))
print('汇总：', summary)
sys.exit(0 if valid else 3)
PY
VALIDATE_RC=$?
set -e
printf '结果目录：%s\n' "$HOST_RESULT"
(( BENCH_RC == 0 )) || exit "$BENCH_RC"
(( LOG_RC == 0 )) || exit "$LOG_RC"
exit "$VALIDATE_RC"
