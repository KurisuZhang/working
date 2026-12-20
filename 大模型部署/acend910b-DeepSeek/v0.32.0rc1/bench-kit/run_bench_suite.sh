#!/usr/bin/env bash
# FILE: run_bench_suite.sh —— 910B & 燧原 L600 统一双轨压测驱动脚本（两段式预热 + 正式计时 + 指标审计）
#
# 支持双压测客户端（BENCH_CLIENT）：
#   - vllm  （默认）：调用 vllm bench serve（910B 侧推荐搭配纯 CPU 镜像 vllm/vllm-openai-cpu:catl-v0.32.0-<arch>）
#   - sglang        ：调用容器内已有上游 sglang 0.5.19（sglang_client:v1，保持原镜像名不变），
#                     通过 sglang_bench_adapter.py 复用 sglang.benchmark.serving 原生发压引擎
#
# 支持三种压测客户端运行方式（EXEC_MODE）：
#   - docker-run  （默认，推荐）：用纯 CPU 官方镜像（vllm 或 sglang_client:v1）起临时无卡客户端发压
#   - docker-exec               ：复用已启动的常驻纯 CPU 压测容器（如 vllm-bench-cpu / sglang-bench-cpu），省去每轮容器启停耗时
#   - local                     ：直接使用当前 venv/宿主机里的 vllm 或 python3 (sglang) 命令
#
# 支持四条轨道（TRACK）：
#   - speed_bench             ：基于 build_dataset.py 切出的 SPEED-Bench 真实语料配对集（推荐主轨，vllm/sglang 通用）
#   - prefix_rep_paired       ：基于 build_dataset.py 切出的配对随机前缀算力基线（vllm/sglang 通用）
#   - prefix_repetition_native：vLLM 原生 --dataset-name prefix_repetition（仅 BENCH_CLIENT=vllm）
#   - gsp_native              ：SGLang 原生 --dataset-name generated-shared-prefix（仅 BENCH_CLIENT=sglang，供与厂商一键对表）
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

die()  { echo "[bench] ERROR: $*" >&2; exit 1; }
note() { echo "[bench] $*"; }

# ---------- 1. 核心环境变量（全部可通过 env 覆盖） ----------
HARDWARE_NAME=${HARDWARE_NAME:?请设置 HARDWARE_NAME，例如 Ascend-910B-2x8 或 Enflame-L600-1x8}
NUM_CARDS=${NUM_CARDS:?请设置 NUM_CARDS，例如 16 或 8}
NUM_NODES=${NUM_NODES:-1}
DP_SIZE=${DP_SIZE:-1}
PRECISION=${PRECISION:-unknown}
ENGINE=${ENGINE:-unknown}

SERVICE_URL=${SERVICE_URL:?请设置 SERVICE_URL，例如 http://10.157.64.7:7000}
MODEL=${MODEL:?请设置 MODEL（服务端 served-model-name）}
TOKENIZER_DIR=${TOKENIZER_DIR:?请设置 TOKENIZER_DIR（含 config.json/tokenizer.json/tokenizer_config.json）}
OPENAI_API_KEY=${OPENAI_API_KEY:-${VLLM_API_KEY:-EMPTY}}

TRACK=${TRACK:-speed_bench}
DATASET_DIR=${DATASET_DIR:-}
MODES=${MODES:-pure-p,pure-d,colocated}
CONCURRENCIES=${CONCURRENCIES:-1,2,4,8,16}
# 按模式拆分轮次：pure-p 耗时短，默认提高轮次保证小并发下 P95 稳定；decode/混部默认 2 轮（c<=2 自动提至 3 轮）控制总耗时
TURNS=${TURNS:-}                         # 若显式设置 TURNS，则覆盖所有模式的轮次
PURE_P_TURNS=${PURE_P_TURNS:-auto}       # auto: max(4, ceil(16 / conc)) 且不超过数据集上限
DECODE_TURNS=${DECODE_TURNS:-auto}       # auto: c<=2 时 3 轮，c>2 时 2 轮

# 接口与采样口径（910B 与 L600 必须 100% 一致）
BENCH_CLIENT=${BENCH_CLIENT:-vllm}       # vllm | sglang
case "$BENCH_CLIENT" in
  vllm|sglang) ;;
  *) die "不支持的 BENCH_CLIENT=$BENCH_CLIENT（仅支持 vllm | sglang）" ;;
esac

# 默认后端按客户端自动选择：
#   - vllm   -> openai-chat (/v1/chat/completions)
#   - sglang -> vllm-chat   (/v1/chat/completions，保留原始 SSE chunk ITL，与 910B 口径一致；对接 SGLang 服务端可改为 sglang-oai-chat)
if [[ -z "${BACKEND:-}" ]]; then
  if [[ "$BENCH_CLIENT" == "sglang" ]]; then
    BACKEND="vllm-chat"
  else
    BACKEND="openai-chat"
  fi
fi
ENDPOINT=${ENDPOINT:-}                   # 留空自动推导
if [[ -z "$ENDPOINT" ]]; then
  case "$BACKEND" in
    openai-chat|vllm-chat|sglang-oai-chat|lmdeploy-chat) ENDPOINT="/v1/chat/completions" ;;
    sglang|sglang-native) ENDPOINT="/generate" ;;
    *) ENDPOINT="/v1/completions" ;;
  esac
