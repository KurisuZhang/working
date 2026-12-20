# 910B & 燧原 L600 同步、实机自检与压测调用执行手册

> 适用范围：
> - **910B（`10.157.64.7`）**：纯 CPU 压测容器 `vllm-bench-cpu`（`vllm/vllm-openai-cpu:catl-v0.32.0-arm64`），`BENCH_CLIENT=vllm`
> - **L600（`10.157.64.51`）**：纯 CPU 压测容器 `sglang-bench-cpu`（直接复用原镜像 `sglang_client:v1`，内置上游 `sglang 0.5.19`，**绝不改镜像名、不新拉镜像**），`BENCH_CLIENT=sglang`

---

## 执行前硬约束

1. **L600 磁盘约束**：`10.157.64.51` 根分区 `/`（含 `/var/lib/docker`）已用 **98%（仅剩 19 GB）**，`/data` 有 **3.3 TB** 可用。严禁新拉镜像，所有测试产物严格落 `/data/catl`。
2. **数据字节级一致**：`10.157.64.7:/data/catl/` 已备好完整套件与 128 会话双轨数据集（约 1.9 GB），L600 直接 `rsync` 拉取并校验 `manifest.json` SHA-256：
   - `track_b_speedbench/manifest.json`：`3def30fedaf00d19aaf8d8944f5702f108d2d9d072a854fe9186027a7a6aed14`
   - `track_a_random/manifest.json`：`e32877f2728a8e3589f7370493729567e1947f4167aa6f671f77a68b8b86da8b`
3. **停流门禁**：压测已启动的推理服务前确保无线上流量（脚本默认通过 `/metrics` 门禁检查 `running=0, waiting=0`，除非显式设 `ALLOW_LIVE_TRAFFIC=1`）。

---

## 第 1 步：L600 从 `10.157.64.7` 一键同步与零流量实机自检

登录 L600（`10.157.64.51`）后只需执行 **2 条命令**：

```bash
# 1) 从 10.157.64.7 一键同步完整脚本、128 会话双轨数据集与手册（约 1.9 GB）
mkdir -p /data/catl
rsync -avP root@10.157.64.7:/data/catl/{bench-kit,datasets,run-l600.sh,init-l600-sglang.sh,plot-report.sh,DeepSeek-V4.1-Flash性能压测与PD分离评估方案.md} /data/catl/

# 校验两端数据集 SHA-256 一致
sha256sum /data/catl/datasets/track_b_speedbench/manifest.json /data/catl/datasets/track_a_random/manifest.json

# 2) 一键以原镜像 sglang_client:v1 起常驻容器 sglang-bench-cpu 并自动跑完 3 项零流量自检：
#    - 自检 1：bash -n + py_compile + sglang 0.5.19 接口与 backend 列表探测（self-check）
#    - 自检 2：容器内 Mock OpenAI SSE 全链路冒烟测试（真跑 sglang.benchmark.serving.benchmark()）
#    - 自检 3：128 并发 speed_bench 与 gsp_native 跨模式唯一 seed 的 DRY_RUN 预览
bash /data/catl/init-l600-sglang.sh
```

> 若两机内网直连受限无法 `rsync`，可在本机 Mac 经跳板机同步 `bench-kit/`，再通过跳板机中转数据集或于 `sglang-bench-cpu` 容器内以相同 `--seed 42 --max-sessions 128` 重建。

---

## 第 2 步：压测已启动推理服务前的 30 秒核查

无论推理服务是 **vLLM** 还是 **SGLang**，开压前先确认服务地址、真实 `served-model-name` 和 `/metrics`：

