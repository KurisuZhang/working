# 8× Tesla T4 部署 Qwen3.8-27B-FP8 指南

本手册提供一套在单机 **8× NVIDIA Tesla T4**（Ubuntu 24.04 LTS）服务器上离线部署与运维 **Qwen3.8-27B-FP8** 推理服务的标准化 SOP，覆盖从裸机环境搭建、模型下载校验、单容器并行部署到日常监控排障的完整闭环。

---

## 1. 为什么采用 `FP8 + TP4 × DP2`

- **硬件特性**：Tesla T4（Turing `SM75`，每卡 `15 GiB` 显存，70W 被动散热）**无 NVLink**、**无原生 BF16 Tensor Core**。典型双路 8 卡服务器中，`GPU 0–3` 位于 NUMA 0（组内 `PIX`），`GPU 4–7` 位于 NUMA 1（组内 `PIX`），跨组为 `SYS` 互联。
- **架构选择**：
  - `Qwen/Qwen3.8-27B-FP8` 权重约 `29 GB`，单副本使用 **TP4** 即可在 4 张 T4 上留出充足 KV Cache 余量；
  - 推理时显式指定 `--dtype half`（FP16 计算路径）适配 T4；
  - 单容器启用 vLLM 原生 **DP2**（`TP4 × DP2`），两组 TP4 副本分别落在两个独立 NUMA/PIX 域内，**避免跨 NUMA 通信瓶颈、免 Nginx 代理、并发吞吐翻倍**。

```mermaid
flowchart LR
    Client["业务客户端<br/>Bearer VLLM_API_KEY"] --> API["vLLM 容器 qwen38-fp8-dp2<br/>0.0.0.0:8000（内置 DP2 路由）"]
    API --> DP0["DP 副本 0（TP=4）<br/>NUMA 0 / PIX 域：GPU 0–3"]
    API --> DP1["DP 副本 1（TP=4）<br/>NUMA 1 / PIX 域：GPU 4–7"]
```

---

## 2. 已验证生产基线

| 类别 | 推荐/锁定配置 |
|---|---|
| 操作系统 | Ubuntu 24.04 LTS (`noble`，x86_64，Secure Boot 关闭) |
| 数据存储 | NVMe 持久化挂载 `/data`（ext4 或 XFS `ftype=1`），承载模型、缓存与容器镜像 |
| NVIDIA 驱动 | `595.91.07` Open 计算内核模块（无需宿主机安装完整 CUDA Toolkit） |
| 容器运行时 | Ubuntu `docker.io` + `containerd`（存储均迁至 `/data`）+ `nvidia-container-toolkit` |
| 推理镜像（锁定 digest） | `m.daocloud.io/docker.io/vllm/vllm-openai@sha256:befccf0e7e4089aa23926bb6f887a85c0d46c2a99e6de5c5ffdf5cb7957c5b34`（vLLM `0.32.0` / PyTorch `2.13.0+cu130` / NCCL `2.29.7`） |
| 模型与版本 | ModelScope `Qwen/Qwen3.8-27B-FP8`（已验证 revision：`416b6c4c4ff599f76304db98ae7b5518973df13c`，约 `29 GB`） |
| 服务默认参数 | `TP=4, DP=2`、`--dtype half`、`MAX_MODEL_LEN=32768`、`MAX_NUM_SEQS=16`、`MAX_NUM_BATCHED_TOKENS=8096`、`GPU_MEMORY_UTILIZATION=0.92` |
| 启用能力与安全 | Prefix Cache、Chunked Prefill、多模态（图/视频）、Tool Calling（`qwen3_coder`）、默认关闭 thinking、`VLLM_API_KEY` Bearer 鉴权、全离线运行、断电自动恢复 |

---

## 3. 文档导航（按实施顺序）

| 序号 | 文档 | 适用阶段与核心内容 |
|---|---|---|
| 01 | [01-环境搭建.md](01-环境搭建.md) | 硬件与时钟预检、`/data` 挂载与防误格式化、NVIDIA Open 驱动、Docker/containerd 迁至 `/data`、自启加固、vLLM 镜像拉取与八卡预检 |
| 02 | [02-模型下载与校验.md](02-模型下载与校验.md) | 首台 ModelScope 在线下载、多台扩容内网 `rsync` 秒级同步、权重结构完整性校验 |
| 03 | [03-服务部署与验收.md](03-服务部署与验收.md) | API 密钥生成、`TP4 × DP2` 服务启动、9+1 项端到端验收、交互式压测与调参速查 |
| 04 | [04-日常运维与排障.md](04-日常运维与排障.md) | 1 分钟巡检、日志/GPU/metrics 监控、启停重建、密钥轮换、断电自启链路与常见故障速查 |

---

## 4. 配套脚本一览（`scripts/`）

| 脚本 | 用途 |
|---|---|
| [scripts/qwen_api.env.example](scripts/qwen_api.env.example) | `VLLM_API_KEY` 密钥模板（复制为 `scripts/qwen_api.env` 后由启动/验收/压测脚本统一读取） |
| [scripts/vllm_preflight.py](scripts/vllm_preflight.py) | 在锁定 vLLM 镜像中验证 8 卡 SM75 FP16 运算、NCCL 与 `Qwen3_5ForConditionalGeneration` 注册 |
| [scripts/check_weights.py](scripts/check_weights.py) | 零显存校验 FP8 safetensors 分片索引、头部边界与张量精度分布 |
| [scripts/start.sh](scripts/start.sh) | 生产容器启动脚本（`TP4 × DP2`，集中配置区支持变量覆盖，自动读取 `qwen_api.env`） |
| [scripts/accept_qwen38.py](scripts/accept_qwen38.py) | 端到端接口功能验收（鉴权、中文、算术、多轮、流式、Tool Call、异常模型名 + 可选 `--multimodal`） |
| [scripts/bench.sh](scripts/bench.sh) | 交互式 `vllm bench serve` 性能压测脚本（客户端无 GPU 透传，自动校验成功率） |
| [scripts/watch_metrics.py](scripts/watch_metrics.py) | 终端实时查看各 DP 引擎运行/排队数、KV 占用率与吞吐增量 |