fi
TOKENIZER_MODE=${TOKENIZER_MODE:-auto}   # 配合 --skip-chat-template，auto 即可精确读取 tokenizer.json（不强依赖 deepseek_v41 客户端模板）
ENABLE_THINKING=${ENABLE_THINKING:-false}
USE_CACHE_SALT=${USE_CACHE_SALT:-0}      # 0=通过 prompt 头部 [R=...] 隔离（全引擎通用）；1=额外带 vLLM cache_salt
INJECT_IGNORE_EOS_EXTRA_BODY=${INJECT_IGNORE_EOS_EXTRA_BODY:-1}  # sglang 模式下在 extra_body 显式补 ignore_eos=true
INJECT_STREAM_USAGE=${INJECT_STREAM_USAGE:-1}                    # sglang 模式下在 extra_body 补 stream_options.include_usage=true 防截断虚报
SGLANG_CACHE_REPORT=${SGLANG_CACHE_REPORT:-0}                    # 1=开启 sglang --cache-report（仅 SGLang 服务端支持）
SGLANG_FLUSH_CACHE_ON_COLD=${SGLANG_FLUSH_CACHE_ON_COLD:-0}      # 1=cold-p 模式额外发 /flush_cache（正式命中模式绝不开启）
TTFT_SLA_MS=${TTFT_SLA_MS:-10000}
TPOT_SLA_MS=${TPOT_SLA_MS:-30}
EXPECTED_OUTPUT_LEN=${EXPECTED_OUTPUT_LEN:-1024}
WATCH_INTERVAL_SEC=${WATCH_INTERVAL_SEC:-2}

# 预热与安全门禁
WARMUP_COPIES=${WARMUP_COPIES:-auto}     # auto: concurrency <= DP_WARMUP_MAX_CONC 时用 DP_SIZE，否则 1
DP_WARMUP_MAX_CONC=${DP_WARMUP_MAX_CONC:-16}
ALLOW_LIVE_TRAFFIC=${ALLOW_LIVE_TRAFFIC:-0}
DRY_RUN=${DRY_RUN:-0}

# 原生共享前缀参数（TRACK=prefix_repetition_native 或 TRACK=gsp_native 生效）
NATIVE_PREFIX_LEN=${NATIVE_PREFIX_LEN:-72000}
NATIVE_SUFFIX_LEN=${NATIVE_SUFFIX_LEN:-8000}
NATIVE_OUTPUT_LEN=${NATIVE_OUTPUT_LEN:-1024}
NATIVE_PROMPTS_PER_PREFIX=${NATIVE_PROMPTS_PER_PREFIX:-6}

# 客户端执行方式与默认镜像：
#   - BENCH_CLIENT=vllm   -> 带 catl- 前缀 tag 的纯 CPU 镜像 vllm/vllm-openai-cpu:catl-v0.32.0-<arch>
#   - BENCH_CLIENT=sglang -> 直接复用 L600 已有镜像 sglang_client:v1（不修改原镜像名）
EXEC_MODE=${EXEC_MODE:-docker-run}       # docker-run | docker-exec | local
if [[ -z "${BENCH_IMAGE:-}" ]]; then
  if [[ "$BENCH_CLIENT" == "sglang" ]]; then
    BENCH_IMAGE="sglang_client:v1"
  else
    case "$(uname -m)" in
      x86_64|amd64) BENCH_IMAGE="vllm/vllm-openai-cpu:catl-v0.32.0-x86_64" ;;
      aarch64|arm64) BENCH_IMAGE="vllm/vllm-openai-cpu:catl-v0.32.0-arm64" ;;
      *) BENCH_IMAGE="vllm/vllm-openai-cpu:catl-v0.32.0-x86_64" ;;
    esac
  fi
fi
ACTIVE_SESSIONS=${ACTIVE_SESSIONS:-0}    # 0=严格 1:1 独立会话（推荐）；>0 可指定热前缀池大小（如 32 池承接 128 并发）
DOCKER_CONTAINER=${DOCKER_CONTAINER:-}
# EXEC_MODE=docker-exec 时，若宿主机路径与容器内挂载路径不同，可设 CONTAINER_TOKENIZER_DIR / CONTAINER_SCRIPT_DIR
CONTAINER_TOKENIZER_DIR=${CONTAINER_TOKENIZER_DIR:-}
CONTAINER_SCRIPT_DIR=${CONTAINER_SCRIPT_DIR:-}

OUT_ROOT=${OUT_ROOT:-$PWD/bench-results-${HARDWARE_NAME}-$(date +%Y%m%d-%H%M%S)}
mkdir -p "$OUT_ROOT"
OUT_ROOT=$(cd "$OUT_ROOT" && pwd)
TOKENIZER_DIR=$(cd "$TOKENIZER_DIR" && pwd)
if [[ -n "$DATASET_DIR" ]]; then
  DATASET_DIR=$(cd "$DATASET_DIR" && pwd)
fi

case "$TRACK" in
  speed_bench|prefix_rep_paired)
    [[ -n "$DATASET_DIR" && -f "$DATASET_DIR/manifest.json" ]] \
      || die "TRACK=$TRACK 需要提供由 build_dataset.py 生成的 DATASET_DIR（缺少 manifest.json）"
    ;;
  prefix_repetition_native)
    [[ "$BENCH_CLIENT" == "vllm" ]] \
      || die "TRACK=prefix_repetition_native 仅支持 BENCH_CLIENT=vllm；sglang 客户端请改用 TRACK=gsp_native"
    ;;
  gsp_native)
    [[ "$BENCH_CLIENT" == "sglang" ]] \
      || die "TRACK=gsp_native 仅支持 BENCH_CLIENT=sglang；vllm 客户端请改用 TRACK=prefix_repetition_native"
    ;;
  *) die "未知 TRACK=$TRACK（支持 speed_bench | prefix_rep_paired | prefix_repetition_native | gsp_native）" ;;
esac

