# `test_glm` 容器重启与 GLM-5.3 推理服务运维手册

> **适用环境**：燧原 TokenForce 460 × 8 服务器 `10.157.64.51`（主机名 `JQ-CSSG-1-8-22u-92`）
> **目标容器**：`test_glm`（镜像 `vllm_ttcu_030:20261130-fixed`，`--net=host --ipc=host --privileged`，挂载 `/data:/data`、`/home:/home`）
> **推理模型**：`/data/models/glm-5.3`（FP8，监听 `9090` 端口）

---

## 一、登录服务器与前置检查

### 1.1 登录到 GPU 宿主机
通过跳板机 `sshyd` 登录到 `10.157.64.51`：
```bash
ssh root@10.157.64.51
```

### 1.2 检查 8 张卡是否被其他容器占用（最关键）
在起 `test_glm` 推理服务前，**必须确认没有其他容器（如 `gs_test` 的离线 KV Decoder `26300` 端口）正在占用 8 张卡**：
```bash
# 1) 宿主机全局排查所有 vLLM 进程（注意：必须加 -i 大小写不敏感，因为 worker 进程名是大写 VLLM::）
ps -eo pid,ppid,cmd | grep -iE "vllm|EngineCore" | grep -v grep

# 2) 检查 9090 / 26300 端口监听
ss -ltnp | grep -E ':9090|:26300' || echo "端口空闲"
```
若发现 `gs_test` 里有离线 KV Decoder 在跑，先在宿主机停掉 `gs_test` 里的推理进程（或直接 `docker stop gs_test`）：
```bash
docker exec gs_test bash -c '
  pids=$(ps -eo pid,args | grep -iE "vllm|EngineCore" | grep -v grep | grep -v "bash -c" | awk "{print \$1}")
  [ -n "$pids" ] && kill -9 $pids
'
# 若连 Mooncake 也一起停掉释放内存：
# docker stop gs_test
```

### 1.3 启动并检查 `test_glm` 容器
```bash
# 查看容器状态
docker ps -a --filter "name=^/test_glm$"

# 若状态为 Exited，重新拉起
docker start test_glm

# 进入容器
docker exec -it test_glm bash
```

进入容器后确认 8 张 TTCU 卡正常可见：
```bash
ls /dev | grep -c ttcu                                                   # 期望输出 9（8 卡 + ttcuctl）
python3 -c "import torch, torch_ttcu; print(torch.ttcu.device_count())"  # 期望输出 8
```

### 1.4 清理 `test_glm` 内残留的 vLLM 进程
> **⚠️ 运维大坑**：vLLM V1 的子进程名是大写 `VLLM::Worker_DP*` / `VLLM::EngineCore_DP*` / `VLLM::DPCoordinator`。用 `pgrep -f "[v]llm"` 会漏杀大写进程导致显存被僵尸进程占死、重启 OOM！**必须使用大小写不敏感清理命令**：

```bash
# 在 test_glm 容器内执行
pids=$(ps -eo pid,args | grep -iE "vllm|EngineCore|server_glm|prod_b1|route_b" | grep -v grep | grep -v "bash -c" | awk '{print $1}')
if [ -n "$pids" ]; then
  echo "Stopping PIDs: $pids"
  kill -15 $pids 2>/dev/null || true
  sleep 5
  pids2=$(ps -eo pid,args | grep -iE "vllm|EngineCore|server_glm|prod_b1|route_b" | grep -v grep | grep -v "bash -c" | awk '{print $1}')
  [ -n "$pids2" ] && kill -9 $pids2 2>/dev/null || true
fi
# 验证已清空
ps -eo pid,args | grep -iE "vllm|EngineCore" | grep -v grep || echo "已全部清理干净"
```

---

## 二、选择并启动 GLM-5.3 推理服务（3 套已验证方案）

以下 3 套方案均在 `test_glm` 上完整实测通过，均监听 `0.0.0.0:9090`，按你的目标场景任选其一即可：