```bash
export TARGET_URL="http://127.0.0.1:8000"   # 910B 为 http://10.157.64.7:7000；SGLang 常为 :30000；vLLM 常为 :8000
export TARGET_KEY="EMPTY"                   # 若服务开启了 api-key，替换为实际 key（如 $VLLM_API_KEY）

# 1) 查真实 model id（后续 MODEL=... 必须与返回中的 id 字段逐字一致）
curl -sS -H "Authorization: Bearer $TARGET_KEY" "$TARGET_URL/v1/models" | python3 -m json.tool

# 2) 查服务是否空闲 + /metrics 指标名（判断是 vllm:* 还是 sglang:* / sglang_*）
curl -sS "$TARGET_URL/metrics" | grep -E "prefix_cache|cached_tokens|cache_hit_rate|kv_cache_usage|token_usage|spec_|num_requests|num_running|num_queue" | head -n 30
```

### 2.1 手工 `curl` 调用已启动推理服务（开压前验通接口与参数）

#### A. vLLM 与 SGLang 通用：非流式 `/v1/chat/completions`（验证连通性、`enable_thinking=false` 与 `usage`）
```bash
export TARGET_URL="http://127.0.0.1:8000"         # 910B 为 http://10.157.64.7:7000；SGLang 常为 http://127.0.0.1:30000
export TARGET_MODEL="deepseek-v4.1-flash-1017"    # 替换为 /v1/models 返回的真实 id
export TARGET_KEY="EMPTY"                         # 910B 若开启鉴权替换为实际 VLLM_API_KEY

curl -sS "$TARGET_URL/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TARGET_KEY" \
  -d "{
    \"model\": \"$TARGET_MODEL\",
    \"messages\": [{\"role\": \"user\", \"content\": \"用一句话介绍 DeepSeek MLA 注意力机制。\"}],
    \"max_tokens\": 64,
    \"temperature\": 0,
    \"stream\": false,
    \"chat_template_kwargs\": {\"enable_thinking\": false}
  }" | python3 -m json.tool
```
**核对要点**：返回 `choices[0].message.content` 非空（无 `<think>` 泄漏到正文）且 `usage.completion_tokens` 正常。

#### B. vLLM 与 SGLang 通用：流式 SSE `/v1/chat/completions`（验证 `ignore_eos=true` 与 `stream_options.include_usage=true`）
```bash
curl -N -sS "$TARGET_URL/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $TARGET_KEY" \
  -d "{
    \"model\": \"$TARGET_MODEL\",
    \"messages\": [{\"role\": \"user\", \"content\": \"请只回复一个字：好\"}],
    \"max_completion_tokens\": 32,
    \"temperature\": 0,
    \"stream\": true,
    \"ignore_eos\": true,
    \"stream_options\": {\"include_usage\": true},
    \"chat_template_kwargs\": {\"enable_thinking\": false}
  }"
```
**核对要点**：
1. 末尾 `data:` 块应出现 `"usage":{"prompt_tokens":...,"completion_tokens":32,...}`（确认流式返回 `usage`，避免客户端统计失真）；
2. `completion_tokens` 应严格打满 `32`（确认服务端尊重 `ignore_eos: true`，不会在回复“好”后提前停止）。

#### C. SGLang 服务端专属探活、原生 `/generate` 与缓存核验 `curl`（默认端口 `:30000`）
```bash
export SGL_URL="http://127.0.0.1:30000"

# 1) 查看 SGLang 服务端配置、引擎版本与投机解码状态
curl -sS "$SGL_URL/get_server_info" | python3 -m json.tool

# 2) 通过 /v1/chat/completions 核验 RadixCache 命中明细（连发两次，第二次应出现 cached_tokens > 0）
curl -sS "$SGL_URL/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4.1-flash-1017",
    "messages": [{"role": "user", "content": "请简述前缀缓存 RadixAttention 的核心原理。"}],
    "max_completion_tokens": 32,
    "temperature": 0,
    "stream": false,
    "return_cached_tokens_details": true,
    "chat_template_kwargs": {"enable_thinking": false}
  }' | python3 -m json.tool

# 3) SGLang 原生 /generate 接口调用示例（非 OpenAI 兼容路径，仅用于原生排障）
curl -sS "$SGL_URL/generate" \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Explain KV cache prefix reuse in one sentence:",
    "sampling_params": {"max_new_tokens": 32, "temperature": 0, "ignore_eos": true}
  }' | python3 -m json.tool

# 4) 可选：仅独占压测冷启动排障时清空 RadixCache（严禁在有线上流量或正式命中压测前执行！）
# curl -sS -X POST "$SGL_URL/flush_cache"
```