SUMMARY_CSV="$OUT_ROOT/summary.csv"
if [[ ! -f "$SUMMARY_CSV" ]]; then
  echo "hardware,num_cards,num_nodes,precision,engine,track,mode,concurrency,turns,completed,failed,duration_s,avg_output_tokens,req_throughput,req_goodput,out_throughput,total_throughput,mean_ttft_ms,p50_ttft_ms,p95_ttft_ms,p99_ttft_ms,mean_tpot_ms,p50_tpot_ms,p95_tpot_ms,p99_tpot_ms,mean_itl_ms,p50_itl_ms,p95_itl_ms,p99_itl_ms,accept_len,accept_rate_pct,srv_cache_hit_rate,srv_kv_usage_max,peak_waiting_requests,result_json" \
    > "$SUMMARY_CSV"
fi

WATCH_PID=""
stop_metrics_watch() {
  if [[ -n "${WATCH_PID:-}" ]]; then
    kill -TERM "$WATCH_PID" 2>/dev/null || true
    wait "$WATCH_PID" 2>/dev/null || true
    WATCH_PID=""
  fi
}
trap stop_metrics_watch EXIT INT TERM

# ---------- 2. 封装 vllm bench serve 调用 ----------
run_vllm_bench() {
  local work_dir="$1"
  local log_file="$2"
  shift 2
  local args=("$@")

  if [[ "$DRY_RUN" == "1" ]]; then
    note "[DRY_RUN] vllm bench serve ${args[*]}"
    return 0
  fi

  case "$EXEC_MODE" in
    local)
      (
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
        export OPENAI_API_KEY="$OPENAI_API_KEY"
        export VLLM_PLUGINS=
        export PYTHONUNBUFFERED=1
        vllm bench serve "${args[@]}"
      ) 2>&1 | tee "$log_file"
      ;;
    docker-run)
      # 用纯变量替换映射到容器固定路径，避免 Bash 5.2+ patsub_replacement 对 \/ 转义的差异
      local mapped=()
      local dst_work="/work"
      local dst_tok="/tokenizer"
      local a
      for a in "${args[@]}"; do
        if [[ "$a" == "$work_dir"* ]]; then
          a="${dst_work}${a#"$work_dir"}"
        elif [[ "$a" == "$TOKENIZER_DIR"* ]]; then
          a="${dst_tok}${a#"$TOKENIZER_DIR"}"
        fi
        mapped+=("$a")
      done
      docker run --rm --network host \
        -e VLLM_PLUGINS= \
        -e OPENAI_API_KEY="$OPENAI_API_KEY" \
        -e PYTHONUNBUFFERED=1 \
        -e http_proxy= -e https_proxy= -e HTTP_PROXY= -e HTTPS_PROXY= -e ALL_PROXY= -e all_proxy= \
        -v "$TOKENIZER_DIR:/tokenizer:ro" \
        -v "$work_dir:/work" \
        --entrypoint vllm \
        "$BENCH_IMAGE" \
        bench serve "${mapped[@]}" 2>&1 | tee "$log_file"
      ;;
    docker-exec)
      [[ -n "$DOCKER_CONTAINER" ]] || die "EXEC_MODE=docker-exec 必须设置 DOCKER_CONTAINER（如常驻纯 CPU 压测容器 vllm-bench-cpu）"
      local mapped=()
      local a
      for a in "${args[@]}"; do
        if [[ -n "$CONTAINER_TOKENIZER_DIR" && "$a" == "$TOKENIZER_DIR"* ]]; then
          a="${CONTAINER_TOKENIZER_DIR}${a#"$TOKENIZER_DIR"}"
        fi
        mapped+=("$a")
      done
      docker exec \
        -e VLLM_PLUGINS= \
        -e OPENAI_API_KEY="$OPENAI_API_KEY" \
        -e PYTHONUNBUFFERED=1 \
        -e http_proxy= -e https_proxy= -e HTTP_PROXY= -e HTTPS_PROXY= -e ALL_PROXY= -e all_proxy= \
        "$DOCKER_CONTAINER" \
        vllm bench serve "${mapped[@]}" 2>&1 | tee "$log_file"
      ;;
    *) die "不支持的 EXEC_MODE=$EXEC_MODE" ;;
  esac
}