| 方案 | 脚本路径（容器内） | 核心参数 | 单卡 KV 容量 | 适用场景 |
|---|---|---|---|---|
| **方案 1：B1 Pure-P（生产推荐 P 节点）** | `/tmp/prod_b1_pure_p.sh` | `DP=8+EP=8`, `deepep_high_throughput`, `mbt=4096`, **无 MTP**, `gpu_mem=0.94`, `max_len=262144` | **16.83 GiB** (`378.9K tok/卡`) | **PD 分离 P 节点**、长上下文 Prefill 吞吐压测（Pure-P SLA 吞吐为官方基线 `3.67×`）；**⚠️ 不可作 Pure-D** |
| **方案 2：官方基线 Route A（推荐严格 SLA D 节点）** | `/data/andrew.geng/server_glm.sh` | `DP=8+EP=8`, `deepep_low_latency`, `mbt=192`, `MTP=5`, `FULL_AND_PIECEWISE`, `gpu_mem=0.96`, `max_len=320000` | **14.70 GiB** (`326.0K tok/卡`) | **官方默认配置**、`TPOT≤30ms` 严格 SLA Decode 节点（`1,363 tok/s`）与通用日常问答 |
| **方案 3：B3 Final（高并发 Decode / 混跑极限）** | `/tmp/route_b3_final_ll_mbt384_mtp3.sh` | `DP=8+EP=8`, `deepep_low_latency`, `mbt=384`, `MTP=3`, `FULL_DECODE_ONLY`（67 个步长 4 捕获图）, `gpu_mem=0.955`, `max_len=102400` | **7.36 GiB** (`163.3K tok/卡`) | **高并发 Decode（C≥64，峰值 `4,066 tok/s`，+35.9%）**及 **单机混跑**（TTFT 降 80%） |

### 2.1 一键后台常驻启动（推荐用 `setsid`，退出 SSH 不会掉）

**▶ 启动方案 1（生产推荐 B1 Pure-P）**：
```bash
# 容器内执行
setsid bash /tmp/prod_b1_pure_p.sh > /tmp/prod_b1_pure_p.log 2>&1 < /dev/null &
```

**▶ 启动方案 2（官方原版 `server_glm.sh`，不改动原文件）**：
```bash
# 容器内执行（注意原脚本内 VLLM_GCU_RANK_LOG_PATH=<RUN_DIR>/server，建议在 /data/andrew.geng 下直接跑）
cd /data/andrew.geng
setsid bash /data/andrew.geng/server_glm.sh > /tmp/server_glm.log 2>&1 < /dev/null &
```

**▶ 启动方案 3（高并发 Decode / 混跑 B3 Final）**：
```bash
# 容器内执行
setsid bash /tmp/route_b3_final_ll_mbt384_mtp3.sh > /tmp/route_b3_final.log 2>&1 < /dev/null &
```

> 也可以直接从**宿主机**一条命令远程拉起（无需交互进容器），例如启动方案 1：
> ```bash
> docker exec test_glm bash -c 'setsid bash /tmp/prod_b1_pure_p.sh > /tmp/prod_b1_pure_p.log 2>&1 < /dev/null &'
> ```

---

## 三、等待就绪与冒烟验证

### 3.1 观察启动日志（加载权重 + 初始化约需 3–5 分钟）
```bash
# 跟踪日志（按需替换为对应日志文件名）
tail -f /tmp/prod_b1_pure_p.log

# 快速检索关键就绪信息（模型显存、单卡 KV 容量、启动完成）
grep -aE "Model loading took|Available KV cache memory|GPU KV cache size|Application startup complete|ERROR|OutOfMemory" /tmp/prod_b1_pure_p.log | tail -20
```
以方案 1（B1 Pure-P）为例，正常就绪会看到：
- `Model loading took 106.25 GiB`
- `Available KV cache memory: 16.83 GiB`
- `GPU KV cache size: 378,880 tokens`（或 `378,944 tokens`）
- `Application startup complete.`

### 3.2 健康检查（返回 `200` 即就绪）
```bash
curl -s -o /dev/null -w "HTTP %{http_code}\n" http://127.0.0.1:9090/health
```