#### D. vLLM 服务端快速探活 `curl`（910B `:7000` / L600 `vllm_ttcu_030` `:8000`）
```bash
# 健康检查（返回 HTTP 200 且空体即正常）
curl -i -sS "http://10.157.64.7:7000/health"

# 910B 线上服务带鉴权单次非流式探测（注意：仅在确认允许探测时执行）
curl -sS "http://10.157.64.7:7000/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer ${VLLM_API_KEY}" \
  -d '{
    "model": "deepseek-v4.1-flash-1017",
    "messages": [{"role": "user", "content": "ping"}],
    "max_tokens": 16,
    "temperature": 0,
    "chat_template_kwargs": {"enable_thinking": false}
  }' | python3 -m json.tool
```

### 2.2 客户端 × 服务端参数速查表

| 压测客户端 | 已启动推理服务端 | `BENCH_CLIENT` | `BACKEND` | 典型端口 | 缓存与 ITL 口径说明 |
|---|---|---|---|---|---|
| **`sglang_client:v1`**（L600） | **vLLM**（如 `vllm_ttcu_030` / `vllm-ascend`） | `sglang` | `vllm-chat` | `:8000` / `:7000` | 走 `/v1/chat/completions`；原始 SSE chunk ITL，与 910B `vllm bench` **100% 同口径** |
| **`sglang_client:v1`**（L600） | **SGLang**（如 `sglang.launch_server`） | `sglang` | `sglang-oai-chat` | `:30000` | 走 `/v1/chat/completions`；可加 `SGLANG_CACHE_REPORT=1`；`TPOT` 同口径，`ITL` 在投机开启时会按 token 摊平 |
| **`vllm-bench-cpu`**（910B） | **vLLM**（如 `vllm-ascend` / `vllm_ttcu_030`） | `vllm` | `openai-chat` | `:7000` / `:8000` | 走 `/v1/chat/completions` + `--skip-chat-template`；原始 SSE chunk ITL |
| **`vllm-bench-cpu`**（910B） | **SGLang**（OpenAI 兼容接口） | `vllm` | `openai-chat` | `:30000` | 走 `/v1/chat/completions` + `--skip-chat-template`；`metrics_probe.py` 自动兼容 SGLang `/metrics` |

---

## 第 3 步：使用 `sglang`（`sglang_client:v1`）调用已启动的推理服务

### 3.1 调用已启动的 **vLLM 推理服务**（如 L600 `vllm_ttcu_030` `:8000`）