# ---------- 2b. 封装 sglang (0.5.19 / sglang_client:v1) 调用 ----------
run_sglang_python() {
  local work_dir="$1"
  local log_file="$2"
  shift 2
  local args=("$@")

  if [[ "$DRY_RUN" == "1" ]]; then
    note "[DRY_RUN] [sglang/${EXEC_MODE}/${BENCH_IMAGE}] python3 ${args[*]}"
    return 0
  fi

  case "$EXEC_MODE" in
    local)
      (
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
        export OPENAI_API_KEY="$OPENAI_API_KEY"
        export PYTHONUNBUFFERED=1
        python3 "${args[@]}"
      ) 2>&1 | tee "$log_file"
      ;;
    docker-run)
      local mapped=()
      local dst_work="/work"
      local dst_tok="/tokenizer"
      local dst_kit="/bench-kit"
      local a
      for a in "${args[@]}"; do
        if [[ "$a" == "$work_dir"* ]]; then
          a="${dst_work}${a#"$work_dir"}"
        elif [[ "$a" == "$TOKENIZER_DIR"* ]]; then
          a="${dst_tok}${a#"$TOKENIZER_DIR"}"
        elif [[ "$a" == "$SCRIPT_DIR"* ]]; then
          a="${dst_kit}${a#"$SCRIPT_DIR"}"
        fi
        mapped+=("$a")
      done
      # 显式覆盖 --entrypoint python3，避免 sglang_client:v1 默认 dev_entrypoint 拦截参数
      docker run --rm --network host \
        -e OPENAI_API_KEY="$OPENAI_API_KEY" \
        -e PYTHONUNBUFFERED=1 \
        -e http_proxy= -e https_proxy= -e HTTP_PROXY= -e HTTPS_PROXY= -e ALL_PROXY= -e all_proxy= \
        -v "$SCRIPT_DIR:/bench-kit:ro" \
        -v "$TOKENIZER_DIR:/tokenizer:ro" \
        -v "$work_dir:/work" \
        --entrypoint python3 \
        "$BENCH_IMAGE" \
        "${mapped[@]}" 2>&1 | tee "$log_file"
      ;;
    docker-exec)
      [[ -n "$DOCKER_CONTAINER" ]] || die "EXEC_MODE=docker-exec 必须设置 DOCKER_CONTAINER（如 sglang-bench-cpu）"
      local mapped=()
      local a
      for a in "${args[@]}"; do
        if [[ -n "$CONTAINER_TOKENIZER_DIR" && "$a" == "$TOKENIZER_DIR"* ]]; then
          a="${CONTAINER_TOKENIZER_DIR}${a#"$TOKENIZER_DIR"}"
        elif [[ -n "$CONTAINER_SCRIPT_DIR" && "$a" == "$SCRIPT_DIR"* ]]; then
          a="${CONTAINER_SCRIPT_DIR}${a#"$SCRIPT_DIR"}"
        fi
        mapped+=("$a")
      done
      docker exec \
        -e OPENAI_API_KEY="$OPENAI_API_KEY" \
        -e PYTHONUNBUFFERED=1 \
        -e http_proxy= -e https_proxy= -e HTTP_PROXY= -e HTTPS_PROXY= -e ALL_PROXY= -e all_proxy= \
        "$DOCKER_CONTAINER" \
        python3 "${mapped[@]}" 2>&1 | tee "$log_file"
      ;;
    *) die "不支持的 EXEC_MODE=$EXEC_MODE" ;;
  esac
}

build_extra_body() {
  local salt="$1"
  local fields=('"temperature":0')
  case "$BACKEND" in
    openai-chat|vllm-chat|sglang-oai-chat|lmdeploy-chat)
      fields+=("\"chat_template_kwargs\":{\"enable_thinking\":${ENABLE_THINKING}}")
      if [[ "$BENCH_CLIENT" == "sglang" && "$INJECT_STREAM_USAGE" == "1" ]]; then
        fields+=('"stream_options":{"include_usage":true}')
      fi
      ;;
  esac
  if [[ "$BENCH_CLIENT" == "sglang" && "$INJECT_IGNORE_EOS_EXTRA_BODY" == "1" ]]; then
    fields+=('"ignore_eos":true')
  fi
  if [[ "$USE_CACHE_SALT" == "1" ]]; then
    fields+=("\"cache_salt\":\"${salt}\"")
  fi
  local IFS=','
  printf '{%s}' "${fields[*]}"
}

# ---------- 3. 服务连通性与空闲门禁 ----------
METRICS_URL="${SERVICE_URL%/}/metrics"
if [[ "$DRY_RUN" != "1" ]]; then
  health=$(curl -sS -o /dev/null -m 5 -w '%{http_code}' "${SERVICE_URL%/}/health" 2>/dev/null || echo "000")
  note "健康检查 ${SERVICE_URL%/}/health -> HTTP ${health}"
  if [[ "$health" != "200" ]]; then
    note "WARN: /health 返回 ${health}（部分非 vLLM 网关可能不提供 /health，继续通过 /v1/models 核查）"
    mcode=$(curl -sS -o /dev/null -m 5 -w '%{http_code}' -H "Authorization: Bearer ${OPENAI_API_KEY}" "${SERVICE_URL%/}/v1/models" 2>/dev/null || echo "000")
    [[ "$mcode" == "200" ]] || die "服务端不可用：/health=${health}, /v1/models=${mcode}"
  fi
  if [[ "$ALLOW_LIVE_TRAFFIC" != "1" ]]; then
    python3 "$SCRIPT_DIR/metrics_probe.py" snapshot \
      --metrics-url "$METRICS_URL" \
      --out "$OUT_ROOT/preflight_metrics.json" \
      --check-idle || die "服务端当前存在线上流量，终止压测。请先摘流后再运行。"
  fi
fi

# ---------- 4. 逐模式、逐并发执行 ----------
IFS=',' read -r -a mode_list <<< "$MODES"
IFS=',' read -r -a conc_list <<< "$CONCURRENCIES"

DATASET_SHA=""
if [[ -n "$DATASET_DIR" && -f "$DATASET_DIR/manifest.json" ]]; then
  DATASET_SHA=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest()[:16])' "$DATASET_DIR/manifest.json")
fi

