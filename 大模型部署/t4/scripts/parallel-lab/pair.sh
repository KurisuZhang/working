#!/usr/bin/env bash
set -euo pipefail
MODE=${1:?用法：bash lab_pair.sh baseline|pp|fp8-one|fp8-two}
case "$MODE" in
  baseline) SERVICE1=qwenlab-base; SERVICE2=qwenlab-base; PORT2=18000 ;;
  pp) SERVICE1=qwenlab-pp; SERVICE2=qwenlab-pp; PORT2=18000 ;;
  fp8-one) SERVICE1=qwenlab-fp8a; SERVICE2=qwenlab-fp8a; PORT2=18000 ;;
  fp8-two) SERVICE1=qwenlab-fp8a; SERVICE2=qwenlab-fp8b; PORT2=18001 ;;
  *) echo '未知实验名'; exit 1 ;;
esac
mountpoint -q /data
OUT=/data/logs/vllm/parallel-lab/pair-${MODE}-$(date +%Y%m%d-%H%M%S)-$$
mkdir -p "$OUT"
# These times include both client containers' startup/cleanup: conservative harness throughput.
python3 -c 'import time; print(time.monotonic())' > "$OUT/start.txt"
PORT=18000 SERVICE="$SERVICE1" SEED=12345 PROMPTS=10 CONCURRENCY=1 \
  BENCH_DIR="$OUT/client1" bash /home/nd/lab_bench.sh > "$OUT/client1-console.log" 2>&1 &
pid1=$!
PORT="$PORT2" SERVICE="$SERVICE2" SEED=12346 PROMPTS=10 CONCURRENCY=1 \
  BENCH_DIR="$OUT/client2" bash /home/nd/lab_bench.sh > "$OUT/client2-console.log" 2>&1 &
pid2=$!
rc1=0; rc2=0
wait "$pid1" || rc1=$?
wait "$pid2" || rc2=$?
python3 -c 'import time; print(time.monotonic())' > "$OUT/end.txt"
printf 'client1=%s client2=%s\n' "$rc1" "$rc2" | tee "$OUT/exit-codes.txt"
python3 - "$OUT" <<'PY'
import json,sys
from pathlib import Path
p=Path(sys.argv[1]); elapsed=float((p/'end.txt').read_text())-float((p/'start.txt').read_text())
r=[json.loads((p/f'client{i}'/'result.json').read_text()) for i in (1,2)]
for i,x in enumerate(r,1):
    assert x['completed']==10, f'client{i}成功数不是10：{x.get("completed")}'
tokens=sum(x['total_output_tokens'] for x in r)
result={'completed':20,'output_tokens':tokens,'harness_wall_seconds':elapsed,
        'harness_output_tokens_per_second':tokens/elapsed,
        'note':'包含两个客户端启动、探测和收尾；不与官方服务窗口吞吐混用，不含独立质量结论'}
(p/'aggregate.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
print(json.dumps(result,ensure_ascii=False,indent=2))
PY
echo "并行负载结果：$OUT"
[ "$rc1" -eq 0 ] && [ "$rc2" -eq 0 ]