### 3.3 推理冒烟测试（宿主机、容器内或集群内其他节点均可执行）
```bash
curl -s http://10.157.64.51:9090/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "/data/models/glm-5.3",
    "messages": [
      {"role": "user", "content": "请直接回答：17 * 23 等于多少？"}
    ],
    "max_tokens": 128,
    "temperature": 0
  }'
```
预期返回包含 `391` 且 `usage` 中带有 `prompt_tokens`、`completion_tokens`、`prompt_tokens_details`。

### 3.4 查看 Prometheus 指标（核查前缀缓存与 KV 水位）
```bash
curl -s http://127.0.0.1:9090/metrics | grep -E "^vllm:(prefix_cache_hits|prefix_cache_queries|kv_cache_usage_perc|num_preemptions)"
```

---

## 四、脚本完整备份（若 `/tmp` 丢失可一键重建）

`/data/andrew.geng/server_glm.sh` 位于持久化盘 `/data`，重启/重建容器都不会丢；`/tmp/prod_b1_pure_p.sh` 与 `/tmp/route_b3_final_ll_mbt384_mtp3.sh` 位于容器可写层，如遇清理可直接复制下面命令重新生成：

### 4.1 重建 `/tmp/prod_b1_pure_p.sh`（B1 Pure-P）
```bash
cat << 'EOF' > /tmp/prod_b1_pure_p.sh
#!/usr/bin/env bash
export VLLM_GCU_ENABLE_PARALLEL_COMPUTE=1
export VLLM_GCU_DEEPSEEK_FUSION=1
export VLLM_GCU_ENABLE_SEQUENCE_PARALLEL=1
export TORCH_ECCL_ASYNC_ERROR_HANDLING=0
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export VLLM_ENGINE_READY_TIMEOUT_S=3600
export VLLM_GCU_RANK_LOG_PATH=/tmp/prod_b1_pure_p_rank_logs
mkdir -p "$VLLM_GCU_RANK_LOG_PATH"
export VLLM_USE_V1=1
export PYTORCH_EFML_BASED_GCU_CHECK=1
export PYTORCH_TTCU_ALLOC_CONF=expandable_segments:True
export TORCHGCU_INDUCTOR_ENABLE=0
export TORCH_ECCL_AVOID_RECORD_STREAMS=1
export TOPS_STREAM_SCHEDULE_CREDIT=4
export VLLM_MOE_DP_CHUNK_SIZE=256
export VLLM_GCU_DEEPEP_USE_FP8_DISPATCH=1
export VLLM_GCU_MAX_CHUNKED_PREFILL_WORKSPACE=1
export VLLM_USE_DEEP_GEMM_E8M0=0
export VLLM_DEEP_GEMM_WARMUP=skip
export VLLM_SHARED_EXPERTS_STREAM_TOKEN_THRESHOLD=-1
export TRITON_GCU_COMPILE_TIME=1

vllm serve /data/models/glm-5.3 \
  --host 0.0.0.0 \
  --port 9090 \
  --data-parallel-size 8 \
  --gpu-memory-utilization 0.94 \
  --max-model-len 262144 \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8 \
  --trust-remote-code \
  --enable-expert-parallel \
  --tool-call-parser glm47 \
  --reasoning-parser glm45 \
  --enable-auto-tool-choice \
  --additional_config '{"async_scheduling":true,"disable_dp_sampler":true,"set_cpu_affinity":true}' \
  --max-num-seqs 64 \
  --block-size 64 \
  --max-num-batched-tokens 4096 \
  --api-server-count 1 \
  --enable-prompt-tokens-details \
  --enable-prefix-caching \
  --all2all-backend deepep_high_throughput
EOF
chmod +x /tmp/prod_b1_pure_p.sh
```