for mode in "${mode_list[@]}"; do
  for conc in "${conc_list[@]}"; do
    # cold-p 仅做 0% 命中对照，默认跳过极大并发以免耗时过长（可用 COLD_P_MAX_CONC 覆盖）
    if [[ "$mode" == "cold-p" && "$conc" -gt "${COLD_P_MAX_CONC:-8}" ]]; then
      note "跳过 cold-p 高并发 c=${conc}（超过 COLD_P_MAX_CONC=${COLD_P_MAX_CONC:-8}）"
      continue
    fi

    run_id="${TRACK}_${mode}_c${conc}_$(date +%Y%m%d-%H%M%S)"
    # 短标签避免给 80K prompt 增加多余头部 token
    short_tag="$(printf '%s' "$run_id" | cksum | awk '{print $1}')"
    run_dir="$OUT_ROOT/${TRACK}/${mode}/c${conc}"
    mkdir -p "$run_dir"
    extra_body=$(build_extra_body "$run_id")

    # 按模式动态计算当轮 turns（兼顾小并发统计稳定性、高并发总耗时与 910B c=16 的 KV 余量）
    if [[ -n "$TURNS" ]]; then
      eff_turns="$TURNS"
    elif [[ "$mode" == "pure-p" || "$mode" == "pure-p-tuned" ]]; then
      if [[ "$PURE_P_TURNS" == "auto" ]]; then
        need_t=$(( (16 + conc - 1) / conc ))
        min_t=$(( conc >= 12 ? 3 : 4 ))
        (( need_t < min_t )) && need_t="$min_t"
        # 夹紧至数据集 manifest 中实际生成的 pure-p 轮次上限
        max_avail=$(python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); print(m.get("modes",{}).get("pure-p",{}).get("turns", m.get("pure_p_turns", m.get("turns_per_session", 3))))' "$DATASET_DIR/manifest.json" 2>/dev/null || echo 6)
        (( need_t > max_avail )) && need_t="$max_avail"
        eff_turns="$need_t"
      else
        eff_turns="$PURE_P_TURNS"
      fi
    else
      if [[ "$DECODE_TURNS" == "auto" ]]; then
        eff_turns=$(( conc <= 2 ? 3 : 2 ))
      else
        eff_turns="$DECODE_TURNS"
      fi
    fi

    note "================================================================"
    note "开始点位：HW=${HARDWARE_NAME} CLIENT=${BENCH_CLIENT} TRACK=${TRACK} MODE=${mode} CONC=${conc} TURNS=${eff_turns} BACKEND=${BACKEND}"
    note "输出目录：${run_dir}"

    if [[ "$TRACK" == "prefix_repetition_native" ]]; then
      # 原生 prefix_repetition 轨道（vLLM）：每轮派生唯一 seed，彻底避免 pure-p 与 colocated 跨模式 100% 串缓存
      local_out_len="$NATIVE_OUTPUT_LEN"
      if [[ "$mode" == "pure-p" || "$mode" == "pure-p-tuned" || "$mode" == "cold-p" ]]; then
        local_out_len=1
      fi
      total_prompts=$((conc * NATIVE_PROMPTS_PER_PREFIX))
      native_seed=$(( (short_tag % 2000000000) + 1 ))
      if [[ "$DRY_RUN" != "1" ]]; then
        python3 "$SCRIPT_DIR/metrics_probe.py" snapshot --metrics-url "$METRICS_URL" --out "$run_dir/metrics_before.json" || true
        python3 "$SCRIPT_DIR/metrics_probe.py" watch \
          --metrics-url "$METRICS_URL" --interval "$WATCH_INTERVAL_SEC" --out "$run_dir/metrics_watch.json" >/dev/null 2>&1 &
        WATCH_PID=$!
      fi

      run_vllm_bench "$run_dir" "$run_dir/eval.log" \
        --backend "$BACKEND" \
        --base-url "${SERVICE_URL%/}" \
        --endpoint "$ENDPOINT" \
        --model "$MODEL" \
        --tokenizer "$TOKENIZER_DIR" \
        --tokenizer-mode "$TOKENIZER_MODE" \
        --dataset-name prefix_repetition \
        --prefix-repetition-prefix-len "$NATIVE_PREFIX_LEN" \
        --prefix-repetition-suffix-len "$NATIVE_SUFFIX_LEN" \
        --prefix-repetition-num-prefixes "$conc" \
        --prefix-repetition-output-len "$local_out_len" \
        --num-prompts "$total_prompts" \
        --max-concurrency "$conc" \
        --request-rate inf \
        --ignore-eos \
        --seed "$native_seed" \
        --ready-check-timeout-sec 0 \
        --percentile-metrics ttft,tpot,itl,e2el \
        --metric-percentiles 50,90,95,99 \
        --goodput "ttft:${TTFT_SLA_MS}" "tpot:${TPOT_SLA_MS}" \
        --extra-body "$extra_body" \
        --save-result \
        --save-detailed \
        --result-dir "$run_dir" \
        --result-filename "result.json"
      stop_metrics_watch
    elif [[ "$TRACK" == "gsp_native" ]]; then
      # 原生 generated-shared-prefix 轨道（SGLang 0.5.19 厂商对表轨）：每轮派生唯一 seed，执行后规范化为标准 result.json
      local_out_len="$NATIVE_OUTPUT_LEN"
      if [[ "$mode" == "pure-p" || "$mode" == "pure-p-tuned" || "$mode" == "cold-p" ]]; then
        local_out_len=1
      fi
      total_prompts=$((conc * NATIVE_PROMPTS_PER_PREFIX))
      native_seed=$(( (short_tag % 2000000000) + 1 ))
      rm -f "$run_dir/sglang_raw.jsonl"
      if [[ "$DRY_RUN" != "1" ]]; then
        python3 "$SCRIPT_DIR/metrics_probe.py" snapshot --metrics-url "$METRICS_URL" --out "$run_dir/metrics_before.json" || true
        python3 "$SCRIPT_DIR/metrics_probe.py" watch \
          --metrics-url "$METRICS_URL" --interval "$WATCH_INTERVAL_SEC" --out "$run_dir/metrics_watch.json" >/dev/null 2>&1 &
        WATCH_PID=$!
      fi

      sgl_extra_flags=()
      if [[ "$SGLANG_CACHE_REPORT" == "1" ]]; then
        sgl_extra_flags+=(--cache-report)
      fi
      if [[ "$mode" == "cold-p" && "$SGLANG_FLUSH_CACHE_ON_COLD" == "1" ]]; then
        sgl_extra_flags+=(--flush-cache)
      fi

      run_sglang_python "$run_dir" "$run_dir/eval.log" \
        -m sglang.benchmark.serving \
        --backend "$BACKEND" \
        --base-url "${SERVICE_URL%/}" \
        --model "$MODEL" \
        --tokenizer "$TOKENIZER_DIR" \
        --dataset-name generated-shared-prefix \
        --gsp-num-groups "$conc" \
        --gsp-prompts-per-group "$NATIVE_PROMPTS_PER_PREFIX" \
        --gsp-system-prompt-len "$NATIVE_PREFIX_LEN" \
        --gsp-question-len "$NATIVE_SUFFIX_LEN" \
        --gsp-output-len "$local_out_len" \
        --num-prompts "$total_prompts" \
        --max-concurrency "$conc" \
        --request-rate inf \
        --warmup-requests 0 \
        --seed "$native_seed" \
        --ready-check-timeout-sec 0 \
        --output-details \
        --output-file "$run_dir/sglang_raw.jsonl" \
        --extra-request-body "$extra_body" \
        ${sgl_extra_flags[@]+"${sgl_extra_flags[@]}"}
      stop_metrics_watch

      if [[ "$DRY_RUN" != "1" ]]; then
        python3 "$SCRIPT_DIR/sglang_bench_adapter.py" normalize \
          --raw-jsonl "$run_dir/sglang_raw.jsonl" \
          --out "$run_dir/result.json" \
          --num-prompts "$total_prompts" \
          --ttft-sla-ms "$TTFT_SLA_MS" \
          --tpot-sla-ms "$TPOT_SLA_MS" \
          --expected-output-len "$local_out_len"
      fi
    else
      # 两段式配对 JSONL 轨道（speed_bench / prefix_rep_paired，vLLM 与 SGLang 共享同一份保序切片）
      w_copies="$WARMUP_COPIES"
      if [[ "$w_copies" == "auto" ]]; then
        if (( DP_SIZE > 1 && conc <= DP_WARMUP_MAX_CONC )); then
          w_copies="$DP_SIZE"
        else
          w_copies=1
        fi
      fi

      note "切分当轮配对集（concurrency=${conc}, active_sessions=${ACTIVE_SESSIONS}, turns=${eff_turns}, warmup_copies=${w_copies}, run_tag=${short_tag}）..."
      slice_json=$(python3 "$SCRIPT_DIR/build_dataset.py" slice \
        --dataset-dir "$DATASET_DIR" \
        --mode "$mode" \
        --concurrency "$conc" \
        --active-sessions "$ACTIVE_SESSIONS" \
        --turns "$eff_turns" \
        --warmup-copies "$w_copies" \
        --run-tag "$short_tag" \
        --out-dir "$run_dir")
      warmup_prompts=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["warmup_prompts"])' "$slice_json")
      eval_prompts=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["eval_prompts"])' "$slice_json")

      # Stage A: Warmup（不计入正式性能结果）
      if (( warmup_prompts > 0 )) && [[ -f "$run_dir/warmup.jsonl" ]]; then
        if [[ "$DRY_RUN" != "1" ]]; then
          python3 "$SCRIPT_DIR/metrics_probe.py" snapshot --metrics-url "$METRICS_URL" --out "$run_dir/metrics_pre_warmup.json" || true
        fi
        if (( DP_SIZE > 1 && w_copies >= DP_SIZE )); then
          warmup_conc="$DP_SIZE"
        else
          warmup_conc="$conc"
        fi
        note "阶段 1/2 [预热]：发送 ${warmup_prompts} 条前缀预热请求（max_concurrency=${warmup_conc}）..."
        if [[ "$BENCH_CLIENT" == "sglang" ]]; then
          run_sglang_python "$run_dir" "$run_dir/warmup.log" \
            "$SCRIPT_DIR/sglang_bench_adapter.py" run \
            --backend "$BACKEND" \
            --base-url "${SERVICE_URL%/}" \
            --endpoint "$ENDPOINT" \
            --model "$MODEL" \
            --tokenizer "$TOKENIZER_DIR" \
            --dataset-path "$run_dir/warmup.jsonl" \
            --override-output-len 1 \
            --max-concurrency "$warmup_conc" \
            --warmup-requests 0 \
            --inject-ignore-eos "$INJECT_IGNORE_EOS_EXTRA_BODY" \
            --inject-stream-usage "$INJECT_STREAM_USAGE" \
            --extra-request-body "$extra_body" \
            --raw-output-file "$run_dir/sglang_warmup_raw.jsonl"
        else
          run_vllm_bench "$run_dir" "$run_dir/warmup.log" \
            --backend "$BACKEND" \
            --base-url "${SERVICE_URL%/}" \
            --endpoint "$ENDPOINT" \
            --model "$MODEL" \
            --tokenizer "$TOKENIZER_DIR" \
            --tokenizer-mode "$TOKENIZER_MODE" \
            --dataset-name custom \
            --dataset-path "$run_dir/warmup.jsonl" \
            --custom-output-len 1 \
            --skip-chat-template \
            --disable-shuffle \
            --num-prompts "$warmup_prompts" \
            --max-concurrency "$warmup_conc" \
            --request-rate inf \
            --ignore-eos \
            --ready-check-timeout-sec 0 \
            --extra-body "$extra_body"
        fi
      fi

      # 记录正式计时前的服务端 /metrics 快照，并审计 DP>1 预热是否均衡落到全部 rank
      if [[ "$DRY_RUN" != "1" ]]; then
        python3 "$SCRIPT_DIR/metrics_probe.py" snapshot --metrics-url "$METRICS_URL" --out "$run_dir/metrics_before.json" || true
        if [[ -f "$run_dir/metrics_pre_warmup.json" && -f "$run_dir/metrics_before.json" ]] && (( DP_SIZE > 1 && w_copies >= DP_SIZE )); then
          python3 "$SCRIPT_DIR/metrics_probe.py" diff \
            --before "$run_dir/metrics_pre_warmup.json" \
            --after "$run_dir/metrics_before.json" \
            --out "$run_dir/warmup_delta.json" >/dev/null || true
          python3 - "$run_dir/warmup_delta.json" "$DP_SIZE" <<'PY'
