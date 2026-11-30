#!/usr/bin/env bash
# 在容器内执行：单场景、单并发档的一次压测
# 由 perf_matrix.sh 通过 docker run ... bash /bench/run_one.sh 调用
set -uo pipefail

unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy

ARGS=(
  --backend "${BACKEND:-openai-chat}"
  --base-url "${SERVICE_URL%/}"
  --endpoint "${ENDPOINT:-/v1/chat/completions}"
  --model "$MODEL"
  --tokenizer /tokenizer
  --tokenizer-mode "${TOKENIZER_MODE:-deepseek_v41}"
  --dataset-name "${DATASET:-random}"
  --random-output-len "$OUTPUT_LEN"
  --num-prompts "$NUM_PROMPTS"
  --max-concurrency "$CONCURRENCY"
  --request-rate inf
  --ignore-eos
  --seed "${SEED:-42}"
  --ready-check-timeout-sec 0
  # 分位数：标准未规定口径，这里同时留 mean/median/p95/p99 供评审选用
  --percentile-metrics ttft,tpot,itl
  --metric-percentiles "${PCTILES:-50,95,99}"
  --save-result
  --save-detailed
  --result-dir /results
  --result-filename "${RUN_NAME}.json"
)

if [[ "${DATASET:-random}" == "prefix_repetition" ]]; then
  ARGS+=(
    --prefix-repetition-prefix-len "${PREFIX_LEN}"
    --prefix-repetition-suffix-len "${SUFFIX_LEN}"
    --prefix-repetition-num-prefixes "${NUM_PREFIXES:-1}"
  )
  EXTRA_BODY="{\"temperature\":0}"
else
  ARGS+=(
    --random-input-len "$INPUT_LEN"
    --random-range-ratio 0
    --random-prefix-len 0
  )
  # 非缓存场景：用 cache_salt 隔离服务端前缀缓存，避免上一档的 prompt 命中缓存虚高吞吐
  EXTRA_BODY="{\"temperature\":0,\"cache_salt\":\"${CACHE_SALT}\"}"
fi
ARGS+=(--extra-body "$EXTRA_BODY")

vllm bench serve "${ARGS[@]}" 2>&1 | tee "/results/${RUN_NAME}.log"
exit "${PIPESTATUS[0]}"
