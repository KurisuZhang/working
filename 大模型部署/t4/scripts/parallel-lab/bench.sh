#!/usr/bin/env bash
set -euo pipefail
IMAGE='m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34'
PORT=${PORT:-18000}; SERVICE=${SERVICE:-qwenlab-base}
INPUT_LEN=${INPUT_LEN:-128}; OUTPUT_LEN=${OUTPUT_LEN:-512}
PROMPTS=${PROMPTS:-10}; CONCURRENCY=${CONCURRENCY:-1}; SEED=${SEED:-12345}
for value in "$PORT" "$INPUT_LEN" "$OUTPUT_LEN" "$PROMPTS" "$CONCURRENCY" "$SEED"; do
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || { echo '参数必须是正整数'; exit 1; }
done
mountpoint -q /data
curl --noproxy '*' -fsS --max-time 10 "http://127.0.0.1:$PORT/health" >/dev/null
OUT=${BENCH_DIR:-/data/logs/vllm/parallel-lab/bench-${SERVICE}-$(date +%Y%m%d-%H%M%S)-$$}
[[ "$OUT" == /data/logs/vllm/parallel-lab/* ]] || { echo '结果目录须位于实验日志根目录'; exit 1; }
mkdir -p "$OUT"
printf 'port=%s service=%s input=%s output=%s prompts=%s concurrency=%s seed=%s\n' \
  "$PORT" "$SERVICE" "$INPUT_LEN" "$OUTPUT_LEN" "$PROMPTS" "$CONCURRENCY" "$SEED" > "$OUT/workload.txt"
sudo docker inspect "$SERVICE" > "$OUT/service-inspect.json"
curl --noproxy '*' -fsS --max-time 10 "http://127.0.0.1:$PORT/metrics" > "$OUT/metrics-before.txt"
nvidia-smi > "$OUT/gpu-before.txt"
set +e
sudo docker run --rm --pull=never --network host \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e NO_PROXY=127.0.0.1,localhost \
  --mount type=bind,src=/data/models/Qwen3.8-27B,dst=/tokenizer,readonly \
  --mount "type=bind,src=$OUT,dst=/results" \
  --entrypoint python3 "$IMAGE" -m vllm.entrypoints.cli.main bench serve \
  --backend vllm --base-url "http://127.0.0.1:$PORT" --endpoint /v1/completions \
  --model qwen3.8-27b --tokenizer /tokenizer \
  --dataset-name random --random-input-len "$INPUT_LEN" --random-output-len "$OUTPUT_LEN" \
  --random-range-ratio 0 --random-prefix-len 0 \
  --num-prompts "$PROMPTS" --max-concurrency "$CONCURRENCY" --request-rate inf \
  --seed "$SEED" --temperature 0 --ignore-eos \
  --percentile-metrics ttft,tpot,itl,e2el --metric-percentiles 50,90,99 \
  --save-result --result-dir /results --result-filename result.json \
  2>&1 | tee "$OUT/console.log"
rc=${PIPESTATUS[0]}
set -e
printf '%s\n' "$rc" > "$OUT/client-exit-code.txt"
sudo docker logs --tail 150 --timestamps "$SERVICE" > "$OUT/service-after.log" 2>&1
nvidia-smi > "$OUT/gpu-after.txt"
curl --noproxy '*' -fsS --max-time 10 "http://127.0.0.1:$PORT/metrics" > "$OUT/metrics-after.txt"
echo "结果目录：$OUT；客户端退出码：$rc；还须检查result.json成功请求数。"
exit "$rc"
