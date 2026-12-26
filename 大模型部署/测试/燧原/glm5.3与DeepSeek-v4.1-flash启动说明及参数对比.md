# 燧原 TokenForce 460 服务器模型启动说明与原文档参数对比

> **适用环境**：主机 `10.157.64.51`（`JQ-CSSG-1-8-22u-92`），8 × TokenForce 460（144 GiB/卡，驱动 `4.1.11`），容器 `gs_test`（镜像 `vllm_ttcu_030:20261130-fixed`，`vllm 0.30.0` + `vllm_ttcu 0.30.0+4.1.20261113` + `torch_ttcu 2.13.0+4.1.20261130`）。  
> **参考原文档**：`vllm-ttcu使用说明-to宁德(1).docx`  
> **更新日期**：2026-12-21

---

## 0. 容器进入与前提检查

```bash
# 若宿主机刚重启，gs_test 的 RestartPolicy=no，需先启动容器：
docker start gs_test

# 进入容器（注意容器名是 gs_test，不是 gc_test）
docker exec -it gs_test bash

# 检查 8 张卡是否全部在线且空闲（宿主机执行）
tfsmi
```

---

## 1. GLM-5.3 启动方式与参数对比（✅ 实测通过）

### 1.1 当前实测通过的启动命令

容器内已保存相同脚本：`/tmp/run_glm53_tp8_inner.sh`。

```bash
# 清理可能干扰的残留环境变量
unset VLLM_LOGGING_CONFIG_PATH LMCACHE_CONFIG_FILE LMCACHE_TTCU_SKIP_VLLM_CP_GATHER \
      PP_STAGE_COUNT PP_LAYER_PARTITION PP_MODEL_LAYERS

# 运行与补丁环境变量
export PYTHONHASHSEED=100126
export VLLM_ENABLE_V1_MULTIPROCESSING=1
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export VLLM_ENGINE_READY_TIMEOUT_S=7200
export TOPS_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export TTCU_AUTOPATCH=1
export LMCACHE_GPU_SRC=/data/ningde/LMCache-GPU
export PYTHONPATH=/data/ningde/LMCache-GPU

# TTCU / vLLM 调度与日志环境变量
export DEEP_EP_DISABLE_TRACE=1
export TURBO_STREAM_SCHEDULE_CREDIT=4
export VLLM_MULTI_STREAM_GEMM_TOKEN_THRESHOLD=-1
export VLLM_LOGGING_LEVEL=INFO
export VLLM_GCU_RANK_LOG_PATH=/tmp
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export PYTORCH_TFML_BASED_TTCU_CHECK=1
export TORCHTTCU_INDUCTOR_ENABLE=0
export ENABLE_I64_CHECK=0
export TORCH_TFCCL_AVOID_RECORD_STREAMS=1

# 拉起服务（后台运行建议用 setsid ... > /tmp/glm53_tp8.log 2>&1 < /dev/null &）
/usr/local/bin/vllm serve /data/models/glm-5.3 \
  --host 0.0.0.0 \
  --port 30000 \
  --served-model-name glm-5.3 \
  --tensor-parallel-size 8 \
  --gpu-memory-utilization 0.88 \
  --max-model-len 65536 \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8_ds_mla \
  --trust-remote-code \
  --tool-call-parser glm47 \
  --reasoning-parser glm45 \
  --enable-auto-tool-choice \
  --speculative-config '{"method":"mtp","num_speculative_tokens":3}' \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4,8,16,32,64]}' \
  --max-num-seqs 64 \
  --block-size 256 \
  --max-num-batched-tokens 16384 \
  --no-enable-prefix-caching \
  --api-server-count 1 \
  --enable-prompt-tokens-details
```

**实测结果**：
- 冷启动耗时约 **6 分 11 秒**，单卡权重+非 torch 占 `107.42 GiB`，KV cache `16.19 GiB`，8 卡均运行平稳（`31–34℃`，`~275W`）。
- 数学问答（`17 * 23`）准确输出 `17 × 23 = 391`，思考链正常解析到 `message.reasoning` 字段（耗时 `3.27s`）。
- 流式代码生成完整准确（TTFT `0.30s`，吞吐 **101.1 tok/s**）。
- 工具调用（`get_weather`）准确解析出参数 `{"city": "上海"}`（耗时 `0.72s`，`finish_reason=tool_calls`）。

---

### 1.2 GLM-5.3 与原文档参数逐项对比