### 4.2 重建 `/tmp/route_b3_final_ll_mbt384_mtp3.sh`（B3 Final）
```bash
cat << 'EOF' > /tmp/route_b3_final_ll_mbt384_mtp3.sh
#!/usr/bin/env bash
export VLLM_GCU_ENABLE_PARALLEL_COMPUTE=1
export VLLM_GCU_DEEPSEEK_FUSION=1
export VLLM_GCU_ENABLE_SEQUENCE_PARALLEL=1
export TORCH_ECCL_ASYNC_ERROR_HANDLING=0
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export VLLM_ENGINE_READY_TIMEOUT_S=3600
export VLLM_GCU_RANK_LOG_PATH=/tmp/route_b3_final_rank_logs
mkdir -p "$VLLM_GCU_RANK_LOG_PATH"
export VLLM_USE_V1=1
export PYTORCH_EFML_BASED_GCU_CHECK=1
export PYTORCH_TTCU_ALLOC_CONF=expandable_segments:True
export TORCHGCU_INDUCTOR_ENABLE=0
export TORCH_ECCL_AVOID_RECORD_STREAMS=1
export TOPS_STREAM_SCHEDULE_CREDIT=4
export VLLM_MOE_DP_CHUNK_SIZE=256
export VLLM_GCU_DEEPEP_USE_FP8_DISPATCH=1
export VLLM_GCU_MAX_CHUNKED_PREFILL_WORKSPACE=1
export VLLM_USE_DEEP_GEMM_E8M0=0
export VLLM_DEEP_GEMM_WARMUP=skip
export VLLM_SHARED_EXPERTS_STREAM_TOKEN_THRESHOLD=-1
export TRITON_GCU_COMPILE_TIME=1

vllm serve /data/models/glm-5.3 \
  --host 0.0.0.0 \
  --port 9090 \
  --data-parallel-size 8 \
  --gpu-memory-utilization 0.955 \
  --max-model-len 102400 \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8 \
  --trust-remote-code \
  --enable-expert-parallel \
  --tool-call-parser glm47 \
  --reasoning-parser glm45 \
  --enable-auto-tool-choice \
  --speculative-config '{"method":"mtp","num_speculative_tokens":3}' \
  --compilation_config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,3,4,8,12,16,20,24,28,32,36,40,44,48,52,56,60,64,68,72,76,80,84,88,92,96,100,104,108,112,116,120,124,128,132,136,140,144,148,152,156,160,164,168,172,176,180,184,188,192,196,200,204,208,212,216,220,224,228,232,236,240,244,248,252,256]}' \
  --additional_config '{"async_scheduling":true,"disable_dp_sampler":true,"set_cpu_affinity":true}' \
  --max-num-seqs 64 \
  --block-size 64 \
  --max-num-batched-tokens 384 \
  --api-server-count 1 \
  --enable-prompt-tokens-details \
  --enable-prefix-caching \
  --all2all-backend deepep_low_latency
EOF
chmod +x /tmp/route_b3_final_ll_mbt384_mtp3.sh
```

---

## 五、常见问题与排障速查

| 现象 | 原因 | 解决方法 |
|---|---|---|
| 启动时 OOM 或端口 `9090` 被占 | 上一次的大写 `VLLM::Worker_DP*` 残留，或 `gs_test` 正在占卡 | 用 §1.2 与 §1.4 的**大小写不敏感**清理命令彻底杀净后再起 |
| 宿主机重启后 `test_glm` 未自启 | 容器 `RestartPolicy=no` | 宿主机执行 `docker start test_glm`，再按 §二 拉起服务 |
| `torch.ttcu.device_count()` 返回 `0` | 宿主机驱动未加载或容器未映射 `/dev/ttcu*` | 检查 `ls /dev/ttcu*`，若容器内缺失需重建容器并挂载设备节点 |
| 根分区 `/` 告警（当前已 99%，仅剩 ~9.8 GiB） | 日志或临时文件写满系统盘 | 定期清理 `/tmp/*.log` 及 `/tmp/*_rank_logs`，大文件一律放 `/data`（剩余 3.3 TiB） |
| 方案 1 跑长生成（Pure-D）极慢（~35 tok/s） | `deepep_high_throughput` 自动禁用 CUDA Graph，仅适用于 P 节点 | 若要跑 Decode/混跑，请改用方案 2（`server_glm.sh`）或方案 3（`route_b3_final`） |
