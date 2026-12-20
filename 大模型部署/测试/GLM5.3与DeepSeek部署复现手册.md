# 燧原服务器 GLM-5.3 与 DeepSeek 部署复现手册

> **配套速查**：日常看卡、选卡、容器透传、PyTorch/vLLM 环境变量与排错工具请随时对照 [NVIDIA-to-燧原命令对照卡.md](file:///Users/lin/Desktop/燧原/NVIDIA-to-燧原命令对照卡.md)。  
> **参考来源**：[异构集群GLM5.3测试复现.pdf](file:///Users/lin/Desktop/燧原/异构集群GLM5.3测试复现.pdf) + `10.157.64.51` 实机只读核验结果（核验日期：2026-12-20）。

---

## 1. 服务器现状与动手前必看（实机核验清单）

### 1.1 登录方式（已脱敏）

```bash
# 方式 1：两跳登录（先登跳板机，再 ssh 目标机）
sshyd
ssh root@10.157.64.51   # 输入服务器密码 <ROOT_PASSWORD>

# 方式 2：本地一步直连（利用 ProxyJump / ProxyCommand）
ssh -o 'ProxyCommand=ssh -i ~/.ssh/bastion_ed251030 -o IdentitiesOnly=yes -o PreferredAuthentications=publickey -o ControlMaster=no -o ControlPath=none -p 8224 -W %h:%p nd@211.143.159.218' root@10.157.64.51
```

### 1.2 硬件与存储资产

| 项目 | 实机核验信息 |
| :--- | :--- |
| 主机名 / 管理 IP | `JQ-CSSG-1-8-22u-92` / `10.157.64.51`（`bond0`） |
| 操作系统 | Ubuntu 22.04.5 LTS |
| CPU / 内存 | 2 × Hygon C86-4G（256 线程，8 NUMA）/ 1.5 TiB RAM |
| 加速卡 | **8 × 燧原 L600 / TokenForce Lanai L460**（PCI `2146:0c12`，单卡 147,456 MiB ≈ 144 GiB HBM，合计 ~1.15 TB HBM） |
| 高速网卡 | 8 × 双口 Mellanox ConnectX-7 + 1 × ConnectX-4 Lx |
| 磁盘空间 | **`/` 根分区 879 GB 已用 815 GB（98%，仅剩 19 GB，高危！）**<br>**`/data` NVMe 7.0 TB 剩余 3.3 TB**（所有日志、输出、临时目录一律写到 `/data`！） |

### 1.3 磁盘上已就绪的模型与镜像

**本地模型权重（`/data/models/`）**：

| 目录 | 大小 | 架构 (`architectures`) | 与本机现役 `vllm_ttcu_030` 兼容状态 |
| :--- | ---: | :--- | :--- |
| `/data/models/glm-5.3` | 704 GB | `GlmMoeDsaForCausalLM` (FP8) | **原生支持**（已注册 `TTCUGlmMoeDsaForCausalLM` + `TTCUDeepSeekMTP`，主推） |
| `/data/models/DeepSeek-V4.1-Flash-1017` | 951 GB | `DeepseekV41ForCausalLM` (FP8+FP4 MoE) | **暂缺 TTCU 插件注册**（见第 5.1 节详细核验） |
| `/data/models/deepseek-v4-flash` | 306 GB | `DeepseekV4ForCausalLM` (FP8) | **原生支持**（已注册 `TTCUDeepseekV4ForCausalLM`，机上已有 8 卡实测数据） |
| `/data/models/glm-5.2-fp8` | 818 GB | GLM-5.2 FP8 | 支持（`DeepseekV32MTPModel` 已映射至 `TTCUDeepSeekMTP`） |

**本地 Docker 镜像与软件栈匹配关系**：

| 镜像名 | 大小 | 内部软件栈 | 匹配宿主机驱动 | 用途 |
| :--- | ---: | :--- | :--- | :--- |
| **`vllm_ttcu_030:20261130-fixed`** | 53.5 GB | vLLM `0.30.0` + `vllm-ttcu 0.30.0+4.1.20261113` + `torch_ttcu 2.13.0` + `deep_ep` + `lmcache` + `turboprof` | **TokenForce TTCU `4.1.11`**（**本机现役**） | **单机 8 卡起服 / TTCU 推理首选** |
| `yidian_vllm_026_l600:v2` | 214 GB | vLLM `0.26.0` + `vllm-gcu` + `torch_gcu 2.11.0` + `efsmi` + `topsprof` + `nixl` | Enflame GCU `1.10.35`（老栈） | 厂商 PDF 异构 PD 分离原版 Decode 镜像（注意与现役 TTCU 驱动不兼容！） |
| `sglang_client:v1` | 114 GB | `sglang.bench_serving` 压测客户端 | CPU 客户端即可（无需 GPU） | 复现 PDF 第 4 节性能压测 |

### 1.4 动手前必须了解的 3 个关键发现

1. **驱动当前未加载（内核错配）**：机器在 2026-12-20 20:18 重启进了 **`5.15.0-191-generic`** 内核，但 `tokenforce.ko`（4.1.11）只安装在 **`5.15.0-152-generic`** 下。因此必须先执行第 2 节切回默认内核，才能看到 8 张卡。
2. **两代栈不混用**：本机在 2026-12-07 升级到了 **TokenForce TTCU 4.1.11**（`/dev/ttcu0..7` + `tfsmi`），直接套用厂商 PDF 里的旧镜像 `yidian_vllm_026_l600:v2` 会报 `open gcuctl failed`。本机起服请用 **`vllm_ttcu_030:20261130-fixed`**。
3. **绝对不要把日志和缓存写进 `/`**：根分区仅剩 19 GB，启动模型或跑评测前务必把日志目录、评测输出目录放在 `/data` 下。

---

## 2. 第 0 步：恢复 TokenForce 驱动（切回 `5.15.0-152-generic` 内核）

> **为什么需要这一步？**  
> 实机检查显示 `/lib/modules/5.15.0-152-generic/extra/tokenforce.ko`（`version: 4.1.11`，`vermagic: 5.15.0-152-generic`）和 Mellanox OFED 驱动在 `5.15.0-152-generic` 下全部完好，且 `/etc/default/grub` 与 `/boot/grub/grub.cfg` 的默认启动项本来就是：  
> `Advanced options for Ubuntu>Ubuntu, with Linux 5.15.0-152-generic`  
> 只是上一次重启临时进入了 `5.15.0-191-generic`。

### 2.1 重启前安全确认（宿主机执行）

```bash
# 1. 确认当前内核与 GRUB 默认启动项
uname -r
grep -n "set default=" /boot/grub/grub.cfg | head -n 5
grub-editenv list

# 2. 确认没有其他同事正在跑计算任务或容器
who
docker ps
```

> 期望看到 `set default="Advanced options for Ubuntu>Ubuntu, with Linux 5.15.0-152-generic"` 且没有需要保护的运行中任务。  
> **不建议**留在 `5.15.0-191-generic` 上用 `/data/ningde/TokenTurbo_4.1.20261130_deb_amd64.run` 强行重装驱动：一是根分区仅剩 19 GB 容易撑爆，二是 `dkms status` 显示 Mellanox OFED 模块在 `5.15.0-191-generic` 上也存在 diff 告警。

### 2.2 执行重启并验收驱动恢复

```bash
# 重启切回 GRUB 默认的 5.15.0-152-generic 内核（约等待 2~3 分钟后重新 SSH）
reboot
```

重新登录 `root@10.157.64.51` 后，逐条验收：

```bash
# 1. 内核必须为 5.15.0-152-generic
uname -r

# 2. tokenforce 内核模块应已自动加载（已配置在 /etc/modules）
lsmod | grep tokenforce
# 若未自动加载可手动执行：modprobe tokenforce

# 3. 确认出现 9 个设备节点（ttcuctl + ttcu0..ttcu7）
ls -l /dev/ttcu*
ls /dev | grep -c ttcu   # 期望输出 9

# 4. tfsmi 正常列出 8 张 Lanai L460 / L600，单卡 HBM 约 147,456 MiB
tfsmi
```

---

## 3. 主线方案 A：单机 8 卡启动 GLM-5.3（PD 合设，推荐首次上手）

当你只有这台 `10.157.64.51`（或想先单机跑通 OpenAI API 再联调异构集群）时，使用本机现役镜像 `vllm_ttcu_030:20261130-fixed` 直接单机 8 卡拉起 `/data/models/glm-5.3`（704 GB FP8，8 卡合计 ~1.15 TB HBM 绰绰有余）。

### 3.1 创建独立 TTCU 容器（显式映射全部 9 个设备节点）

```bash
# 准备个人工作目录（放在 /data，绝不占用 / 根分区）
mkdir -p /data/my_glm53/logs

# 创建容器（切勿删除机上已有的历史容器；务必显式透传 /dev/ttcuctl 和 /dev/ttcu0..7）
docker run -itd --name glm53_ttcu_run \
  --privileged \
  --network host \
  --ipc host \
  --shm-size 100g \
  --device=/dev/ttcuctl \
  --device=/dev/ttcu0 --device=/dev/ttcu1 --device=/dev/ttcu2 --device=/dev/ttcu3 \
  --device=/dev/ttcu4 --device=/dev/ttcu5 --device=/dev/ttcu6 --device=/dev/ttcu7 \
  -v /data:/data \
  -v /home:/home \
  -v /sys:/sys \
  -e TURBO_VISIBLE_DEVICES=0,1,2,3,4,5,6,7 \
  vllm_ttcu_030:20261130-fixed bash
```

进入容器并先做 **30 秒硬件可见性自检**：

```bash
docker exec -it glm53_ttcu_run bash

# 容器内执行：
ls /dev | grep -c ttcu                                                      # 期望输出: 9
python3 -c "import torch, torch_ttcu; print(torch.ttcu.device_count())"     # 期望输出: 8
vllm --version                                                              # 期望输出: 0.30.0
```

> 若 `torch.ttcu.device_count()` 返回 `0`，不要继续起服，请回到第 2 节确认宿主机驱动与 `--device=/dev/ttcu*` 挂载。

### 3.2 启动 GLM-5.3 服务（两种并行模式按需二选一）

#### 配置 A1：TP=8 模式（推荐首次启动 / 通用对话与低时延验证，最稳妥）

本机在 `vllm_ttcu_030:20261130-fixed` 上实测 TP=8 加载 GLM-5.3（141 个 safetensors 分片）约 **405 秒（~6.8 分钟）**。

在容器内写入启动脚本 `/data/my_glm53/start_glm53_tp8.sh`：

```bash
cat <<'EOF' > /data/my_glm53/start_glm53_tp8.sh
#!/bin/bash
set -euo pipefail

# 1. 清理残留进程与编译缓存
for pid in $(ps -eo pid,args | grep -E "VLLM::|vllm serve|multiproc_executor" | grep -v grep | awk '{print $1}'); do
  kill -9 "$pid" 2>/dev/null || true
done
pkill -9 -f "[r]esource_tracker" 2>/dev/null || true
rm -rf /root/.cache/vllm/torch_compile_cache/*
sleep 2

# 2. TTCU 与离线环境变量
export TURBO_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
unset TOPS_VISIBLE_DEVICES
export TTCU_AUTOPATCH=1
export VLLM_ENABLE_V1_MULTIPROCESSING=1
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export VLLM_ENGINE_READY_TIMEOUT_S=7200
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1

PORT="${PORT:-8000}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
LOG_DIR="/data/my_glm53/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="${LOG_DIR}/glm53_tp8_$(date +%Y%m%d_%H%M%S).log"

CUDAGRAPH_SIZES='1,2,3,4,5,6,7,8,12,16,20,24,28,32,36,40,44,48,52,56,60,64'

nohup vllm serve /data/models/glm-5.3/ \
  --host 0.0.0.0 \
  --port "${PORT}" \
  --served-model-name /data/models/glm-5.3/ \
  --tensor-parallel-size 8 \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8_ds_mla \
  --block-size 256 \
  --max-model-len "${MAX_MODEL_LEN}" \
  --gpu-memory-utilization 0.88 \
  --max-num-seqs 64 \
  --max-num-batched-tokens 8192 \
  --trust-remote-code \
  --enable-prefix-caching \
  --reasoning-parser glm45 \
  --tool-call-parser glm47 \
  --enable-auto-tool-choice \
  --compilation-config "{\"cudagraph_mode\":\"FULL_DECODE_ONLY\",\"cudagraph_capture_sizes\":[${CUDAGRAPH_SIZES}]}" \
  > "${LOG_FILE}" 2>&1 &

echo "已后台启动 GLM-5.3 (TP=8), PID=$!, 端口=${PORT}"
echo "查看日志: tail -f ${LOG_FILE}"
EOF
chmod +x /data/my_glm53/start_glm53_tp8.sh
bash /data/my_glm53/start_glm53_tp8.sh
```

> **提示**：`--served-model-name /data/models/glm-5.3/` 特意与本地路径保持一致，这样后面跑 PDF 里的 `sglang.bench_serving` 和 `evalscope` 时无需再改 `--model` 参数。

#### 配置 A2：DP=8 + EP=8 模式（高并发压测 / 80k 长上下文，参考机上 `/data/ycy_glm53_ab/nov19/server_dp8ep8.sh`）

当你要压测中高并发（如 c=8/16/32/64）或 128k–320k 长上下文时，MoE 模型用 **DP=8 + EP=8** 吞吐远高于 TP=8：

```bash
cat <<'EOF' > /data/my_glm53/start_glm53_dp8ep8.sh
#!/bin/bash
set -euo pipefail

for pid in $(ps -eo pid,args | grep -E "VLLM::|vllm serve|multiproc_executor" | grep -v grep | awk '{print $1}'); do
  kill -9 "$pid" 2>/dev/null || true
done
pkill -9 -f "[r]esource_tracker" 2>/dev/null || true
rm -rf /root/.cache/vllm/torch_compile_cache/*
sleep 2

export TURBO_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
unset TOPS_VISIBLE_DEVICES
export TTCU_AUTOPATCH=1
export VLLM_ENABLE_V1_MULTIPROCESSING=1
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export VLLM_ENGINE_READY_TIMEOUT_S=7200
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1

PORT="${PORT:-8000}"
MTP_TOKENS="${MTP_TOKENS:-3}"   # 若遇 DP>1 + MTP indexer 断言异常，改传 MTP_TOKENS=0 关闭投机解码
LOG_DIR="/data/my_glm53/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="${LOG_DIR}/glm53_dp8ep8_$(date +%Y%m%d_%H%M%S).log"

SPEC_ARGS=()
if [ "${MTP_TOKENS}" -gt 0 ]; then
  SPEC_ARGS=(--speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":${MTP_TOKENS}}")
fi

CUDAGRAPH_SIZES='1,2,3,4,5,6,7,8,12,16,20,24,28,32,36,40,44,48,52,56,60,64,72,80,96,104,128'

nohup vllm serve /data/models/glm-5.3/ \
  --host 0.0.0.0 \
  --port "${PORT}" \
  --served-model-name /data/models/glm-5.3/ \
  --tensor-parallel-size 1 \
  --data-parallel-size 8 \
  --enable-expert-parallel \
  --dtype bfloat16 \
  --quantization fp8 \
  --kv-cache-dtype fp8_ds_mla \
  --block-size 256 \
  --max-model-len 131072 \
  --gpu-memory-utilization 0.92 \
  --max-num-seqs 64 \
  --max-num-batched-tokens 4096 \
  --api-server-count 1 \
  --seed 1234 \
  --trust-remote-code \
  --enable-prefix-caching \
  --reasoning-parser glm45 \
  --tool-call-parser glm47 \
  --enable-auto-tool-choice \
  "${SPEC_ARGS[@]}" \
  --compilation-config "{\"cudagraph_mode\":\"FULL_DECODE_ONLY\",\"cudagraph_capture_sizes\":[${CUDAGRAPH_SIZES}]}" \
  --additional-config '{"async_scheduling":true,"disable_dp_sampler":true,"set_cpu_affinity":true}' \
  > "${LOG_FILE}" 2>&1 &

echo "已后台启动 GLM-5.3 (DP=8+EP=8, MTP=${MTP_TOKENS}), PID=$!, 端口=${PORT}"
echo "查看日志: tail -f ${LOG_FILE}"
EOF
chmod +x /data/my_glm53/start_glm53_dp8ep8.sh
```

> **关于 MTP 的重要注意**：
> - 关闭投机解码时，**必须完整省略 `--speculative-config` 参数**（上面脚本在 `MTP_TOKENS=0` 时已自动省略），传 `num_speculative_tokens=0` 会触发 vLLM `ValidationError`。
> - 历史上在部分 DP>1 版本上开启 `MTP_TOKENS=3` 曾触发 indexer 断言，若遇到该报错直接用 `MTP_TOKENS=0 bash /data/my_glm53/start_glm53_dp8ep8.sh` 即可绕过。

### 3.3 观察启动进度（预计 5–8 分钟）

```bash
tail -f /data/my_glm53/logs/glm53_*.log
```

正常启动会依次经过 4 个阶段：
1. 加载 141 个 FP8 safetensors 分片（约 4–7 分钟，期间切勿误判卡死）。
2. 初始化 KV Cache 显存池（打印可用 token 容量，通常在 350k–430k tokens 量级）。
3. 捕获 Decode Graph（约 1 分钟）。
4. 出现 `Application startup complete.` / `Uvicorn running on http://0.0.0.0:8000` 即就绪，转入第 6 节做冒烟与压测。

---

## 4. 主线方案 B：双机异构 PD 分离部署 GLM-5.3（复现厂商 PDF）

厂商发来的 [异构集群GLM5.3测试复现.pdf](file:///Users/lin/Desktop/燧原/异构集群GLM5.3测试复现.pdf) 是一套 **1P1D 双机异构推理架构**（1 台 NVIDIA H200 负责 Prefill + Proxy，1 台燧原 L600 负责 Decode，通过 RoCE/RDMA 经由 NIXL 传递 KV Cache）。该套原始测试脚本在 `10.157.64.51` 的 **`/data/xushengji/glm53_test/`** 目录下已有完整留档。

```mermaid
flowchart LR
    Client["压测/评测客户端<br/>(sglang_client / evalscope)"] -->|"HTTP :8000"| Proxy["Proxy 调度层<br/>(H200 上运行 proxy.py)"]
    Proxy -->|"Prefill 请求 :8001"| Prefill["Prefill 节点 (H200)<br/>vLLM NixlConnector<br/>kv_producer (cuda)"]
    Proxy -->|"Decode 请求 :8002"| Decode["Decode 节点 (燧原 L600)<br/>vLLM NixlConnector<br/>kv_consumer (gcu/ttcu)"]
    Prefill -.->|"RoCE / RDMA (UCX + NIXL)<br/>KV Cache 直传"| Decode
```

### 4.1 关键版本兼容预警（动手前必核对！）

目前 `10.157.64.51` 上存在**两套不同代际的 PD 分离软件栈**，请先按你的实际目标选对路线：

| 路线 | Decode 端镜像 | KV 传输组件 | 宿主机驱动要求 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| **路线 B1：严格复现厂商 PDF（1P1D 在线 NIXL）** | `yidian_vllm_026_l600:v2`（老栈 GCU）或厂商新版含 `nixl` 的 TTCU 镜像 | `NixlConnector` + UCX RoCE | `yidian_vllm_026_l600:v2` **要求老栈 GCU 驱动 `enflame.ko 1.10.35`**；若保持本机现役 **TTCU `4.1.11`**，需向厂商获取内置 `nixl` 的 TTCU 镜像（实机核验当前 `vllm_ttcu_030:20261130-fixed` 未预装 `nixl`） | 与 H200 组成在线 1P1D 异构集群 |
| **路线 B2：本机现役 TTCU 4.1.11 离线 KV + Mooncake Decode** | `vllm_ttcu_030:20261130-fixed` + `/data/ningde/pd_offline.tar.gz` | `LMCacheTtcuConnectorV1Dynamic` + Mooncake | **本机现役 TTCU `4.1.11` 直接可用**（已在 `gs_test` 容器跑通） | 单机复现 D 端解耦拉取 KV Cache 验证 |

---

### 4.2 路线 B1：完整复现厂商 PDF（H200 Prefill + L600 Decode）

> 下方变量请替换为你实际的 RoCE/内网 IP：
> - `<H200_IP>`：PDF 示例为 `10.252.128.211`
> - `<L600_IP>`：PDF 示例为 `10.252.128.198`（单机测试时需确认为 H200 可达的 RoCE 网段 IP，而非仅管理口 IP）

#### 步骤 1：在 H200 与 L600 上分别创建容器

**在 H200 节点上（创建 vLLM 与 sglang 压测容器）**：

```bash
# H200 启动 vLLM 容器（Prefill + Proxy）
docker stop glm53_test 2>/dev/null || true
docker rm glm53_test 2>/dev/null || true
docker run -itd --name glm53_test \
  -v /home:/home -v /data:/data -v /data1:/data1 -v /data2:/data2 \
  -v /root/.ssh:/root/.ssh/ -v /sys:/sys \
  --ipc host --network host --privileged --shm-size 100g \
  --device nvidia.com/gpu=all \
  -e NVIDIA_VISIBLE_DEVICES=all \
  -e NVIDIA_DRIVER_CAPABILITIES=compute,utility \
  yidian_vllm_026_h200:v2 bash

# H200 启动 sglang 压测客户端容器
docker stop sglang_test 2>/dev/null || true
docker rm sglang_test 2>/dev/null || true
docker run -itd --name sglang_test \
  -v /home:/home -v /data:/data -v /data1:/data1 -v /data2:/data2 \
  -v /root/.ssh:/root/.ssh/ -v /sys:/sys \
  --ipc host --network host --privileged --shm-size 100g \
  sglang_client:v1 bash
```

**在燧原 L600 节点上（创建 Decode 容器）**：

```bash
# 注意：使用 yidian_vllm_026_l600:v2 时宿主机需为对应 GCU 1.10.35 驱动；
# 若已拿到含 nixl 的 TTCU 镜像，请替换镜像名并按第 3.1 节显式追加 --device=/dev/ttcu* 参数。
docker run -itd --name glm53_pd_decode \
  -v /home:/home -v /data:/data -v /root/.ssh:/root/.ssh/ -v /sys:/sys \
  --ipc host --network host --privileged --shm-size 100g \
  yidian_vllm_026_l600:v2 bash
```

#### 步骤 2：核对两端 RoCE / RDMA 网卡名（防卡死必查！）

根据本机 `/data/taoken/prefill/pd_env.sh` 实测踩坑记录，**容器重启后 `mlx5_*` 编号可能变化**，切勿盲抄脚本里的 `UCX_NET_DEVICES`！两端容器内先跑：

```bash
rdma link                  # 查看实际状态为 ACTIVE 的 mlx5 设备及对应端口（:1）
ibv_devinfo -l             # 列出可用 HCA 列表
```

确认无误后再设置 `UCX_NET_DEVICES`（例如本机 8 张 CX-7 常见为 `mlx5_0:1,mlx5_1:1,mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_7:1,mlx5_8:1,mlx5_9:1`，H200 常见为 `mlx5_0:1,...,mlx5_7:1`）。

#### 步骤 3：在 H200 的 `glm53_test` 容器内启动 Prefill（`:8001`）

（源自本机留档 `/data/xushengji/glm53_test/prefill/prefill.sh`）

```bash
export VLLM_NIXL_SIDE_CHANNEL_HOST=<H200_IP>
export UCX_NET_DEVICES=mlx5_0:1,mlx5_1:1,mlx5_2:1,mlx5_3:1,mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_7:1
export UCX_TLS=rc_mlx5,ud_mlx5
export UCX_IB_TRAFFIC_CLASS=162
export VLLM_DEEP_GEMM_WARMUP=skip
export VLLM_DBO_COMM_SMS=64
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

nohup vllm serve /data/models/glm-5.3/ \
  --host 0.0.0.0 \
  --port 8001 \
  --tensor-parallel-size 1 \
  --data-parallel-size 8 \
  --enable-expert-parallel \
  --compilation-config '{"cudagraph_mode": "NONE"}' \
  --kv-cache-dtype fp8_ds_mla \
  --quantization fp8 \
  --max-model-len 131072 \
  --kv-cache-memory 7200000000 \
  --api-server-count 1 \
  --seed 1234 \
  --all2all-backend=deepep_high_throughput \
  --max_num_batched_tokens 4600 \
  --max-num-seqs 2 \
  --trust-remote-code \
  --reasoning-parser glm45 \
  --tool-call-parser glm47 \
  --no-async-scheduling \
  --speculative-config '{"method":"deepseek_mtp","num_speculative_tokens":3}' \
  --moe-backend deep_gemm \
  --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_producer","kv_buffer_device":"cuda"}' \
  > /data/my_glm53/logs/prefill.log 2>&1 &
```

#### 步骤 4：在燧原 L600 容器内启动 Decode（`:8002`）

（源自本机留档 `/data/xushengji/glm53_test/decode/decode.sh`）

```bash
export VLLM_NIXL_SIDE_CHANNEL_HOST=<L600_IP>
export UCX_NET_DEVICES=mlx5_0:1,mlx5_1:1,mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_7:1,mlx5_8:1,mlx5_9:1
export UCX_TLS=rc_mlx5,ud_mlx5
export UCX_IB_TRAFFIC_CLASS=162
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

# 注意：模型路径字符串 /data/models/glm-5.3/ 必须与 Prefill 端完全一致（会参与 NIXL 兼容性哈希）
nohup vllm serve /data/models/glm-5.3/ \
  --host 0.0.0.0 \
  --port 8002 \
  --dtype bfloat16 \
  --tensor-parallel-size 1 \
  --data-parallel-size 8 \
  --enable-expert-parallel \
  --kv-cache-dtype=fp8_ds_mla \
  --quantization fp8 \
  --max-model-len 131072 \
  --api-server-count 1 \
  --max_num_batched_tokens 192 \
  --gpu-memory-utilization 0.9 \
  --max-num-seqs 32 \
  --trust-remote-code \
  --reasoning-parser glm45 \
  --tool-call-parser glm47 \
  --renderer-num-workers 32 \
  --speculative-config '{"method":"deepseek_mtp","num_speculative_tokens":3}' \
  --kv-transfer-config '{"kv_connector":"NixlConnector","kv_role":"kv_consumer","kv_buffer_device":"gcu"}' \
  > /data/my_glm53/logs/decode.log 2>&1 &
```

> 若未来切换为含 `nixl` 的 TTCU 镜像，将 `kv_buffer_device` 按新版要求调整为 `ttcu`（或参考新版镜像说明）。

#### 步骤 5：等待 P 和 D 均就绪后，在 H200 拉起 Proxy（`:8000`）

先用 `curl http://<H200_IP>:8001/health` 与 `curl http://<L600_IP>:8002/health` 确认两端均返回 `200 OK`，然后在 H200 容器内执行（参考 `/data/xushengji/glm53_test/proxy/proxy_pd.sh`）：

```bash
cd /data/glm53_test/proxy   # 本机对应归档在 /data/xushengji/glm53_test/proxy
nohup python3 proxy.py \
  --host 0.0.0.0 --port 8000 \
  --prefiller-hosts <H200_IP> --prefiller-ports 8001 \
  --decoder-hosts <L600_IP> --decoder-ports 8002 \
  --tokenize \
  --tokenizer /data/models/glm-5.3/ \
  --tokenize-workers 16 \
  --first-token-from-prefill \
  --kv-block-size 64 \
  --prefill-max-concurrency 16 \
  > /data/my_glm53/logs/proxy.log 2>&1 &
```

---

### 4.3 路线 B2：本机现役 TTCU 4.1.11 的 Mooncake 离线 KV Decode 验证（机上已实测跑通）

如果你当前只有 `10.157.64.51` 一台机器，又想验证 **TTCU 4.1.11 驱动 + `vllm_ttcu_030` 的外部 KV 消费（Decoder 解耦）能力**，可直接复用机上 12 月 7 日刚跑通的现成目录 `/data/ningde/glm53-mooncake-deploy/`：

1. 在按第 3.1 节建好的 `vllm_ttcu_030:20261130-fixed` 容器内，解压并离线安装依赖：
   ```bash
   tar -xzf /data/ningde/pd_offline.tar.gz -C /root/
   bash /root/pd_offline/install_pd_extra.sh
   ```
2. 一键拉起 Mooncake Master + Metadata Server + 常驻 KV Loader + GLM-5.3 TP=8 Decoder（端口 `26300`）：
   ```bash
   cp -r /data/ningde/glm53-mooncake-deploy /root/deploy
   cd /root/deploy && bash start_all.sh
   bash start_all.sh --check
   ```
3. **本路线 4 个必知踩坑**（来自 `/data/ningde/glm53-mooncake-deploy/README.md`）：
   - `decoder-mooncake.yaml` 的 `extra_config` **必须写 `local_hostname: "127.0.0.1"`**，否则 setup 假成功但所有查询报 `-600`。
   - `mooncake_http_metadata_server` **必须绑 `127.0.0.1`** 且用 `setsid` 启动。
   - 灌数据脚本 `load_keepalive.py` **必须常驻不能退出**，退出后内存段回收会导致 `master_key_count` 归零。
   - 判定命中不能看返回体里的 `cached_tokens`（恒为 0），要看 `grep -a 'LMCache hit' /root/pd/decoder_mooncake.log` 与 `curl -s http://127.0.0.1:9003/metrics | grep master_exist_key_requests_total`。

---

## 5. DeepSeek-V4.1-Flash 核验结论与 DeepSeek-V4-Flash 对照启动方案

### 5.1 DeepSeek-V4.1-Flash-1017 实机只读核验结论

经对 `/data/models/DeepSeek-V4.1-Flash-1017/config.json` 与本机 `vllm_ttcu_030:20261130-fixed` 镜像源码（`/usr/local/lib/python3.12/dist-packages/vllm_ttcu/models/__init__.py`）逐行核验，结论明确如下：

1. **权重在盘上**：`/data/models/DeepSeek-V4.1-Flash-1017`（951 GB），架构为 `DeepseekV41ForCausalLM`，量化配置为 `quant_method: "fp8"` + **`expert_dtype: "fp4"`**（`weight_block_size: [32, 32]`，`scale_fmt: "ue8m0"`）。
2. **为什么目前不能直接用 `vllm_ttcu_030` 启动它**：
   - 上游 `vllm 0.30.0` 的 `registry.py` 虽然包含 `DeepseekV41ForCausalLM`，但指向的是 NVIDIA 专用实现（`vllm.models.deepseek_v41.nvidia.*`，依赖 FlashMLA 与 CUDA FP4 kernel）。
   - 本机 `vllm_ttcu/models/__init__.py` 中**尚未注册 `DeepseekV41ForCausalLM` 的 TTCU 适配类**（目前仅注册了 `DeepseekV4ForCausalLM`、`DeepSeekV4MTPModel`、`DSparkDraftModel`、`DeepseekV3/32`、`GlmMoeDsaForCausalLM`、`Qwen3_5Moe`）。
   - 机上 `/data/wy/vllm/vllm/models/deepseek_v41/` 同样是上游 CUDA 参考实现，而非 TTCU 算子适配。
3. **后续解阻方式**：若确需在 L600 上运行 `DeepSeek-V4.1-Flash-1017`，需向燧原 FAE 索取**已合入 `TTCUDeepseekV41ForCausalLM` 与 FP4 MoE 算子的新版 `vllm_ttcu` 镜像**。

### 5.2 立即可跑的 DeepSeek 对照方案：`deepseek-v4-flash`（306 GB，已原生注册 TTCU）

同目录下的 **`/data/models/deepseek-v4-flash`**（306 GB，`DeepseekV4ForCausalLM`）在 `vllm_ttcu_030:20261130-fixed` 中已原生注册 `TTCUDeepseekV4ForCausalLM`（`deepseek_v4_fp8`），且本机 `/data/zbw_bench/RESULTS_8card.md` 已有 8 卡实测数据（权重加载约 **119 秒**，KV Cache 91.5 GiB，DP=8+EP=8 在 c=8 下输出 **34.8 tok/s**、TPOT **224 ms**）。

在同一个 `glm53_ttcu_run` 容器内（先停掉 GLM-5.3 释放显存），执行：

```bash
# 推荐配置：DP=8 + EP=8（避免同时开 --all2all-backend deepep_high_throughput + cudagraph，实测会 C++ 崩溃）
export TURBO_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
unset TOPS_VISIBLE_DEVICES
export TTCU_AUTOPATCH=1
export VLLM_ENABLE_V1_MULTIPROCESSING=1
export VLLM_WORKER_MULTIPROC_METHOD=spawn
export VLLM_ENGINE_READY_TIMEOUT_S=3600
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

mkdir -p /data/my_dsv4/logs
nohup vllm serve /data/models/deepseek-v4-flash \
  --host 0.0.0.0 \
  --port 8000 \
  --served-model-name /data/models/deepseek-v4-flash \
  --tensor-parallel-size 1 \
  --data-parallel-size 8 \
  --enable-expert-parallel \
  --quantization fp8 \
  --kv-cache-dtype fp8 \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.90 \
  --trust-remote-code \
  --enforce-eager \
  > /data/my_dsv4/logs/dsv4_dp8ep8.log 2>&1 &
```

> **备选回退**：若 DP=8+EP=8 遇到异常，可改为 `--tensor-parallel-size 8 --enforce-eager`（去掉 `--data-parallel-size` 与 `--enable-expert-parallel`）做最简 8 卡冒烟。  
> **参考留档**：机上 `/data/frysong/20261124-deepseek-v4-flash-full-8card/` 另存有一份基于 Chitu 引擎的 8 卡完整探针复现记录（注意它依赖老栈 GCU 1.10.35 驱动，仅供参考数值口径）。

---

## 6. 起服后验证：冒烟测试、性能压测与精度评测

以下以服务监听在 `http://127.0.0.1:8000`（双机 PD 模式则为 `http://<H200_IP>:8000`）、模型为 `/data/models/glm-5.3/` 为例。

### 6.1 服务健康检查与 OpenAI API 冒烟测试

```bash
# 1. 健康探针与模型列表
curl -s http://127.0.0.1:8000/health && echo " -> HEALTH OK"
curl -s http://127.0.0.1:8000/v1/models | python3 -m json.tool

# 2. 发送一条真实推理请求（验证正常吐字 + reasoning_content）
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "/data/models/glm-5.3/",
    "messages": [
      {"role": "user", "content": "请用两句话说明为什么 17 + 25 = 42。"}
    ],
    "max_tokens": 256,
    "temperature": 0
  }' | python3 -m json.tool

# 3. 宿主机查看 8 卡显存与利用率
tfsmi
```

### 6.2 性能压测（复现 PDF §4：`sglang.bench_serving` + 日志指标统计）

> **注意**：`vllm_ttcu_030` 镜像里**没有**装 `sglang`，需使用机上已有的 **`sglang_client:v1`** 镜像跑压测客户端（纯 CPU 客户端，不需要映射卡）。

**第一步：拉起压测客户端容器**

```bash
docker run -itd --name sglang_client_run \
  --network host --ipc host --shm-size 64g \
  -v /data:/data \
  sglang_client:v1 bash
```

**第二步：先做 2 档快速连通压测，再跑完整 80k 并发档**

```bash
docker exec -it sglang_client_run bash

# 容器内执行（务必强制离线，且 MODEL_PATH 必须是本地目录路径，否则 sglang 会联网访问 hf.co 导致 Errno 104！）
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
mkdir -p /data/my_glm53/bench_logs

# A. 快速小档验收（跳过 80k 漫长预热，验证压测链路通畅）
python3 -m sglang.bench_serving \
  --backend vllm \
  --base-url http://127.0.0.1:8000 \
  --model /data/models/glm-5.3/ \
  --tokenizer /data/models/glm-5.3/ \
  --dataset-name generated-shared-prefix \
  --gsp-num-groups 1 \
  --gsp-system-prompt-len 4096 \
  --gsp-question-len 512 \
  --gsp-output-len 256 \
  --gsp-prompts-per-group 8 \
  --num-prompts 8 \
  --max-concurrency 4 \
  --request-rate inf \
  --seed 20260907 \
  --warmup-requests 0 \
  --extra-request-body '{"ignore_eos":true}' \
  --disable-tqdm 2>&1 | tee /data/my_glm53/bench_logs/smoke_bench.log

# B. 完整复现厂商 PDF 80k 压测（72k 共享前缀 + 8k 问题 + 1k 输出，要求服务端 max-model-len >= 131072）
# 注意：高并发 c96 需客户端内存数 GB，请确保物理机内存充裕（本机 1.5 TiB 没问题）
cd /data/taoken/yidian_test/client
HOST_IP=127.0.0.1 PORT=8000 \
  MODEL_PATH=/data/models/glm-5.3/ \
  CLIENT_LOG_DIR=/data/my_glm53/bench_logs/client_80k_$(date +%Y%m%d_%H%M) \
  CONCURRENCIES="1 2 4 8 16 32 64 96 104" \
  bash client_perf_80k_all.sh
```

**第三步：统计 Accept Length（投机解码平均接受长度）与 Prefix Cache 命中率（复现 PDF §4.4）**

```bash
# 使用机上现成脚本 /data/xushengji/glm53_test/decode/calc_server_log.py
python3 /data/xushengji/glm53_test/decode/calc_server_log.py \
  --start "12-20 22:00" --end "12-20 23:30" \
  -f /data/my_glm53/logs/glm53_dp8ep8_<时间戳>.log
```

**单机 8 卡 L600 参考基线（来自本机 `/data/ycy_glm53_ab/results/REPORT_v2.md`，80k in / 1k out，DP8+EP8+MTP3）**：

| 并发 | 4.1 软件栈参考输出吞吐 | Mean TTFT | Mean TPOT | 说明 |
|---:|---:|---:|---:|---|
| c=2 | ~53–61 tok/s | ~11–12 s | ~21–25 ms | 供量级 sanity check |
| c=8 | ~211–251 tok/s | ~8.9–9.6 s | ~22–28 ms | 吞吐随并发线性上升 |
| c=16 | ~352–480 tok/s | ~12.6–13.8 s | ~19–32 ms | 与前缀缓存命中率强相关 |

### 6.3 精度评测（复现 PDF §5：`evalscope` + `gsm8k` + 截断率）

> 本机宿主机已预装 `/usr/local/bin/evalscope`，离线 `gsm8k` 数据集也已在 `/data/taoken/yidian_test/client/AI-ModelScope__gsm8k`，可直接在宿主机执行（结果务必输出到 `/data`，不要写进 `/`）：

```bash
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
mkdir -p /data/my_glm53/runs

# 1. 启动 gsm8k 精度评测（单机端口填 127.0.0.1:8000，异构 PD 填 <H200_IP>:8000）
nohup evalscope eval \
  --eval-type openai_api \
  --api-url http://127.0.0.1:8000/v1 \
  --api-key EMPTY \
  --model /data/models/glm-5.3/ \
  --datasets gsm8k \
  --dataset-args '{"gsm8k":{"few_shot_num":0,"local_path":"/data/taoken/yidian_test/client/AI-ModelScope__gsm8k"}}' \
  --generation-config '{"temperature":0,"top_p":1.0,"max_tokens":24576,"timeout":21600,"extra_body":{"chat_template_kwargs":{"enable_thinking":true}}}' \
  --eval-batch-size 8 \
  --seed 42 \
  --work-dir /data/my_glm53/runs/acc-gsm8k \
  > /data/my_glm53/logs/eval_gsm8k.log 2>&1 &

tail -f /data/my_glm53/logs/eval_gsm8k.log

# 2. 评测结束后，计算 max_tokens 截断率（复现 PDF §5.3）
PRED_FILE=$(ls -t /data/my_glm53/runs/acc-gsm8k/*/predictions/*/gsm8k_main.jsonl | head -n 1)
python3 /data/taoken/yidian_test/client/calc-clamp-rate.py "${PRED_FILE}"
```

---

## 7. 高频运维排错与服务器治理

### 7.1 紧急治理：根分区 `/` 已用 98%（仅剩 19 GB）

实机核验发现 879 GB 根分区 `/` 已用 815 GB，一旦写满会导致 Docker 挂死、SSH 异常甚至无法写临时文件。精确占用构成如下：

| 目录 / 类别 | 实测占用 | 性质与处置建议 |
| :--- | ---: | :--- |
| `/var/lib/docker`（镜像 377.7 GB + **已停止容器可写层 281.1 GB** + Build Cache 16.4 GB） | ~621 GB | **最大元凶**；但**切勿盲跑 `docker container prune`**！见下方安全清理策略 |
| `/var/snap/docker` | **139 GB** | 疑似历史 Snap 版 Docker 遗留目录（当前活跃 `dockerd` 走 systemd `/var/lib/docker`），确认未启用 `snap list docker` 后可大幅释放 |
| `/root/.cache` | **27 GB** | `vllm` 编译缓存 / `pip` / `huggingface` 缓存，可安全清理 |
| `/var/log` | 4.5 GB | 系统日志，可按需 `journalctl --vacuum-size=500M` |

**推荐分步安全释放方案（从零风险到需沟通确认）**：

```bash
# 1. [零风险，立即见效] 清理 /root/.cache 与无用构建缓存（可释放 ~20-30 GB）
du -sh /root/.cache/* 2>/dev/null | sort -hr
rm -rf /root/.cache/vllm/torch_compile_cache/* /root/.cache/pip/*
docker builder prune -f
journalctl --vacuum-size=500M

# 2. [核实后高收益] 排查 139 GB 的 /var/snap/docker 是否仍在使用
snap list 2>/dev/null | grep docker || echo "snap docker 未安装/未激活"
ps aux | grep snap/docker | grep -v grep
# 若确认已无进程引用且不再需要 snap docker 数据，先备份清单再清理可一次释放 ~139 GB

# 3. [必须先与历史使用者确认！] 查看占用最大的已退出容器
docker ps -as --format "table {{.Names}}\t{{.Status}}\t{{.Size}}"
# 当前前几名：ltf (70.1GB)、ds-flash-zgw (33.5GB)、qytest (30GB)、ycy_glm5_3_vllm0.26 (29.7GB)、
# qytest2 (28.2GB)、glm5_3_vllm0.26 (26GB)、agentx_test (23.1GB)、frysong_dsv4_8card_20261124 (19.1GB)
# 警告：这些基于 qic_ubuntu_2404_gcc13 的容器可写层里手工装了 vLLM/pip，确认彻底废弃前绝不可 rm！

# 4. [治本方案，需维护窗口] 把 Docker data-root 迁移到 3.3 TB 空闲的 /data/docker
# 在 /etc/docker/daemon.json 中增加 "data-root": "/data/docker"，停 docker 同步后重启即可根治。
```

### 7.2 常见报错速查表（本机已验证避坑清单）

| 报错现象 | 根本原因 | 一键排查与解决 |
| :--- | :--- | :--- |
| `tfsmi` 报 `TOKENFORCE driver is not loaded` | 宿主机启动进了无 `tokenforce.ko` 的内核（如 `5.15.0-191-generic`） | `uname -r` 确认内核；按第 2 节 `reboot` 切回 GRUB 默认的 `5.15.0-152-generic` |
| 容器内 `torch.ttcu.device_count()` 为 `0` | 建容器只加了 `--privileged`，未显式挂载 `/dev/ttcu*` | 容器内查 `ls /dev \| grep -c ttcu`（应为 9）；重建容器显式加 `--device=/dev/ttcuctl --device=/dev/ttcu0..7` |
| 跑 PDF 的 `yidian_vllm_026_l600:v2` 报 `open gcuctl failed` | 宿主机已是 TTCU 4.1.11（`/dev/ttcuctl`），旧镜像找老栈 GCU（`/dev/gcuctl`） | 单机改用 `vllm_ttcu_030:20261130-fixed`；若硬性要求跑旧 GCU 镜像，则需宿主机回退到 Enflame 1.10.35 驱动 |
| `vllm serve` 启动几分钟后报 EngineCore ready timeout | 默认 600s 超时不够加载 704 GB 权重 + 抓图 | 务必导出 `export VLLM_ENGINE_READY_TIMEOUT_S=7200` 和 `VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999` |
| `sglang.bench_serving` 或 `vllm` 卡住并报 `Errno 104` | 机房不通 HuggingFace，脚本尝试联网拉取 tokenizer | 导出 `HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1`，且 `--model` 传本地绝对路径 `/data/models/glm-5.3/` |
| `DP>1` + `MTP` 报 `op_assertion` / `ValidationError` | DP padding 行触发 indexer 断言，或传了 `num_speculative_tokens=0` | 关闭 MTP 时必须**完全移除** `--speculative-config` 参数（脚本中设 `MTP_TOKENS=0`） |
| 杀掉 `vllm serve` 后显存依然被占满 | 残留了孤儿 `VLLM::EngineCore` / `VLLM::Worker` 进程 | 运行命令对照卡第 2 节的完整清理脚本（`kill -9` 全部 `VLLM::` 与 `resource_tracker`），再用 `tfsmi` 确认归零 |
| PD 分离报 UCX `Destination is unreachable` | 容器重启后 `mlx5_*` 编号漂移，或两端 `--model` 路径字符串不一致 | 两端跑 `rdma link` 修正 `UCX_NET_DEVICES`，并保证 P/D 两端模型路径完全一致 |