| 类别 | 项目 | 原文档配置 | 当前可用配置 | 改动原因与实测现象 |
|---|---|---|---|---|
| **环境变量** | `VLLM_LOGGING_CONFIG_PATH` | `./logging_config.json` | **移除（unset）** | 容器内不存在 `./logging_config.json`，设置会导致启动读取失败 |
| **环境变量** | `VLLM_LOGGING_LEVEL` | `DEBUG` | `INFO` | 避免调试日志刷屏；排障时可按需改回 `DEBUG` |
| **环境变量** | `TTCU_AUTOPATCH` + `PYTHONPATH` + `LMCACHE_GPU_SRC` | 未设置 | `TTCU_AUTOPATCH=1`、`LMCACHE_GPU_SRC=/data/ningde/LMCache-GPU`、`PYTHONPATH=/data/ningde/LMCache-GPU` | 使用 `fp8_ds_mla` 时需由 `sitecustomize.py` 加载 `lmcache_ttcu` 替换 `cp_gather_and_upconvert_fp8_kv_cache`（否则走 CUDA 路径报 `Expected false to be true`）；容器内原 `lmcache_gpu.pth` 指向不存在的旧路径，故需通过 `PYTHONPATH` 指向 `/data/ningde/LMCache-GPU` |
| **环境变量** | 多进程/设备控制 | 未显式设置 | `VLLM_WORKER_MULTIPROC_METHOD=spawn`、`VLLM_ENABLE_V1_MULTIPROCESSING=1`、`VLLM_ENGINE_READY_TIMEOUT_S=7200`、`TOPS_VISIBLE_DEVICES=0..7`、`PYTHONHASHSEED=100126` | 对齐 TTCU 容器最佳实践，防止多进程上下文异常及加载超时 |
| **模型路径** | 模型目录 | `/data/models/glm5.3` | `/data/models/glm-5.3` | 本机实际目录名含连字符，原路径不存在 |
| **模型名称** | `--served-model-name` | 未设置（默认为完整路径） | `glm-5.3` | 方便客户端统一以 `glm-5.3` 调用 |
| **并行策略** | 并行参数 | `--data-parallel-size 8 --enable-expert-parallel` + `--additional_config '{"async_scheduling":true,"disable_dp_sampler":true,"set_cpu_affinity":true}'` | `--tensor-parallel-size 8`（移除 EP 与 DP 专用 `--additional_config`） | DP8+EP8 下单卡模型加载即占 `113.28 GiB`，调大 `max-num-batched-tokens` 到 `8192` 时在显存探测阶段触发峰值故障；改用 TP=8 单卡显存压力更低且已完整验证通过 |
| **KV Cache** | `--kv-cache-dtype` | `fp8` | **`fp8_ds_mla`** | **关键修复**：GLM-5.3 为 DSA/MLA 架构，原文档普通 `fp8` 无匹配 scaling factor，实测 prompt 超过 6 tokens 即出现严重乱码/答非所问；改为 `fp8_ds_mla` 后精度完全正常 |
| **图捕获** | `--compilation-config` | `{"cudagraph_mode": "FULL_AND_PIECEWISE"}` | **`{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4,8,16,32,64]}`** | **关键修复**：`FULL_AND_PIECEWISE` 会对变长 prefill 捕获全图，易引起输出异常且冷启动慢（8–9 分钟）；`FULL_DECODE_ONLY` 仅捕获 decode 图，启动缩短至约 6 分钟且输出稳定 |
| **投机解码** | `--speculative-config` | `"{"method":"mtp","num_speculative_tokens":3 }}` | `'{"method":"mtp","num_speculative_tokens":3}'` | 修复原文档中的引号不匹配及多余 `}` 语法错误 |
| **批处理上限** | `--max-num-batched-tokens` | `256` | **`16384`** | **关键修复**：原文档 `256` 过小，工具调用等 prompt > 256 tokens 时会触发分块 prefill，命中 `fp8_mqa_logits_kernel_ttcu400.turbo` 断言 `op_assertion true_kv_len >= 0 failed`（`Detected CP assert`）导致服务崩溃 |
| **前缀缓存** | Prefix Caching | 未指定（默认开启） | `--no-enable-prefix-caching` | 精度验证阶段建议关闭以测试真实 prefill；生产压吞吐时可改为 `--enable-prefix-caching` |
| **保持一致** | 其他参数 | `--host 0.0.0.0`、`--port 30000`、`--gpu-memory-utilization 0.88`、`--max-model-len 65536`、`--dtype bfloat16`、`--quantization fp8`、`--trust-remote-code`、`--tool-call-parser glm47`、`--reasoning-parser glm45`、`--enable-auto-tool-choice`、`--max-num-seqs 64`、`--block-size 256`、`--api-server-count 1`、`--enable-prompt-tokens-details` | 完全一致 | 注：容器文档 `/root/g53/INSTALL_zh.md` 记录了 `prompt >= 65536` 会触发 TTCU Triton `grid.x <= 65535` 缺陷，生产建议保持 `--max-model-len 65536` |

---

## 2. DeepSeek-V4.1-Flash 启动方式与参数对比（❌ 当前 `vllm_ttcu` 尚不支持）