```bash
# ① 先跑最小单点验真（c=1，约 1~2 分钟，核对输出均长≈1024、命中率≈90%、无 WARN）
SERVICE_URL="http://127.0.0.1:8000" \
  MODEL="deepseek-v4.1-flash-1017" \
  OPENAI_API_KEY="EMPTY" \
  BACKEND="vllm-chat" \
  DP_SIZE=1 \
  MODES="pure-p,colocated" CONCURRENCIES="1" TURNS=1 \
  OUT_ROOT="/data/catl/results/l600_verify" \
  bash /data/catl/run-l600.sh

cat /data/catl/results/l600_verify/speed_bench/colocated/c1/meta.json

# ② 正式全量压测：Track B 主轨（SPEED-Bench 真实语料，全四阶段，1~128 并发）
SERVICE_URL="http://127.0.0.1:8000" \
  MODEL="deepseek-v4.1-flash-1017" \
  OPENAI_API_KEY="EMPTY" \
  BACKEND="vllm-chat" \
  ENGINE="vllm-ttcu-030" DP_SIZE=1 \
  TRACK="speed_bench" DATASET_DIR="/data/catl/datasets/track_b_speedbench" \
  MODES="pure-p,pure-d,colocated,cold-p" CONCURRENCIES="1,4,8,16,32,64,128" \
  OUT_ROOT="/data/catl/results/l600" \
  bash /data/catl/run-l600.sh

# ③ Track A 算力基线（配对随机前缀）
SERVICE_URL="http://127.0.0.1:8000" \
  MODEL="deepseek-v4.1-flash-1017" \
  BACKEND="vllm-chat" ENGINE="vllm-ttcu-030" \
  TRACK="prefix_rep_paired" DATASET_DIR="/data/catl/datasets/track_a_random" \
  MODES="pure-p,pure-d,colocated" CONCURRENCIES="1,4,16,64,128" \
  OUT_ROOT="/data/catl/results/l600" \
  bash /data/catl/run-l600.sh

# ④ 可选：L600 专职 P 档（关投机 + 放大 batched_tokens 重启服务后，保持同一 HARDWARE_NAME）
SERVICE_URL="http://127.0.0.1:8000" \
  MODEL="deepseek-v4.1-flash-1017" \
  BACKEND="vllm-chat" \
  MODES="pure-p-tuned" CONCURRENCIES="4,8,16,32,64,128" \
  OUT_ROOT="/data/catl/results/l600" \
  bash /data/catl/run-l600.sh
```

### 3.2 调用已启动的 **SGLang 推理服务**（如 `sglang.launch_server` `:30000`）

```bash
# ① 单点验真（c=1，开启 SGLANG_CACHE_REPORT=1 采集逐请求缓存命中）
SERVICE_URL="http://127.0.0.1:30000" \
  MODEL="deepseek-v4.1-flash-1017" \
  OPENAI_API_KEY="EMPTY" \
  BACKEND="sglang-oai-chat" \
  SGLANG_CACHE_REPORT=1 \
  ENGINE="sglang-l600" DP_SIZE=1 \
  MODES="pure-p,colocated" CONCURRENCIES="1" TURNS=1 \
  OUT_ROOT="/data/catl/results/l600_sgl_verify" \
  bash /data/catl/run-l600.sh

# ② 正式全量压测（Track B 主轨，1~128 并发）
SERVICE_URL="http://127.0.0.1:30000" \
  MODEL="deepseek-v4.1-flash-1017" \
  BACKEND="sglang-oai-chat" SGLANG_CACHE_REPORT=1 \
  ENGINE="sglang-l600" DP_SIZE=1 \
  TRACK="speed_bench" DATASET_DIR="/data/catl/datasets/track_b_speedbench" \
  MODES="pure-p,pure-d,colocated,cold-p" CONCURRENCIES="1,4,8,16,32,64,128" \
  OUT_ROOT="/data/catl/results/l600" \
  bash /data/catl/run-l600.sh

# ③ 可选：SGLang 原生 generated-shared-prefix 厂商对表轨（自动每轮派生唯一 seed 防串缓存）
SERVICE_URL="http://127.0.0.1:30000" \
  MODEL="deepseek-v4.1-flash-1017" \
  BACKEND="sglang-oai-chat" SGLANG_CACHE_REPORT=1 \
  TRACK="gsp_native" MODES="pure-p,colocated" CONCURRENCIES="4,16,64" \
  OUT_ROOT="/data/catl/results/l600" \
  bash /data/catl/run-l600.sh
```

> 若希望接 SGLang 服务端时 **ITL 也保持原始 SSE chunk 口径**（不按 token 数摊平），只需把 `BACKEND` 改成 `vllm-chat`（均打 `/v1/chat/completions`，仅需关掉 `SGLANG_CACHE_REPORT=0`）。

