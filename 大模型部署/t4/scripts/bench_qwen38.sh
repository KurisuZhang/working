#!/usr/bin/env bash
set -euo pipefail
trap 'rc=$?; printf "性能测试失败：第%s行，退出码%s\n" "$LINENO" "$rc" >&2' ERR
IMAGE='m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34'
INPUT_LEN=${INPUT_LEN:-128}
OUTPUT_LEN=${OUTPUT_LEN:-128}
PROMPTS=${PROMPTS:-10}
CONCURRENCY=${CONCURRENCY:-1}
SEED=${SEED:-12345}
for value in "$INPUT_LEN" "$OUTPUT_LEN" "$PROMPTS" "$CONCURRENCY" "$SEED"; do
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || { echo '测试参数必须为正整数'; exit 1; }
done
mountpoint -q /data || { echo '/data未挂载，停止'; exit 1; }
test -s /data/models/Qwen3.8-27B/tokenizer.json
curl --noproxy '*' -fsS --max-time 10 http://127.0.0.1:8000/health >/dev/null
OUT="/data/logs/vllm/bench/$(date +%Y%m%d-%H%M%S)-$$"
mkdir -p "$OUT"
printf 'input=%s output=%s prompts=%s client_concurrency=%s seed=%s\n' \
  "$INPUT_LEN" "$OUTPUT_LEN" "$PROMPTS" "$CONCURRENCY" "$SEED" | tee "$OUT/workload.txt"
sudo docker inspect qwen38-tp8 > "$OUT/service-inspect.json"
sudo docker logs --tail 200 --timestamps qwen38-tp8 > "$OUT/service-before.log" 2>&1
nvidia-smi > "$OUT/gpu-before.txt"
curl --noproxy '*' -fsS --max-time 10 http://127.0.0.1:8000/metrics > "$OUT/metrics-before.txt"
echo "结果目录：$OUT"
# Client only: no GPUs, no second model engine, local tokenizer and synthetic data.
sudo docker run --rm --pull=never --network host \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e NO_PROXY=127.0.0.1,localhost \
  --mount type=bind,src=/data/models/Qwen3.8-27B,dst=/model,readonly \
  --mount "type=bind,src=$OUT,dst=/results" \
  --entrypoint python3 "$IMAGE" \
  -m vllm.entrypoints.cli.main bench serve \
  --backend vllm --base-url http://127.0.0.1:8000 --endpoint /v1/completions \
  --model qwen3.8-27b --tokenizer /model \
  --dataset-name random --random-input-len "$INPUT_LEN" \
  --random-output-len "$OUTPUT_LEN" --random-range-ratio 0 --random-prefix-len 0 \
  --num-prompts "$PROMPTS" --max-concurrency "$CONCURRENCY" --request-rate inf \
  --seed "$SEED" --temperature 0 --ignore-eos \
  --percentile-metrics ttft,tpot,itl,e2el --metric-percentiles 50,90,99 \
  --save-result --result-dir /results --result-filename result.json \
  2>&1 | tee "$OUT/console.log"
nvidia-smi > "$OUT/gpu-after.txt"
curl --noproxy '*' -fsS --max-time 10 http://127.0.0.1:8000/metrics > "$OUT/metrics-after.txt"
sudo docker logs --tail 200 --timestamps qwen38-tp8 > "$OUT/service-after.log" 2>&1
curl --noproxy '*' -fsS --max-time 10 http://127.0.0.1:8000/health >/dev/null
echo "测试命令已结束，请核对成功请求数、失败数及输出token数：$OUT/result.json"