### 2.1 当前实测使用的启动命令

容器内已保存相同脚本：`/tmp/run_dsv41_inner.sh`。

```bash
# 清理可能干扰的环境变量（不要携带 GLM-5.3 的 LMCache/TTCU_AUTOPATCH 变量）
unset VLLM_LOGGING_CONFIG_PATH LMCACHE_CONFIG_FILE LMCACHE_GPU_SRC PYTHONPATH \
      TTCU_AUTOPATCH LMCACHE_TTCU_SKIP_VLLM_CP_GATHER \
      PP_STAGE_COUNT PP_LAYER_PARTITION PP_MODEL_LAYERS

export DEEP_EP_DISABLE_TRACE=1
export TURBO_STREAM_SCHEDULE_CREDIT=4
export VLLM_MULTI_STREAM_GEMM_TOKEN_THRESHOLD=-1
export VLLM_LOGGING_LEVEL=INFO
export VLLM_GCU_RANK_LOG_PATH=/tmp
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export PYTORCH_TFML_BASED_TTCU_CHECK=1
export TORCHTTCU_INDUCTOR_ENABLE=0
export ENABLE_I64_CHECK=0
export TORCH_TFCCL_AVOID_RECORD_STREAMS=1

/usr/local/bin/vllm serve /data/models/DeepSeek-V4.1-Flash-1017 \
  --host 0.0.0.0 \
  --port 30005 \
  --served-model-name deepseek-v4.1-flash \
  --tokenizer-mode deepseek_v41 \
  --tool-call-parser deepseek_v41 \
  --reasoning-parser deepseek_v41 \
  --enable-auto-tool-choice \
  --kv-cache-dtype fp8 \
  --gpu-memory-utilization 0.85 \
  --max-model-len 65536 \
  -dp 8 \
  -tp 1 \
  --block-size 256 \
  --enable-expert-parallel \
  --moe-backend auto \
  --trust-remote-code \
  --compilation-config '{ "cudagraph_mode": "FULL_AND_PIECEWISE" }' \
  --kernel-config '{ "enable_jit_warmup": false }' \
  --engram-config '{ "cpu_offload": false }' \
  --speculative-config '{ "method": "dspark", "num_speculative_tokens": 5, "draft_sample_method": "probabilistic", "rejection_sample_method": "synthetic", "synthetic_acceptance_rates": [0.8597, 0.7391, 0.6354, 0.5462, 0.4696], "enable_adaptive_verification": false }' \
  --additional-config '{ "dspark_fused_markov": true }' \
  --all2all-backend=deepep_low_latency \
  --max-num-batched-tokens 600
```

> **后续若安装 `numactl` 并启用 NUMA 绑定**：本机 8 张卡对应的物理 NUMA 拓扑为 `3 0 0 2 7 4 4 6`（见第 4 节），应追加：  
> `--numa-bind --numa-bind-nodes 3 0 0 2 7 4 4 6`

---

### 2.2 DeepSeek-V4.1-Flash 与原文档参数逐项对比

| 类别 | 项目 | 原文档配置 | 当前测试配置 | 改动原因与说明 |
|---|---|---|---|---|
| **环境变量** | `VLLM_LOGGING_CONFIG_PATH` | `./logging_config.json` | **移除（unset）** | 容器内无该文件 |
| **环境变量** | `VLLM_LOGGING_LEVEL` | `DEBUG` | `INFO` | 精简日志输出，便于定位报错 |
| **环境变量** | LMCache 相关变量 | 未提及 | 显式 `unset TTCU_AUTOPATCH LMCACHE_GPU_SRC PYTHONPATH` | 避免与 GLM-5.3 的补丁环境串扰 |
| **模型路径** | 模型目录 | `/data/models/deepseek-v4.1-flash-1017` | `/data/models/DeepSeek-V4.1-Flash-1017` | Linux 区分大小写，原路径不存在 |
| **监听地址** | `--host` | `10.12.120.95` | `0.0.0.0` | 原文档写死了其他机器的 IP，本机 IP 为 `10.157.64.51` |
| **NUMA 绑定** | `--numa-bind` / `--numa-bind-nodes` | `--numa-bind --numa-bind-nodes 0 0 0 0 1 1 1 1` | **暂时移除**（装好 `numactl` 后应改为 `3 0 0 2 7 4 4 6`） | 1) 容器未装 `numactl`，加参数直接报 `RuntimeError: numactl is required`；2) 本机有 8 个 NUMA 节点，卡 0–7 的实际本地 NUMA 节点为 `3 0 0 2 7 4 4 6` |
| **投机解码提示** | `--speculative-config` | 含 `"rejection_sample_method": "synthetic"` 与固定接受率数组 | 测试时暂保持原文档一致 | ⚠️ **生产注意**：`synthetic` 是压测用的模拟接受率模式，后续软件栈升级能跑起来后，做真实业务推理或精度验证时应改用真实拒绝采样，勿沿用 `synthetic` |
| **保持一致** | 其他所有参数 | `--port 30005`、`--served-model-name deepseek-v4.1-flash`、`--tokenizer-mode/--tool-call-parser/--reasoning-parser deepseek_v41`、`--kv-cache-dtype fp8`、`--gpu-memory-utilization 0.85`、`--max-model-len 65536`、`-dp 8 -tp 1`、`--block-size 256`、`--enable-expert-parallel`、`--moe-backend auto`、`--trust-remote-code`、`--compilation-config`、`--kernel-config`、`--engram-config`、`--additional-config`、`--all2all-backend=deepep_low_latency`、`--max-num-batched-tokens 600` | 完全一致 | 按原文档原样保留 |