### 3.3 底层单条直连命令参考（不走套件、直接用 `sglang_client:v1` 单测已启动服务）

```bash
# 方式 A：直接调原生 python3 -m sglang.benchmark.serving（注意补齐 stream_options.include_usage=true 防截断虚报）
docker exec -e OPENAI_API_KEY="EMPTY" sglang-bench-cpu \
  python3 -m sglang.benchmark.serving \
    --backend vllm-chat \
    --base-url http://127.0.0.1:8000 \
    --model deepseek-v4.1-flash-1017 \
    --tokenizer /data/models/DeepSeek-V4.1-Flash-1017 \
    --dataset-name generated-shared-prefix \
    --gsp-num-groups 16 --gsp-prompts-per-group 6 \
    --gsp-system-prompt-len 72000 --gsp-question-len 8000 --gsp-output-len 1024 \
    --num-prompts 96 --max-concurrency 16 --request-rate inf --warmup-requests 0 \
    --seed 20261220 --output-details --output-file /data/catl/results/manual_sglang.jsonl \
    --extra-request-body '{"temperature":0,"chat_template_kwargs":{"enable_thinking":false},"stream_options":{"include_usage":true},"ignore_eos":true}'

# 方式 B：用 L600 的 sglang_client:v1 远程打 910B（10.157.64.7:7000）做 1 个跨客户端锚点校验（确认偏差 < 2%）
SERVICE_URL="http://10.157.64.7:7000" \
  MODEL="deepseek-v4.1-flash-1017" \
  OPENAI_API_KEY="<910B_VLLM_API_KEY>" \
  HARDWARE_NAME="Ascend-910B-2x8-sglang-check" NUM_CARDS=16 NUM_NODES=2 DP_SIZE=2 \
  BACKEND="vllm-chat" \
  MODES="colocated" CONCURRENCIES="4" TURNS=2 \
  OUT_ROOT="/data/catl/results/cross_client_anchor" \
  bash /data/catl/run-l600.sh
```

---

## 第 4 步：使用 `vllm`（`vllm-bench-cpu`）调用已启动的推理服务

### 4.1 调用 910B 已启动的 **vLLM 推理服务**（`http://10.157.64.7:7000`）

登录 `910B-1`（`10.157.64.7`），在**停流独占窗口**下执行：

```bash
# ① 先跑最小单点验真（c=1，核查 avg_output≈1024、命中率≈90%、DP2 预热均衡无 WARN）
MODES="pure-p,colocated" CONCURRENCIES="1" TURNS=1 \
  OUT_ROOT="/data/catl/results/910b_verify" \
  bash /data/catl/run-910b.sh

cat /data/catl/results/910b_verify/speed_bench/colocated/c1/meta.json

# ② 正式全量压测：Track B 主轨（SPEED-Bench，默认 CONCURRENCIES=1,2,4,6,8,12,16，全四阶段）
bash /data/catl/run-910b.sh

# ③ Track A 算力基线（配对随机前缀）
TRACK="prefix_rep_paired" DATASET_DIR="/data/catl/datasets/track_a_random" \
  MODES="pure-p,pure-d,colocated" CONCURRENCIES="1,4,8,16" \
  bash /data/catl/run-910b.sh

# ④ 可选：vLLM 原生 prefix_repetition 对表轨（自动每轮派生唯一 seed 防串缓存）
TRACK="prefix_repetition_native" \
  MODES="pure-p,colocated" CONCURRENCIES="4,8,16" \
  bash /data/catl/run-910b.sh
```

### 4.2 用 `vllm-bench-cpu` 调用已启动的 **L600（vLLM 或 SGLang）推理服务**

只要网络可达（如 `10.157.64.7` 可访问 `10.157.64.51`），也可以直接用 `vllm-bench-cpu` 打已启动的 L600 服务：