import json, sys
from pathlib import Path
d = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
dp = int(sys.argv[2])
per_eng = d.get("per_engine_delta_prompt_tokens") or {}
vals = [float(v) for v in per_eng.values()]
if len(vals) >= dp and max(vals) > 0:
    ratio = min(vals) / max(vals)
    if ratio < 0.75:
        print(
            f"[bench] WARN: DP={dp} 预热阶段各 engine 分配不均：{per_eng} (min/max={ratio:.2f})，"
            "可能因双 API Server 竞态导致个别前缀只在单侧 rank 缓存！",
            file=sys.stderr,
        )
PY
        fi
        # 启动后台 KV/排队峰值采样器
        python3 "$SCRIPT_DIR/metrics_probe.py" watch \
          --metrics-url "$METRICS_URL" --interval "$WATCH_INTERVAL_SEC" --out "$run_dir/metrics_watch.json" >/dev/null 2>&1 &
        WATCH_PID=$!
      fi

      # Stage B: 正式计时压测
      note "阶段 2/2 [正式计时]：发送 ${eval_prompts} 条请求（max_concurrency=${conc}）..."
      if [[ "$BENCH_CLIENT" == "sglang" ]]; then
        exp_out_mode="$EXPECTED_OUTPUT_LEN"
        if [[ "$mode" == "pure-p" || "$mode" == "pure-p-tuned" || "$mode" == "cold-p" ]]; then
          exp_out_mode=1
        fi
        sgl_eval_flags=()
        if [[ "$SGLANG_CACHE_REPORT" == "1" ]]; then
          sgl_eval_flags+=(--cache-report)
        fi
        if [[ "$mode" == "cold-p" && "$SGLANG_FLUSH_CACHE_ON_COLD" == "1" ]]; then
          sgl_eval_flags+=(--flush-cache)
        fi
        run_sglang_python "$run_dir" "$run_dir/eval.log" \
          "$SCRIPT_DIR/sglang_bench_adapter.py" run \
          --backend "$BACKEND" \
          --base-url "${SERVICE_URL%/}" \
          --endpoint "$ENDPOINT" \
          --model "$MODEL" \
          --tokenizer "$TOKENIZER_DIR" \
          --dataset-path "$run_dir/eval.jsonl" \
          --override-output-len -1 \
          --max-concurrency "$conc" \
          --warmup-requests 0 \
          --inject-ignore-eos "$INJECT_IGNORE_EOS_EXTRA_BODY" \
          --inject-stream-usage "$INJECT_STREAM_USAGE" \
          --extra-request-body "$extra_body" \
          --ttft-sla-ms "$TTFT_SLA_MS" \
          --tpot-sla-ms "$TPOT_SLA_MS" \
          --expected-output-len "$exp_out_mode" \
          --raw-output-file "$run_dir/sglang_raw.jsonl" \
          --result-json "$run_dir/result.json" \
          ${sgl_eval_flags[@]+"${sgl_eval_flags[@]}"}
      else
        # 必须带 --skip-chat-template 防止 CustomDataset 客户端二次套模板
        run_vllm_bench "$run_dir" "$run_dir/eval.log" \
          --backend "$BACKEND" \
          --base-url "${SERVICE_URL%/}" \
          --endpoint "$ENDPOINT" \
          --model "$MODEL" \
          --tokenizer "$TOKENIZER_DIR" \
          --tokenizer-mode "$TOKENIZER_MODE" \
          --dataset-name custom \
          --dataset-path "$run_dir/eval.jsonl" \
          --custom-output-len -1 \
          --skip-chat-template \
          --disable-shuffle \
          --num-prompts "$eval_prompts" \
          --max-concurrency "$conc" \
          --request-rate inf \
          --ignore-eos \
          --ready-check-timeout-sec 0 \
          --percentile-metrics ttft,tpot,itl,e2el \
          --metric-percentiles 50,90,95,99 \
          --goodput "ttft:${TTFT_SLA_MS}" "tpot:${TPOT_SLA_MS}" \
          --extra-body "$extra_body" \
          --save-result \
          --save-detailed \
          --result-dir "$run_dir" \
          --result-filename "result.json"
      fi
      stop_metrics_watch
    fi

    if [[ "$DRY_RUN" == "1" ]]; then
      continue
    fi

    # 采集正式计时后的服务端 /metrics，合并 watch 期间采集的真实 KV/排队峰值
    python3 "$SCRIPT_DIR/metrics_probe.py" snapshot --metrics-url "$METRICS_URL" --out "$run_dir/metrics_after.json" || true
    watch_arg=()
    if [[ -f "$run_dir/metrics_watch.json" ]]; then
      watch_arg=(--watch "$run_dir/metrics_watch.json")
    fi
    python3 "$SCRIPT_DIR/metrics_probe.py" diff \
      --before "$run_dir/metrics_before.json" \
      --after "$run_dir/metrics_after.json" \
      ${watch_arg[@]+"${watch_arg[@]}"} \
      --out "$run_dir/metrics_delta.json" >/dev/null || true

    # 写入 meta.json 并追加 summary.csv（附带输出长度、retokenized 与缓存命中多重审计）
    python3 - "$run_dir" "$SUMMARY_CSV" \
      "$HARDWARE_NAME" "$NUM_CARDS" "$NUM_NODES" "$DP_SIZE" "$PRECISION" "$ENGINE" \
      "$BENCH_CLIENT" "$BACKEND" \
      "$TRACK" "$mode" "$conc" "$eff_turns" "$DATASET_SHA" "$EXPECTED_OUTPUT_LEN" <<'PY'