---

### 2.3 当前无法启动的根因说明（供反馈燧原）

48 个权重分片读取完成后，8 个 DP worker 统一报错退出：
```text
File "/usr/local/lib/python3.12/dist-packages/vllm/models/deepseek_v41/nvidia/model.py", line 823, in load_weights
KeyError: 'layers.0.attn.fused_wqa_wkv.weight_scale'
```

**代码级根因**：容器内与 `/data/ningde/TokenTurbo_4.1.20261130_deb_amd64.run` 中的最新 `vllm_ttcu` 为 `0.30.0+4.1.20261113`，尚未适配 `DeepSeek-V4.1`：
1. `vllm_ttcu/models/__init__.py` 只注册了 `DeepseekV4ForCausalLM`（对应 `/data/models/deepseek-v4-flash`），未注册 `DeepseekV41ForCausalLM`。
2. `vllm_ttcu/kernels/quantization/fp8.py:206` 与 `deepseek_v4_fp8.py:158` 仅判断 `model_type == "deepseek_v4"`，未包含 `"deepseek_v41"`，导致回落至 `fp8_ttcu`。
3. `DeepSeek-V4.1-Flash-1017` 线性层为 `[32, 32]` + `ue8m0` MXFP8 量化（需要 `.weight_scale`），而 `vllm_ttcu/kernels/quantization/deepseek_v4_fp8.py` 覆盖了上游 `vllm 0.30.0` 同名实现，明确标注 `# [TokenForce] linear not supported e8m0fnu` 且仅注册 `.weight_scale_inv`。

**解决路径**：需向燧原获取已适配 `DeepseekV41ForCausalLM` 及 `[32, 32]` UE8M0 MXFP8 线性层的新版 `vllm_ttcu` / `TokenTurbo` 安装包后再启用上述命令。

---

## 3. 服务验证与彻底停服命令

### 3.1 验证 GLM-5.3 推理接口（容器内或宿主机）

```bash
# 1. 健康检查
curl -s http://127.0.0.1:30000/health && echo "OK"

# 2. 对话测试（注意 vllm 0.30.0 思考链字段名为 message.reasoning）
curl -s -X POST http://127.0.0.1:30000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "glm-5.3",
    "messages": [{"role": "user", "content": "请用中文简洁回答：17 * 23 等于多少？"}],
    "max_tokens": 512,
    "temperature": 0
  }'
```

### 3.2 彻底停服（避免残留 `VLLM::` 子进程占卡）

```bash
# 容器内执行：先优雅停止主进程，再清理所有残留 VLLM:: Worker 与 resource_tracker
docker exec gs_test bash -c '
  pkill -TERM -f "vllm serve" 2>/dev/null || true
  sleep 5
  for p in $(ps -eo pid,args | grep -E "VLLM::|vllm serve|resource_tracker" | grep -v grep | awk "{print \$1}"); do
    kill -9 "$p" 2>/dev/null || true
  done
'

# 宿主机确认 8 张卡利用率均已回到 0%
tfsmi
```

---

## 4. 附录：本机 8 卡 PCIe 与 NUMA 节点映射

| 卡号 (DEV) | PCIe Bus ID | 所属 NUMA Node | 序列号 (SN) |
|---|---|---|---|
| 0 | `0000:03:00.0` | **3** | `6B21100A20008` |
| 1 | `0000:24:00.0` | **0** | `6B21100A20019` |
| 2 | `0000:29:00.0` | **0** | `6B21100A20003` |
| 3 | `0000:64:00.0` | **2** | `6B21100A20017` |
| 4 | `0000:83:00.0` | **7** | `6B21100A20012` |
| 5 | `0000:a4:00.0` | **4** | `6B21100A20018` |
| 6 | `0000:a9:00.0` | **4** | `6B21100A20011` |
| 7 | `0000:e5:00.0` | **6** | `6B21100A20024` |