```bash
BENCH_CLIENT="vllm" EXEC_MODE="docker-exec" DOCKER_CONTAINER="vllm-bench-cpu" \
  BACKEND="openai-chat" \
  HARDWARE_NAME="Enflame-L600-1x8" NUM_CARDS=8 NUM_NODES=1 DP_SIZE=1 \
  PRECISION="FP8" ENGINE="sglang-or-vllm-l600" \
  SERVICE_URL="http://10.157.64.51:30000" \
  MODEL="deepseek-v4.1-flash-1017" \
  TOKENIZER_DIR="/data/catl/tokenizer" \
  OPENAI_API_KEY="EMPTY" \
  TRACK="speed_bench" DATASET_DIR="/data/catl/datasets/track_b_speedbench" \
  MODES="pure-p,pure-d,colocated,cold-p" CONCURRENCIES="1,4,8,16,32,64,128" \
  OUT_ROOT="/data/catl/results/l600_via_vllm_client" \
  bash /data/catl/bench-kit/run_bench_suite.sh
```

### 4.3 底层单条直连命令参考（直接用 `vllm bench serve` 单测已启动服务）

```bash
# 直接通过 vllm-bench-cpu 对已启动的 vLLM / SGLang OpenAI 服务发起单轮 prefix_repetition 压测
docker exec -e VLLM_PLUGINS= -e OPENAI_API_KEY="<KEY_OR_EMPTY>" vllm-bench-cpu \
  vllm bench serve \
    --backend openai-chat \
    --base-url http://10.157.64.7:7000 \
    --endpoint /v1/chat/completions \
    --model deepseek-v4.1-flash-1017 \
    --tokenizer /data/catl/tokenizer \
    --tokenizer-mode auto \
    --dataset-name prefix_repetition \
    --prefix-repetition-prefix-len 72000 \
    --prefix-repetition-suffix-len 8000 \
    --prefix-repetition-num-prefixes 8 \
    --prefix-repetition-output-len 1024 \
    --num-prompts 48 --max-concurrency 8 --request-rate inf \
    --ignore-eos --seed 20261220 --ready-check-timeout-sec 0 \
    --percentile-metrics ttft,tpot,itl,e2el --metric-percentiles 50,90,95,99 \
    --goodput ttft:10000 tpot:30 \
    --extra-body '{"temperature":0,"chat_template_kwargs":{"enable_thinking":false}}' \
    --save-result --save-detailed \
    --result-dir /data/catl/results/manual_vllm --result-filename result.json
```

> 若直接喂我们切好的 `eval.jsonl`（`--dataset-name custom`），务必加上 `--custom-output-len -1 --skip-chat-template --disable-shuffle`（否则客户端会二次套模板或打乱会话轮转）。

---

## 第 5 步：合并 910B + L600 结果一键出 6 张对比图与 PD 配比报告

在 L600（或 910B）任一侧汇总两台机器的结果目录后一键出图：

```bash
# 例：在 L600 上拉回 910B 结果，直接用 sglang-bench-cpu 内置 pandas/matplotlib 出图
rsync -avP root@10.157.64.7:/data/catl/results/910b/ /data/catl/results/910b/

docker exec sglang-bench-cpu python3 /data/catl/bench-kit/analyze_and_plot.py \
  --inputs /data/catl/results/910b /data/catl/results/l600 \
  --out-dir /data/catl/report_910b_vs_l600 \
  --ttft-sla-ms 10000 --tpot-sla-ms 30 --sla-stat mean \
  --pd-efficiency 0.85 --pd-efficiency-opt 0.90

ls -lh /data/catl/report_910b_vs_l600/
cat /data/catl/report_910b_vs_l600/report_summary.md
```

产出位于 `/data/catl/report_910b_vs_l600/`：`01_pareto_frontier.png` ~ `06_mtp_and_cache_health.png`、`pd_sizing_table.csv` 与 `report_summary.md`（自动附带缓存命中率、输出截断、`retokenized` 与跨客户端审计提示）。