import csv, json, sys
from pathlib import Path

(
    run_dir_s, summary_csv_s,
    hw, cards, nodes, dp, prec, eng,
    bench_client, backend,
    track, mode, conc, turns, ds_sha, exp_out_s
) = sys.argv[1:]
run_dir = Path(run_dir_s)
res_path = run_dir / "result.json"
delta_path = run_dir / "metrics_delta.json"

res = json.loads(res_path.read_text(encoding="utf-8")) if res_path.exists() else {}
delta = json.loads(delta_path.read_text(encoding="utf-8")) if delta_path.exists() else {}

completed = int(res.get("completed") or 0)
total_out = float(res.get("total_output_tokens") or 0.0)
avg_out = round(total_out / completed, 2) if completed > 0 else None
total_out_retok = res.get("total_output_tokens_retokenized")
avg_out_retok = (
    round(float(total_out_retok) / completed, 2)
    if (completed > 0 and total_out_retok is not None)
    else None
)
exp_out = int(exp_out_s)

if mode in ("pure-d", "colocated") and exp_out > 0:
    if avg_out is not None:
        rel_err = abs(avg_out - exp_out) / exp_out
        if rel_err > 0.05:
            print(
                f"[bench] WARN: {hw} {track}/{mode} c={conc} 实测平均输出仅 {avg_out:.1f} tokens（目标 {exp_out}，偏差 {rel_err*100:.1f}%）！"
                "服务端可能忽略了 ignore_eos 导致提前截断，跨硬件对比前请务必核查！",
                file=sys.stderr,
            )
    if avg_out_retok is not None:
        rel_retok = abs(avg_out_retok - exp_out) / exp_out
        if rel_retok > 0.05:
            print(
                f"[bench] WARN: {hw} {track}/{mode} c={conc} retokenized 实际平均输出仅 {avg_out_retok:.1f} tokens（目标 {exp_out}，偏差 {rel_retok*100:.1f}%）！"
                "可能缺失流式 usage 或发生 EOS 提前截断！",
                file=sys.stderr,
            )

