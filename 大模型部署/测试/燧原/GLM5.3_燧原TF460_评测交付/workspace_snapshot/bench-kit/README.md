# `bench-kit` 使用说明（910B vs 燧原 L600 · 80K / 90% 缓存命中 / PD 推算）

配套方案文档见上级目录：[DeepSeek-V4.1-Flash性能压测与PD分离评估方案.md](file:///Users/lin/Desktop/work/大模型部署/acend910b-DeepSeek/v0.32.0rc1/DeepSeek-V4.1-Flash性能压测与PD分离评估方案.md)。

## 文件清单

| 文件 | 职责 |
|---|---|
| `build_dataset.py` | 按真实 `deepseek_v41` 分词器构建 80K / 90% 多会话独立前缀主数据集（支持 `speed-bench` / `local` / `random`），输出 `manifest.json` SHA-256 指纹，并支持按并发 `C` 秒级切出 `warmup.jsonl` 与 `eval.jsonl` |
| `sglang_bench_adapter.py` | 适配 L600 本地已有镜像 `sglang_client:v1`（上游 `sglang 0.5.19`）：提供 `self-check` 自检、按原序加载 `warmup.jsonl`/`eval.jsonl` 直接驱动原生 `sglang.benchmark.serving.benchmark()` 发压（自动补齐 `stream_options.include_usage` 与 `ignore_eos`），并将输出规范化为与 `vllm bench serve` 同构的 `result.json` |
| `metrics_probe.py` | 压测前检查 `/metrics` 防止误压线上流量；压测期间通过 `watch` 后台抓取真实在途 KV 峰值与排队峰值；统一兼容 vLLM 与 SGLang 0.5.x（`sglang:`/`sglang_` 前缀、`cached_tokens_total` 增量命中率、`dp_rank` 预热均衡审计） |
| `run_bench_suite.sh` | 统一双客户端（`BENCH_CLIENT=vllm \| sglang`）压测驱动脚本，支持 `docker-run` / `docker-exec` / `local` 三种执行模式，涵盖 `speed_bench`、`prefix_rep_paired`、`prefix_repetition_native`（vLLM）与 `gsp_native`（SGLang）四条轨道 |
| `run_l600_sglang.example.sh` | 燧原 L600 单机 8 卡开箱即用启动模板（直接复用原镜像名 `sglang_client:v1`，默认 `1~128` 并发） |
| `analyze_and_plot.py` | 汇总多台硬件测试结果（同点位重跑自动去重保留最新）、推算 PD 分离最优 `xP:yD` 配比，并一键输出 6 张高清标准图表与带数据质量/跨客户端审计告警的 Markdown 汇总报告 |

## 快速上手

### 1. 构建压测集（一次生成，两端复用）

```bash
# Track B：SPEED-Bench 真实语料（128 独立会话，覆盖 1~128 并发）
python3 build_dataset.py build \
  --source speed-bench --speed-bench-subset throughput_100k \
  --tokenizer /data/catl/tokenizer \
  --max-sessions 128 --turns-per-session 3 --pure-p-turns 6 --workers 8 \
  --out-dir /data/catl/datasets/track_b_speedbench

# Track A：配对随机前缀算力基线（128 独立会话）
python3 build_dataset.py build \
  --source random \
  --tokenizer /data/catl/tokenizer \
  --max-sessions 128 --turns-per-session 3 --pure-p-turns 6 --workers 8 \
  --out-dir /data/catl/datasets/track_a_random
```

### 2. 运行压测（默认自动拉取/使用官方纯 CPU 镜像，不复用 910B 生产镜像）

先用 `DRY_RUN=1` 预览实际命令，确认后再正式执行：

```bash
# 910B 独占窗口执行示例（默认自动选带 catl- 前缀的纯 CPU 镜像 vllm/vllm-openai-cpu:catl-v0.32.0-<arch>）
HARDWARE_NAME="Ascend-910B-2x8" NUM_CARDS=16 NUM_NODES=2 DP_SIZE=2 \
  PRECISION="W8A8" ENGINE="vllm-ascend-0.32.0rc1" \
  SERVICE_URL="http://10.157.64.7:7000" \
  MODEL="deepseek-v4.1-flash-1017" \
  TOKENIZER_DIR="/data/catl/tokenizer" \
  OPENAI_API_KEY="$VLLM_API_KEY" \
  EXEC_MODE="docker-exec" \
  DOCKER_CONTAINER="vllm-bench-cpu" \
  TRACK="speed_bench" \
  DATASET_DIR="/data/catl/datasets/track_b_speedbench" \
  MODES="pure-p,pure-d,colocated,cold-p" \
  CONCURRENCIES="1,2,4,6,8,12,16" \
  OUT_ROOT="/data/catl/results/910b" \
  bash /data/catl/bench-kit/run_bench_suite.sh
```

> - 默认使用常驻纯 CPU 容器 `vllm-bench-cpu`（镜像 `vllm/vllm-openai-cpu:catl-v0.32.0-<arch>`，挂载 `/data/catl:/data/catl`），配合 `EXEC_MODE=docker-exec` 省去每轮容器启停耗时；若不想常驻容器，可设 `EXEC_MODE=docker-run`；
> - **燧原 L600 侧复用已有 `sglang_client:v1`（上游 `sglang 0.5.19`，不修改镜像名）**：
>   - 先起常驻容器（注意覆盖 `--entrypoint bash`）：
>     `docker run -d --name sglang-bench-cpu --network host --restart unless-stopped --entrypoint bash -v /data/catl:/data/catl -v /data/models:/data/models:ro sglang_client:v1 -c "sleep infinity"`
>   - 自检：`docker exec sglang-bench-cpu python3 /data/catl/bench-kit/sglang_bench_adapter.py self-check`
>   - 压测：直接运行 `bash run_l600_sglang.example.sh`（默认 `BENCH_CLIENT=sglang BACKEND=vllm-chat` 保持原始帧 ITL 与 910B 同口径；若 L600 服务端跑 SGLang 可设 `BACKEND=sglang-oai-chat SGLANG_CACHE_REPORT=1`；厂商对表可设 `TRACK=gsp_native`）；
> - 若在无 Docker 权限的独立压测机用 venv 装了 vLLM CPU wheel：设 `EXEC_MODE=local`；
> - 跑 **L600 专职 P 档**（关投机 / 放大 `batched_tokens`）时，保持相同的 `HARDWARE_NAME` 并设 `MODES="pure-p-tuned"`，`analyze_and_plot.py` 会自动同时输出默认参数与 P 专职参数两组 PD 配比推算。

### 3. 出图与 PD 配比推算

```bash
# 预览 6 张标准图表样式（使用仿真演示数据）
python3 analyze_and_plot.py --demo --out-dir ./demo_charts

# 正式合并 910B 与 L600 实测结果出图
python3 analyze_and_plot.py \
  --inputs ./bench-80k/910b ./bench-80k/l600 \
  --out-dir ./final_report \
  --ttft-sla-ms 10000 --tpot-sla-ms 30 --sla-stat mean
```