meta = {
    "hardware": hw,
    "num_cards": int(cards),
    "num_nodes": int(nodes),
    "dp_size": int(dp),
    "precision": prec,
    "engine": eng,
    "bench_client": bench_client,
    "backend": backend,
    "itl_mode": res.get("itl_mode", "raw_chunk_interval"),
    "track": track,
    "mode": mode,
    "concurrency": int(conc),
    "turns": int(turns),
    "expected_output_len": 1 if mode in ("pure-p", "pure-p-tuned", "cold-p") else exp_out,
    "actual_avg_output_tokens": avg_out,
    "actual_avg_output_tokens_retokenized": avg_out_retok,
    "dataset_manifest_sha16": ds_sha,
    "server_metrics_delta": delta,
}
(run_dir / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

def g(k, default=""):
    v = res.get(k)
    return "" if v is None else v

hit_rate = delta.get("prefix_cache_hit_rate")
if hit_rate is None and isinstance(res.get("sglang_cache_report"), dict):
    pct = res["sglang_cache_report"].get("cache_hit_rate_pct")
    if pct is not None:
        hit_rate = round(float(pct) / 100.0, 4)
if mode != "cold-p" and hit_rate is not None and hit_rate < 0.80:
    print(
        f"[bench] WARN: {hw} {track}/{mode} c={conc} 实测服务端前缀命中率仅 {hit_rate*100:.1f}% (<80%)！"
        "可能触发 KV Cache LRU 淘汰或 DP 路由未命中。",
        file=sys.stderr,
    )

accept_len = res.get("spec_decode_acceptance_length")
if accept_len is None:
    accept_len = delta.get("spec_acceptance_length", "")
accept_rate = res.get("spec_decode_acceptance_rate")
if accept_rate is None:
    accept_rate = delta.get("spec_acceptance_rate_pct", "")

kv_peak = delta.get("peak_kv_cache_usage_max")
if kv_peak is None:
    kv_peak = delta.get("post_kv_cache_usage_max")
wait_peak = delta.get("peak_waiting_requests")

row = [
    hw, cards, nodes, prec, eng, track, mode, conc, turns,
    g("completed"), g("failed"), g("duration"),
    "" if avg_out is None else avg_out,
    g("request_throughput"), g("request_goodput"),
    g("output_throughput"), g("total_token_throughput"),
    g("mean_ttft_ms"), g("median_ttft_ms"), g("p95_ttft_ms"), g("p99_ttft_ms"),
    g("mean_tpot_ms"), g("median_tpot_ms"), g("p95_tpot_ms"), g("p99_tpot_ms"),
    g("mean_itl_ms"), g("median_itl_ms"), g("p95_itl_ms"), g("p99_itl_ms"),
    accept_len, accept_rate,
    "" if hit_rate is None else hit_rate,
    "" if kv_peak is None else kv_peak,
    "" if wait_peak is None else wait_peak,
    str(res_path),
]
with Path(summary_csv_s).open("a", newline="", encoding="utf-8") as fh:
    csv.writer(fh).writerow(row)
PY
    note "点位完成：${mode} c=${conc}"
  done
done

note "全部压测完成！汇总表：${SUMMARY_CSV}"
