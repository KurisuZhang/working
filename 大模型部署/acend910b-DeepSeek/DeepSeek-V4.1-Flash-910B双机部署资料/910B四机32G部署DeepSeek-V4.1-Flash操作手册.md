# 910B 四机 32GB 部署 DeepSeek-V4.1-Flash-1017 操作手册（vLLM-Ascend v0.32.0rc1）

版本：2026-12-01（已完成 4 台 910B4 32GB 实机 W8A8/W4A8 对比、256K×8 并发及热态压测验收）· 目标：4 台服务器，每台 8×910B4 32GB（共 32 卡，总 HBM 1024GB），Docker + vLLM Ascend `v0.32.0rc1`，全局 `DP4 / TP8 / EP32`，提供 OpenAI 兼容接口（**主力 W4A8 支持 256K × 全局 8 并发**，兼容 W8A8 单行切换）。

## 1. 适用范围与实测边界

本手册面向 **4 台 Atlas 800I A2 / 昇腾 910B4 32GB 8 卡服务器**（`910b-1`～`910b-4`，业务 IP `10.157.64.19`～`10.157.64.22`），配套部署工具包位于同级目录 `deploy-kit-4node-32g/`。原有双机 64GB 手册与 `deploy-kit/` 保持原样，互不影响。

基于 2026-12-01 在目标 4 台实机完成的上线实测，核心选型与边界结论如下：

1. **主力权重定型为 W4A8（支持 256K × 全局 8 并发）**：
   - **主力方案**：[Eco-Tech/DeepSeek-V4.1-Flash-1017-w4a8](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w4a8)（本地路径 `/data/models/DeepSeek-V4.1-Flash-1017-w4a8`，磁盘 493G，85 分片，`quant_method=ascend`）。在 `DP4 / TP8 / EP32` + `v0.32.0rc1` 全量加速开关下，实测单卡权重 **`16.45 GiB`**，每 DP rank 可用 KV Cache **`4.56 GiB`（`682K tokens` = `2.60×` 256K）**，四机集群总 KV 容量 **`2,730,094 tokens`（`10.41×` 256K）**，已实测通过 **真实 `240K × 8 并发`（192 万 input tokens，8/8 成功、0 失败、0 抢占）**。
   - **备选方案（低并发短上下文）**：[Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8)（本地路径 `/data/models/DeepSeek-V4.1-Flash-1017-w8a8`，磁盘 728G）。实测单卡权重已达 **`22.22 GiB`**，在 `MEMORY_UTIL=0.90`（预算 26.54 GiB）下每卡仅余 **`2.11 GiB` KV Cache（每 DP rank 仅 `217,380 tokens`）**，**物理上连单条 256K（`262,144` tokens）都无法容纳**，且难以承载 `MAX_BATCHED_TOKENS=8192` 与 `HCCL_BUFFSIZE` 等加速开销；因此 W8A8 仅适用于 ≤128K、低并发场景。
   - **切勿混淆**：`Eco-Tech/DeepSeek-V4-Flash-w8a8-mtp` 是更早的 284B MTP 模型，与本手册 `DeepSeek-V4.1-Flash-1017`（552B CED + DSpark + `deepseek_v41`）不兼容。
2. **镜像与驱动组合已实机验证**：
   - `quay.io/ascend/vllm-ascend:v0.32.0rc1`（内置 vLLM `0.32.0`、CANN `9.2.1`、`torch 2.10.0`、`torch_npu 2.10.0.post7`、`Triton-Ascend 3.6.0.post2`）搭配四台宿主机现有 **Ascend HDK `26.1.1`** 已通过 32 卡建链、全量优化启动、鉴权/工具调用与 240K×8 并发实测，无需升级宿主机驱动。
3. **4 机 RoCE 交换机全互联已实机证实**：
   - 4 台 32 张 NPU 均接入烽火 RoCE 交换机（32 端口全 `UP`，同机 `NPU0→NPU1` `hccn_tool -ping` 均 `0.06ms` 0% 丢包），满足 `TOPOLOGY=switch` 与 `HCCL_INTRA_ROCE_ENABLE=1`，MC2 正常工作，无需双机背靠背 ALLGATHER 补丁。
4. **尚未实测的边界项**：本轮实测未覆盖多模态图像输入、60 分钟长稳 soak 压测与 ModelScope 在线 SHA-256 全文件哈希核验（已做离线结构与分片校验），生产对外放量前须按第 13 节清单补齐。

## 2. 实机环境登记表与四机拓扑

### 2.1 四节点实机环境表（2026-12-01 已现场采集核验）

| 项目 | node0（head） | node1 | node2 | node3 |
|---|---|---|---|---|
| 主机名 | `910b-1` | `910b-2` | `910b-3` | `910b-4` |
| 角色 | head，API (`:7000`) + DP RPC (`:13399`) | headless | headless | headless |
| 硬件规格 | 8×910B4 32GB | 8×910B4 32GB | 8×910B4 32GB | 8×910B4 32GB |
| 业务/控制 IP | `10.157.64.19` | `10.157.64.20` | `10.157.64.21` | `10.157.64.22` |
| 业务 Linux 网卡 | `bond0`（20Gbps UP） | `bond0`（UP） | `bond0`（UP） | `bond0`（UP） |
| 宿主机防火墙状态 | `firewalld` 未运行 | `firewalld` 未运行 | `firewalld` 运行（已加 4 节点至 `trusted`） | `firewalld` 运行（已加 4 节点至 `trusted`） |
| DP 起始 rank (`NODE_RANK`) | `0` | `1` | `2` | `3` |
| 容器名 | `dsv41-node0` | `dsv41-node1` | `dsv41-node2` | `dsv41-node3` |
| OS / CPU / RAM | oe2403sp1 aarch64 / 192C / 1.0TiB | 同左 | 同左 | 同左 |
| `/dev/shm` / `/data` | 504G / 3.5T | 504G / 3.5T | 504G / 3.5T | 504G / 3.5T |
| Ascend HDK 驱动 | `26.1.1` | `26.1.1` | `26.1.1` | `26.1.1` |
| NPU RoCE IP（0～7 号卡） | `192.168.200.11`～`.18` | `192.168.200.21`～`.28` | `192.168.200.31`～`.38` | `192.168.200.41`～`.48` |
| 主力模型 (`w4a8`, 493G) | `/data/models/DeepSeek-V4.1-Flash-1017-w4a8` | 同左（已同步校验） | 同左（已同步校验） | 同左（已同步校验） |
| 备选模型 (`w8a8`, 728G) | `/data/models/DeepSeek-V4.1-Flash-1017-w8a8` | 同左 | 同左 | 同左 |
| 宿主机部署目录 | `/data/dp-v41-flash`（容器 `/deploy:ro`） | 同左 | 同左 | 同左 |
| 宿主机日志目录 | `/data/dsv41/logs`（容器 `/root/logs`） | 同左 | 同左 | 同左 |

> 注意主机名与编号的 **减 1 对应**：`910b-1` 对应 `node0` / `dsv41-node0`，`910b-2` 对应 `node1` / `dsv41-node1`，`910b-3` 对应 `node2` / `dsv41-node2`，`910b-4` 对应 `node3` / `dsv41-node3`。

### 2.2 四机并行拓扑（DP4 / TP8 / EP32）

```text
客户端 / 内部网关 ── TCP 7000 (Bearer VLLM_API_KEY) ── 910b-1 / node0 (10.157.64.19) [DP 0, TP8]
                                                            │  ▲  ▲  ▲
                                   业务控制面 bond0 (20G)    │  │  │  │  DP RPC :13399 + Gloo FullMesh
                                   ┌────────────────────────┘  │  │  │
                                   │         ┌─────────────────┘  │  │
                                   ▼         ▼                    │  │
                      910b-2 (.20)   910b-3 (.21)   910b-4 (.22) ─┴──┘
                      [DP 1, TP8]    [DP 2, TP8]    [DP 3, TP8]
                       (headless)     (headless)     (headless)

                  ══════════════════════════════════════════════════════════
                  NPU RoCE 交换机（32×NPU 全互联，192.168.200.11~48）
                  384 路由专家 ÷ EP32 = 每卡 12 专家；HCCL_INTRA_ROCE_ENABLE=1
                  ══════════════════════════════════════════════════════════
```

4 台共同构成**同一个**分布式推理服务；`node1`～`node3` 不是备用副本，任意节点停机都会导致 EP32 集合通信中断。启停、改参、切模型、升级镜像均须 **4 台同步操作**。

## 3. 服务器、系统及 `v0.32.0rc1` 镜像准备

### 3.1 四机固定软件栈基线

| 组件 | 实机已验证版本 | 核验命令 |
|---|---|---|
| 容器镜像 | `quay.io/ascend/vllm-ascend:v0.32.0rc1` | `docker image inspect quay.io/ascend/vllm-ascend:v0.32.0rc1 --format '{{.Architecture}} {{json .RepoDigests}}'` |
| vLLM / vllm-ascend | `0.32.0` / `0.32.0rc1` | `docker exec dsv41-node0 python3 -m pip show vllm vllm-ascend` |
| CANN Toolkit + Ops / NNAL | `9.2.1`（镜像内置） | 镜像内置，切勿挂载宿主整个 toolkit 覆盖 |
| PyTorch / `torch_npu` | `2.10.0` / `2.10.0.post7` | 容器内 `python3 -c 'import torch,torch_npu; ...'` |
| Python / Triton Ascend | `3.12` / `3.6.0.post2` | 镜像内置 |
| 宿主机 Ascend HDK | `26.1.1` | `cat /usr/local/Ascend/driver/version.info` |

正式长期固定部署时，建议把 4 台 `cluster.env` 中的 `IMAGE` 替换为拉取后四机核对一致的不可变 `quay.io/ascend/vllm-ascend@sha256:...`。离线环境可用 `docker save` + `sha256sum` 分发到 4 台后 `docker load`。

### 3.2 宿主机基线预检

将 `deploy-kit-4node-32g/` 分发至 4 台 `/data/dp-v41-flash` 并复制对应 `cluster.node<0..3>.env` 为 `cluster.env` 后，可在 4 台执行只读预检脚本：

```bash
cd /data/dp-v41-flash
bash check-node.sh
```

通过条件：无 `FAIL` 项（4 台均识别 8×910B4 32GB 且 Health 全 OK、`bond0` 路由互达、8 卡 RoCE link 全 UP、`/data` 与宿主内存充裕、目标模型目录结构完整）。

## 4. 网络与防火墙配置（实机踩坑总结）

### 4.1 业务/控制网与 `firewalld` 放行

vLLM DP4 启动阶段，4 台节点通过 Gloo `connectFullMesh` 在业务网（`bond0`）随机高端口之间两两建链。**若部分节点开启了 `firewalld` 而未放行集群内网互访，会直接报 `SO_ERROR: No route to host` 导致 EngineCore 退出**（现场 `910b-3` 和 `910b-4` 已遇到并修复）。

在开启 `firewalld` 的节点上，仅将 4 台集群节点 `/32` 地址加入 `trusted` 区域（不要关闭整机防火墙）：

```bash
for ip in 10.157.64.19 10.157.64.20 10.157.64.21 10.157.64.22; do
  firewall-cmd --permanent --zone=trusted --add-source="${ip}/32"
done
firewall-cmd --reload
firewall-cmd --zone=trusted --list-sources
```

端口规划：`7000` 为客户端 API 入口（仅需对业务侧或内部网关放通 `10.157.64.19:7000`）；`13399` 为固定 DP RPC 端口；内部动态高端口仅在 4 个集群 IP 之间放通。

### 4.2 32 卡 NPU RoCE 链路与同机可达性验证

在 4 台分别检查 8 卡链路状态及同机 RoCE 互通（`HCCL_INTRA_ROCE_ENABLE=1` 的必要前提）：

```bash
HCCN=/usr/local/Ascend/driver/tools/hccn_tool
for dev in {0..7}; do
  echo "NPU $dev:"
  "$HCCN" -i "$dev" -ip -g
  "$HCCN" -i "$dev" -link -g         # 32 卡必须全部 link status: UP
  "$HCCN" -i "$dev" -net_health -g
done

# 同机 NPU0 -> NPU1 探活（期望 0.00% packet loss）
IP1="$("$HCCN" -i 1 -ip -g | awk -F: '/ipaddr/{gsub(/ /,"",$2); print $2; exit}')"
"$HCCN" -i 0 -netdetect -s address "$IP1"
"$HCCN" -i 0 -ping -g address "$IP1"
```

跨 4 机 32 卡新集群首次投产前，还应使用匹配当前 HDK/CANN 的 `hccl_test` 执行 32 rank 的 `all_reduce_test`、`all_gather_test` 与 `alltoallv_test` 验证交换机 PFC/ECN/MTU 一致性。

## 5. 权重准备、同步与完整性校验

| 角色 | ModelScope 仓库 ID | 四机统一本地目录 | 磁盘体积 | `cluster.env` 切换值 |
|---|---|---|---|---|
| **主力（推荐，支持 256K×8）** | `Eco-Tech/DeepSeek-V4.1-Flash-1017-w4a8` | `/data/models/DeepSeek-V4.1-Flash-1017-w4a8` | `493G`（85 分片） | `MODEL_VARIANT=w4a8` |
| **备选（≤128K 低并发）** | `Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8` | `/data/models/DeepSeek-V4.1-Flash-1017-w8a8` | `728G`（138 分片 + 4 Engram） | `MODEL_VARIANT=w8a8` |

### 5.1 离线结构校验与在线 ModelScope SHA-256 校验

```bash
# 离线快速检查 config.json、quant_model_description.json、全部 safetensors 分片索引及无 .incomplete
python3 /data/dp-v41-flash/verify-model-hub.py --structure-only --variant w4a8
python3 /data/dp-v41-flash/verify-model-hub.py --structure-only --variant w8a8

# 如具备 ModelScope 外网与 SDK 环境，可执行完整 SHA-256 对照（建议上线前完成并记录 revision）
python3 -u /data/dp-v41-flash/verify-model-hub.py --variant w4a8
```

### 5.2 四机高速并行同步模板（`bond0` 20Gbps 实测 ~28 分钟完成 3 节点 493G）

当仅 `910b-1`（`10.157.64.19`）完成下载且已建立到其余 3 台免密 SSH 时，可使用 `-W`（整文件跳过增量校验 CPU）+ `aes128-gcm@openssh.com` 三路并行分发：

```bash
SRC=/data/models/DeepSeek-V4.1-Flash-1017-w4a8
SSH_OPTS="ssh -T -c aes128-gcm@openssh.com -o Compression=no -o StrictHostKeyChecking=accept-new"
for ip in 10.157.64.20 10.157.64.21 10.157.64.22; do
  ssh "root@${ip}" "mkdir -p '$SRC'"
  rsync -aH -W --partial -e "$SSH_OPTS" "${SRC}/" "root@${ip}:${SRC}/" &
done
wait
```

## 6. 统一部署文件（`deploy-kit-4node-32g`）

4 台服务器统一使用宿主机目录 `/data/dp-v41-flash`（容器内只读挂载为 `/deploy:ro`）：

```text
/data/dp-v41-flash/
├── cluster.env              # 由本机 cluster.node<0..3>.env 复制而来，chmod 600
├── create-container.sh      # 四机共用容器创建脚本（含 DEPLOY_DIR 与宿主内存防呆门禁）
├── serve.sh                 # 四机容器内启动脚本（DP4/TP8/EP32 + v0.32.0rc1 全量加速）
├── serve-bg.sh              # 容器内后台管道入口（serve.sh | logsplit.py）
├── logsplit.py              # 按天切分日志并维护 current.log 软链，自动清理 14 天前旧日志
├── start-engine.sh          # 宿主侧幂等启动门禁（检容器/挂载/DSpark/残留 worker）
├── stop-engine.sh           # 宿主侧优雅停服（支持 --container 强制重启释放 HBM）
├── check-node.sh            # 宿主机只读体检脚本
├── verify-model-hub.py      # 权重结构与 ModelScope SHA-256 校验脚本
├── analyze-iterations.py    # 引擎迭代耗时与投机接受长度分析工具
├── bench-interactive.sh     # 交互式 vllm bench serve 测速（自动随机 cache_salt）
└── bench-decode.sh          # 自动预热 4 个 DP rank 的多并发 decode A/B 压测（输出 CSV）
```

### 6.1 `cluster.env`（以 `node0` 为例；正文中密钥为占位符，配套 env 文件已写入四机共享随机密钥）

```bash
NODE_RANK=0
NODE0_IP=10.157.64.19
LOCAL_IP=10.157.64.19
CLUSTER_IPS="10.157.64.19 10.157.64.20 10.157.64.21 10.157.64.22"

NIC_NAME=bond0
API_PORT=7000
DP_RPC_PORT=13399

IMAGE=quay.io/ascend/vllm-ascend:v0.32.0rc1

TOPOLOGY=switch
HCCL_INTRA_ROCE_OVERRIDE=
HCCL_OP_EXPANSION_MODE=AIV
HCCL_BUFFSIZE=512
HCCL_CONNECT_TIMEOUT=1200

MODEL_VARIANT=w4a8
MODEL_ROOT=/data/models
MODEL_PATH_W8A8=/data/models/DeepSeek-V4.1-Flash-1017-w8a8
MODEL_PATH_W4A8=/data/models/DeepSeek-V4.1-Flash-1017-w4a8
SERVED_MODEL_NAME=deepseek-v4.1-flash-1017
QUANTIZATION=ascend

DEPLOY_DIR=/data/dp-v41-flash
LOG_DIR=/data/dsv41/logs
LOG_TZ=Asia/Shanghai
LOG_UTC_OFFSET=8
LOG_KEEP_DAYS=14

VLLM_API_KEY='请替换为你设置的同一密钥'

MAX_MODEL_LEN=262144
MAX_NUM_SEQS=16
MAX_BATCHED_TOKENS=8192
MEMORY_UTIL=0.90
BLOCK_SIZE=128
SEED=1024
KV_CACHE_DTYPE=

MODEL_RUNNER_V2=1
ENABLE_DSPARK=1
DSPARK_NUM_TOKENS=5
ENABLE_ASYNC_SCHED=1
ENABLE_PREFIX_CACHE=1
ENABLE_FLASHCOMM1=1
ENABLE_SHARED_EXPERT_DP=1
ENABLE_NPUGRAPH_EX=true
ENABLE_STATIC_KERNEL=false
ENABLE_CPU_BINDING=true
ENABLE_SWA_REPLAY=0
CUDAGRAPH_MODE=FULL_DECODE_ONLY
LOADER_THREADS=64

ENABLE_ITER_LOG=1
LOG_STATS_INTERVAL=10
```

四台节点的唯一差异字段（其余全局参数 4 台必须完全一致）：

| 节点 / 主机 | 模板文件 | `NODE_RANK` | `NODE0_IP` | `LOCAL_IP` |
|---|---|---:|---|---|
| node0 (`910b-1`) | `cluster.node0.env` | `0` | `10.157.64.19` | `10.157.64.19` |
| node1 (`910b-2`) | `cluster.node1.env` | `1` | `10.157.64.19` | `10.157.64.20` |
| node2 (`910b-3`) | `cluster.node2.env` | `2` | `10.157.64.19` | `10.157.64.21` |
| node3 (`910b-4`) | `cluster.node3.env` | `3` | `10.157.64.19` | `10.157.64.22` |

### 6.2 `create-container.sh`

```bash
#!/usr/bin/env bash
# 四台 910B4 32GB 宿主机共用此脚本，节点编号与模型路径从各自的 cluster.env 读取。
# 只创建保持运行的容器（sleep infinity），推理引擎由 start-engine.sh 单独启动。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: 未找到配置文件 ${ENV_FILE}，请先将对应节点的 cluster.node<0..3>.env 复制为 cluster.env" >&2
  exit 1
fi
source "$ENV_FILE"

if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  echo "ERROR: NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}" >&2
  exit 1
fi

DEPLOY_DIR="${DEPLOY_DIR:-$SCRIPT_DIR}"
MODEL_ROOT="${MODEL_ROOT:-/data/models}"

# 防呆门禁：防止从非 DEPLOY_DIR 目录执行导致容器挂载空的 /deploy
if [[ ! -f "$DEPLOY_DIR/cluster.env" || ! -f "$DEPLOY_DIR/serve.sh" ]]; then
  echo "ERROR: DEPLOY_DIR (${DEPLOY_DIR}) 中缺少 cluster.env 或 serve.sh，请先将部署包复制到 ${DEPLOY_DIR} 或修正 cluster.env 中的 DEPLOY_DIR" >&2
  exit 1
fi

case "${MODEL_VARIANT:-}" in
  w8a8) MODEL_PATH="${MODEL_PATH_W8A8:-}" ;;
  w4a8) MODEL_PATH="${MODEL_PATH_W4A8:-}" ;;
  *)
    echo "ERROR: 不支持的 MODEL_VARIANT=${MODEL_VARIANT:-<空>}（仅支持 w8a8 或 w4a8）" >&2
    exit 1
    ;;
esac

if [[ -z "$MODEL_PATH" ]]; then
  echo "ERROR: 请在 cluster.env 中为 MODEL_VARIANT=${MODEL_VARIANT} 设置对应模型路径" >&2
  exit 1
fi

MODEL_ROOT_CLEAN="${MODEL_ROOT%/}"
if [[ "$MODEL_PATH" != "$MODEL_ROOT_CLEAN" && "$MODEL_PATH" != "$MODEL_ROOT_CLEAN/"* ]]; then
  echo "ERROR: MODEL_PATH (${MODEL_PATH}) 不在 MODEL_ROOT (${MODEL_ROOT}) 之下，容器挂载将无法访问该目录" >&2
  exit 1
fi

if [[ ! -f "$MODEL_PATH/config.json" ]]; then
  echo "ERROR: 未找到模型配置文件 ${MODEL_PATH}/config.json（当前 MODEL_VARIANT=${MODEL_VARIANT}）" >&2
  exit 1
fi

# 宿主内存门禁（Engram CPU offload + 权重加载需要充足宿主 RAM；设 SKIP_MEM_CHECK=1 可跳过）
if [[ "${SKIP_MEM_CHECK:-0}" != "1" && -r /proc/meminfo ]]; then
  MEM_AVAIL_KIB=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  if [[ -n "$MEM_AVAIL_KIB" && "$MEM_AVAIL_KIB" -lt $((500 * 1024 * 1024)) ]]; then
    echo "ERROR: 宿主机 MemAvailable (${MEM_AVAIL_KIB} KiB) 小于 500 GiB，请先释放内存后再创建容器（强制跳过可设 SKIP_MEM_CHECK=1）" >&2
    exit 1
  fi
fi

CONTAINER_NAME="dsv41-node${NODE_RANK}"
mkdir -p "$LOG_DIR"

# 不自动删除旧容器；若同名容器已存在，Docker 会报错并停止创建。
docker run -d \
  --name "$CONTAINER_NAME" \
  --net=host \
  --ipc=host \
  --privileged=true \
  --device /dev/davinci0 \
  --device /dev/davinci1 \
  --device /dev/davinci2 \
  --device /dev/davinci3 \
  --device /dev/davinci4 \
  --device /dev/davinci5 \
  --device /dev/davinci6 \
  --device /dev/davinci7 \
  --device /dev/davinci_manager \
  --device /dev/devmm_svm \
  --device /dev/hisi_hdc \
  -v /usr/local/dcmi:/usr/local/dcmi \
  -v /usr/local/Ascend/driver/tools/hccn_tool:/usr/local/Ascend/driver/tools/hccn_tool \
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \
  -v /usr/local/Ascend/driver/lib64/:/usr/local/Ascend/driver/lib64/ \
  -v /usr/local/Ascend/driver/version.info:/usr/local/Ascend/driver/version.info \
  -v /etc/ascend_install.info:/etc/ascend_install.info \
  -v /etc/hccn.conf:/etc/hccn.conf \
  -v "$LOG_DIR:/root/logs" \
  -v "$MODEL_ROOT:$MODEL_ROOT" \
  -v "$DEPLOY_DIR:/deploy:ro" \
  "$IMAGE" \
  sleep infinity

echo "container ${CONTAINER_NAME} started on $(hostname) (variant=${MODEL_VARIANT}, model=${MODEL_PATH}, deploy=${DEPLOY_DIR})"
```

### 6.3 `serve.sh`

```bash
#!/usr/bin/env bash
# 四台 910B4 32GB 容器内共用启动脚本（DP4 / TP8 / EP32，对齐 v0.32.0rc1 全量性能优化，支持 W4A8/W8A8 单参数切换）。
set -euo pipefail

ENV_FILE="${ENV_FILE:-/deploy/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: 容器内未找到配置文件 ${ENV_FILE}，请核对 /deploy 只读挂载" >&2
  exit 1
fi
source "$ENV_FILE"

# vLLM 原生读取 VLLM_API_KEY 环境变量；缺失、为空或占位值时拒绝启动。
if [[ -z "${VLLM_API_KEY:-}" ]]; then
  echo "ERROR: 请在 cluster.env 中设置非空 VLLM_API_KEY" >&2
  exit 1
fi
if [[ "$VLLM_API_KEY" == *"请替换"* || "$VLLM_API_KEY" == *"<"* ]]; then
  echo "ERROR: VLLM_API_KEY 仍为占位值，请设置为真实的共享随机密钥" >&2
  exit 1
fi
export VLLM_API_KEY

if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  echo "ERROR: NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}" >&2
  exit 1
fi

case "${MODEL_VARIANT:-}" in
  w8a8) MODEL_PATH="${MODEL_PATH_W8A8:-}" ;;
  w4a8) MODEL_PATH="${MODEL_PATH_W4A8:-}" ;;
  *)
    echo "ERROR: 不支持的 MODEL_VARIANT=${MODEL_VARIANT:-<空>}（仅支持 w8a8 或 w4a8）" >&2
    exit 1
    ;;
esac

if [[ -z "$MODEL_PATH" ]]; then
  echo "ERROR: 请在 cluster.env 中为 MODEL_VARIANT=${MODEL_VARIANT} 设置对应模型路径" >&2
  exit 1
fi

if [[ ! -f "$MODEL_PATH/config.json" ]]; then
  echo "ERROR: 未找到模型配置文件 ${MODEL_PATH}/config.json（MODEL_VARIANT=${MODEL_VARIANT}）" >&2
  exit 1
fi

TOPOLOGY="${TOPOLOGY:-switch}"
if [[ "$TOPOLOGY" != "switch" && "$TOPOLOGY" != "b2b" ]]; then
  echo "ERROR: TOPOLOGY 必须为 switch 或 b2b，当前值：${TOPOLOGY}" >&2
  exit 1
fi

API_PORT="${API_PORT:-7000}"
DP_RPC_PORT="${DP_RPC_PORT:-13399}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-deepseek-v4.1-flash-1017}"
QUANTIZATION="${QUANTIZATION:-ascend}"
BLOCK_SIZE="${BLOCK_SIZE:-128}"
SEED="${SEED:-1024}"
MODEL_RUNNER_V2="${MODEL_RUNNER_V2:-1}"
ENABLE_DSPARK="${ENABLE_DSPARK:-1}"
DSPARK_NUM_TOKENS="${DSPARK_NUM_TOKENS:-5}"
ENABLE_ASYNC_SCHED="${ENABLE_ASYNC_SCHED:-1}"
ENABLE_PREFIX_CACHE="${ENABLE_PREFIX_CACHE:-1}"
ENABLE_FLASHCOMM1="${ENABLE_FLASHCOMM1:-1}"
ENABLE_SHARED_EXPERT_DP="${ENABLE_SHARED_EXPERT_DP:-1}"
ENABLE_NPUGRAPH_EX="${ENABLE_NPUGRAPH_EX:-true}"
ENABLE_STATIC_KERNEL="${ENABLE_STATIC_KERNEL:-false}"
ENABLE_CPU_BINDING="${ENABLE_CPU_BINDING:-true}"
ENABLE_SWA_REPLAY="${ENABLE_SWA_REPLAY:-0}"
CUDAGRAPH_MODE="${CUDAGRAPH_MODE:-FULL_DECODE_ONLY}"
LOADER_THREADS="${LOADER_THREADS:-64}"
ENABLE_ITER_LOG="${ENABLE_ITER_LOG:-1}"
LOG_STATS_INTERVAL="${LOG_STATS_INTERVAL:-10}"
HCCL_CONNECT_TIMEOUT="${HCCL_CONNECT_TIMEOUT:-1200}"

norm_bool() {
  local name="$1" val="$2"
  case "$val" in
    1|true|TRUE) printf 'true' ;;
    0|false|FALSE) printf 'false' ;;
    *)
      echo "ERROR: ${name} 必须为 0/1 或 false/true，当前值：${val}" >&2
      exit 1
      ;;
  esac
}

NPUGRAPH_EX_JSON="$(norm_bool ENABLE_NPUGRAPH_EX "$ENABLE_NPUGRAPH_EX")"
STATIC_KERNEL_JSON="$(norm_bool ENABLE_STATIC_KERNEL "$ENABLE_STATIC_KERNEL")"
CPU_BINDING_JSON="$(norm_bool ENABLE_CPU_BINDING "$ENABLE_CPU_BINDING")"
FLASHCOMM1_JSON="$(norm_bool ENABLE_FLASHCOMM1 "$ENABLE_FLASHCOMM1")"
SHARED_EXPERT_DP_JSON="$(norm_bool ENABLE_SHARED_EXPERT_DP "$ENABLE_SHARED_EXPERT_DP")"
SWA_REPLAY_JSON="$(norm_bool ENABLE_SWA_REPLAY "$ENABLE_SWA_REPLAY")"
ASYNC_SCHED_JSON="$(norm_bool ENABLE_ASYNC_SCHED "$ENABLE_ASYNC_SCHED")"
PREFIX_CACHE_JSON="$(norm_bool ENABLE_PREFIX_CACHE "$ENABLE_PREFIX_CACHE")"
ITER_LOG_JSON="$(norm_bool ENABLE_ITER_LOG "$ENABLE_ITER_LOG")"

# SWA 有界重放与 FlashComm1 互斥，启用 SWA 重放时自动降级关闭 FlashComm1
if [[ "$SWA_REPLAY_JSON" == "true" && "$FLASHCOMM1_JSON" == "true" ]]; then
  echo "[serve] WARN: ENABLE_SWA_REPLAY 与 enable_flashcomm1 互斥，本次强制 enable_flashcomm1=false" >&2
  FLASHCOMM1_JSON="false"
fi

for bin_name in MODEL_RUNNER_V2 ENABLE_DSPARK; do
  bin_val="${!bin_name}"
  if [[ "$bin_val" != "0" && "$bin_val" != "1" ]]; then
    echo "ERROR: ${bin_name} 必须为 0 或 1，当前值：${bin_val}" >&2
    exit 1
  fi
done

for int_name in API_PORT DP_RPC_PORT MAX_MODEL_LEN MAX_NUM_SEQS MAX_BATCHED_TOKENS BLOCK_SIZE DSPARK_NUM_TOKENS LOG_STATS_INTERVAL HCCL_CONNECT_TIMEOUT; do
  int_val="${!int_name:-}"
  if [[ ! "$int_val" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: ${int_name} 必须为正整数，当前值：${int_val:-<空>}" >&2
    exit 1
  fi
done

if [[ ! "$LOADER_THREADS" =~ ^[0-9]+$ ]]; then
  echo "ERROR: LOADER_THREADS 必须为非负整数（0 表示省略多线程配置），当前值：${LOADER_THREADS}" >&2
  exit 1
fi
if [[ ! "$SEED" =~ ^[0-9]+$ ]]; then
  echo "ERROR: SEED 必须为非负整数，当前值：${SEED}" >&2
  exit 1
fi

# ---------- 网络与集合通信 ----------
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
export no_proxy="127.0.0.1,localhost,${NODE0_IP},${LOCAL_IP}"
export NO_PROXY="$no_proxy"
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export HCCL_CONNECT_TIMEOUT="$HCCL_CONNECT_TIMEOUT"
export ASCEND_RT_VISIBLE_DEVICES="${ASCEND_RT_VISIBLE_DEVICES:-0,1,2,3,4,5,6,7}"
# 32GB 单卡场景启用可扩展内存段以降低 HBM 碎片率
export PYTORCH_NPU_ALLOC_CONF="${PYTORCH_NPU_ALLOC_CONF:-expandable_segments:True}"

if [[ "${HCCL_INTRA_ROCE_OVERRIDE:-}" == "0" || "${HCCL_INTRA_ROCE_OVERRIDE:-}" == "1" ]]; then
  export HCCL_INTRA_ROCE_ENABLE="$HCCL_INTRA_ROCE_OVERRIDE"
elif [[ "$TOPOLOGY" == "switch" ]]; then
  export HCCL_INTRA_ROCE_ENABLE=1
else
  export HCCL_INTRA_ROCE_ENABLE=0
fi

if [[ -n "${HCCL_OP_EXPANSION_MODE:-}" ]]; then
  export HCCL_OP_EXPANSION_MODE
fi
if [[ -n "${HCCL_BUFFSIZE:-}" ]]; then
  export HCCL_BUFFSIZE
fi

# ---------- 引擎运行与观测 ----------
export VLLM_USE_V2_MODEL_RUNNER="$MODEL_RUNNER_V2"
export VLLM_ENGINE_READY_TIMEOUT_S="${VLLM_ENGINE_READY_TIMEOUT_S:-36000}"
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS="${VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS:-3000}"
export VLLM_LOG_STATS_INTERVAL="$LOG_STATS_INTERVAL"
export PYTHONUNBUFFERED=1
export TZ="${LOG_TZ:-Asia/Shanghai}"

if [[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ]]; then
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
fi

additional_cfg="{\"enable_cpu_binding\":${CPU_BINDING_JSON},\"enable_flashcomm1\":${FLASHCOMM1_JSON},\"enable_shared_expert_dp\":${SHARED_EXPERT_DP_JSON},\"ascend_compilation_config\":{\"enable_npugraph_ex\":${NPUGRAPH_EX_JSON},\"enable_static_kernel\":${STATIC_KERNEL_JSON}}}"
compilation_cfg="{\"cudagraph_mode\":\"${CUDAGRAPH_MODE}\"}"

args=(
  serve "$MODEL_PATH"
  --served-model-name "$SERVED_MODEL_NAME"
  --data-parallel-address "$NODE0_IP"
  --data-parallel-rpc-port "$DP_RPC_PORT"
  --data-parallel-size 4
  --data-parallel-size-local 1
  --tensor-parallel-size 8
  --enable-expert-parallel
  --seed "$SEED"
  --max-model-len "$MAX_MODEL_LEN"
  --max-num-seqs "$MAX_NUM_SEQS"
  --max-num-batched-tokens "$MAX_BATCHED_TOKENS"
  --gpu-memory-utilization "$MEMORY_UTIL"
  --block-size "$BLOCK_SIZE"
  --quantization "$QUANTIZATION"
  --tokenizer-mode deepseek_v41
  --reasoning-parser deepseek_v41
  --tool-call-parser deepseek_v41
  --enable-auto-tool-choice
  --trust-remote-code
  --safetensors-load-strategy lazy
  --engram-config '{"cpu_offload":true,"dp_shared_memory":true}'
  --additional-config "$additional_cfg"
  --compilation-config "$compilation_cfg"
)

if [[ "$LOADER_THREADS" -gt 0 ]]; then
  args+=(--model-loader-extra-config "{\"enable_multithread_load\":true,\"num_threads\":${LOADER_THREADS}}")
fi

if [[ "$ASYNC_SCHED_JSON" == "true" ]]; then
  args+=(--async-scheduling)
fi
if [[ "$PREFIX_CACHE_JSON" == "true" ]]; then
  args+=(--enable-prefix-caching)
fi
if [[ "$ITER_LOG_JSON" == "true" ]]; then
  args+=(--enable-logging-iteration-details)
fi
if [[ "$SWA_REPLAY_JSON" == "true" ]]; then
  args+=(--swa-bounded-replay)
fi

if [[ "$NODE_RANK" == 0 ]]; then
  args+=(--host 0.0.0.0 --port "$API_PORT")
else
  args+=(--headless --data-parallel-start-rank "$NODE_RANK")
fi

if [[ -n "${KV_CACHE_DTYPE:-}" ]]; then
  args+=(--kv-cache-dtype "$KV_CACHE_DTYPE")
fi

if [[ "$ENABLE_DSPARK" == 1 ]]; then
  args+=(--speculative-config "{\"method\":\"dspark\",\"num_speculative_tokens\":${DSPARK_NUM_TOKENS},\"enforce_eager\":true}")
fi

printf '[%s] launching DeepSeek-V4.1-Flash: node_rank=%s local_ip=%s node0_ip=%s nic=%s variant=%s model=%s dp=4 tp=8 ep=32 max_len=%s max_seqs=%s max_batched=%s mem_util=%s dspark=%s graph=%s npugraph_ex=%s flashcomm1=%s shared_expert_dp=%s async=%s intra_roce=%s hccl_buf=%s\n' \
  "$(date -Iseconds 2>/dev/null || date)" \
  "$NODE_RANK" "$LOCAL_IP" "$NODE0_IP" "$NIC_NAME" \
  "$MODEL_VARIANT" "$MODEL_PATH" \
  "$MAX_MODEL_LEN" "$MAX_NUM_SEQS" "$MAX_BATCHED_TOKENS" "$MEMORY_UTIL" \
  "$ENABLE_DSPARK" "$CUDAGRAPH_MODE" "$NPUGRAPH_EX_JSON" "$FLASHCOMM1_JSON" \
  "$SHARED_EXPERT_DP_JSON" "$ASYNC_SCHED_JSON" "$HCCL_INTRA_ROCE_ENABLE" "${HCCL_BUFFSIZE:-default}"

exec vllm "${args[@]}"
```

## 7. 四机建容器、启动与按天日志监控

### 7.1 分发部署包与首次建容器

```bash
# 4 台各自在 /data/dp-v41-flash 执行（按主机名选用对应的 node0/1/2/3 模板）
cd /data/dp-v41-flash
cp cluster.node<0|1|2|3>.env cluster.env && chmod 600 cluster.env
chmod +x *.sh *.py
bash check-node.sh
bash create-container.sh
```

容器内自检（4 台均执行，自动读取本机 `NODE_RANK`）：

```bash
cd /data/dp-v41-flash && source ./cluster.env
docker exec "dsv41-node${NODE_RANK}" ls -l /deploy/cluster.env /deploy/serve.sh /deploy/serve-bg.sh
docker exec "dsv41-node${NODE_RANK}" python3 -c \
  'import torch,torch_npu; print(torch.__version__, torch_npu.__version__, "NPUs:", torch.npu.device_count())'
```

### 7.2 幂等启动（先 `910b-1`，立即启 `910b-2/3/4`）

```bash
# 先在 910b-1 (node0) 执行：
cd /data/dp-v41-flash && bash start-engine.sh

# 命令返回后立即在 910b-2 / 910b-3 / 910b-4 执行（不要等 node0 ready）：
cd /data/dp-v41-flash && bash start-engine.sh
```

说明：
- W4A8 在 `LOADER_THREADS=64` 下实测全量启动（权重加载 + `torch.compile` + NPUGraphEx + 图捕获）总耗时约 **10 分钟**；
- `start-engine.sh` 会自动拦截重复启动与残留 worker 进程；日志经 `logsplit.py` 按天写入 `/data/dsv41/logs/serve-node<N>/YYYY-MM-DD.log` 并维护 `current.log` 软链。

### 7.3 查看按天日志与就绪验证

```bash
# 4 台各自查看本机日志（可跨零点持续 tail）
cd /data/dp-v41-flash && source ./cluster.env
tail -n 100 -f "${LOG_DIR}/serve-node${NODE_RANK}/current.log"

# 在任一节点统一验证 node0 API 就绪
export SERVICE_URL=http://10.157.64.19:7000
source /data/dp-v41-flash/cluster.env
curl -fsS -H "Authorization: Bearer ${VLLM_API_KEY}" --max-time 5 -o /dev/null -w 'HTTP %{http_code}\n' "${SERVICE_URL}/health"
curl -fsS -H "Authorization: Bearer ${VLLM_API_KEY}" --max-time 5 "${SERVICE_URL}/v1/models"
```

## 8. 32GB 单卡显存实测对比（W4A8 主力 vs W8A8 备选）

以下为 2026-12-01 在本套 4×8×910B4 32GB（单卡 CANN 可用 29.49 GiB，`MEMORY_UTIL=0.90` 预算 26.54 GiB）上**真实采集**的显存与 KV Cache 对比：

| 指标 | **W4A8 主力（已上线全套加速）** | W8A8 备选（保守基线） |
|---|---|---|
| 启动参数 | `MAX_MODEL_LEN=262144`、`MAX_NUM_SEQS=16`、`MAX_BATCHED_TOKENS=8192`、`HCCL_BUFFSIZE=512`、`FlashComm1+NPUGraphEx+SharedExpertDP+Async` | `MAX_MODEL_LEN=32768`、`MAX_NUM_SEQS=4`、`MAX_BATCHED_TOKENS=2048`、`HCCL_BUFFSIZE=`（空） |
| 单卡模型权重 | **`16.45 GiB`** | `22.22 GiB` |
| 单卡峰值激活 / 非 Torch / ACLGraph | `3.32 / 2.21 / 0.51 GiB` | `0.96 / 1.26 / 0.33 GiB` |
| 单卡可用 KV Cache | **`4.56 GiB`** | `2.11 GiB` |
| `npu-smi` 稳态 HBM 占用 | **`27,947 / 32,768 MB`**（单卡仍余 ~4.8 GB） | `30,364 / 32,768 MB`（单卡仅余 ~2.3 GB） |
| **每 DP rank KV 容量** | **`682,297 ～ 682,825 tokens`**（`2.60×` 256K） | `217,068 ～ 217,432 tokens`（**不足 1 条 256K**） |
| **四机总 KV 容量** | **`2,730,094 tokens`（`10.41×` 256K）** | `869,156 tokens` |
| **是否支持 `256K × 全局 8 并发`** | **✅ 实测通过（0 失败 / 0 抢占）** | **❌ 物理容量不足** |

> 若确需回退至 W8A8 做精度对照：必须在 4 台同步修改 `cluster.env`：`MODEL_VARIANT=w8a8`、`MAX_MODEL_LEN=32768`（或 `131072`）、`MAX_NUM_SEQS=4`、`MAX_BATCHED_TOKENS=2048`、`HCCL_BUFFSIZE=`，然后 4 台执行 `bash stop-engine.sh --container` → `bash start-engine.sh`。

## 9. 功能验收（均已实机通过）

### 9.1 API 鉴权验证
```bash
export SERVICE_URL=http://10.157.64.19:7000
source /data/dp-v41-flash/cluster.env
curl -sS --max-time 10 -o /dev/null -w '无密钥 HTTP %{http_code}\n' "${SERVICE_URL}/v1/models"          # 实测 401
curl -sS --max-time 10 -o /dev/null -w '带密钥 HTTP %{http_code}\n' \
  -H "Authorization: Bearer ${VLLM_API_KEY}" "${SERVICE_URL}/v1/models"                                    # 实测 200
```

### 9.2 数学、中文流式与工具调用验证
```bash
export SERVICE_URL=http://10.157.64.19:7000
source /data/dp-v41-flash/cluster.env

# 数学流式（实测输出 17×23 = 391）
curl -N -fS --max-time 300 "${SERVICE_URL}/v1/chat/completions" \
  -H "Authorization: Bearer ${VLLM_API_KEY}" -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4.1-flash-1017","messages":[{"role":"user","content":"请计算 17×23，并解释你的计算过程。"}],"temperature":0,"max_tokens":1024,"stream":true}'

# 工具调用（实测 finish_reason=tool_calls，arguments={"city": "北京"}）
curl -N -fS --max-time 300 "${SERVICE_URL}/v1/chat/completions" \
  -H "Authorization: Bearer ${VLLM_API_KEY}" -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4.1-flash-1017","messages":[{"role":"user","content":"请调用 get_weather 查询北京天气。"}],"temperature":0,"max_tokens":1024,"stream":true,"tool_choice":"auto","tools":[{"type":"function","function":{"name":"get_weather","description":"查询指定城市天气","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]}'
```

## 10. 性能实测基线与进阶调优矩阵

### 10.1 2026-12-01 实机压测基线（W4A8 全量加速 vs 升级前 W8A8）

所有热态压测均经 `bench-decode.sh` 自动先并发预热 4 个 DP rank（消除冷 JIT 尖峰），每轮带随机 `cache_salt` 绕开前缀缓存，`ignore_eos=true`，关闭思考：

| 压测场景 | 并发 | 请求数 | Mean TTFT (ms) | Mean TPOT (ms) | 集群输出吞吐 (tok/s) | DSpark 接受长度 | 失败 / 抢占 |
|---|---:|---:|---:|---:|---:|---:|---|
| 原 W8A8 未优化（1K→1K，含冷启） | 2 | 8 | 14,538.80 | 27.00 | 47.45 | 3.66 | 0 / 0 |
| **新 W4A8 全优化（1→1024）** | **1** | 4 | **496.95** | **21.44** | **45.65** | 3.01 | **0 / 0** |
| **新 W4A8 全优化（1→1024）** | **4** | 16 | **1,464.37** | **20.68** | **169.89** | 3.39 | **0 / 0** |
| **新 W4A8 全优化（1→1024）** | **8** | 32 | **1,257.39** | **23.20** | **301.98** | 3.18 | **0 / 0** |
| **新 W4A8 全优化（1K→1K 对照）** | **2** | 8 | **663.11** | **23.80** | **74.05** | 2.88 | **0 / 0** |
| **新 W4A8 全优化（1K→1K）** | **8** | 16 | **2,239.85** | **28.76** | **177.90** | 2.91 | **0 / 0** |
| **新 W4A8 真实长文（240K→16）** | **8** | 8 | 93,772.95 | 568.10 | 总吞吐 **12,032 tok/s**（192 万输入） | 2.57 | **0 / 0** |

> 对比参考双机 64GB W8A8（`1→1024, c=8`：TPOT `32.43 ms`、吞吐 `226.85 tok/s`），当前四机 32GB W4A8 集群在同档位下 **输出吞吐高 +33.1%（`301.98 tok/s`），TPOT 快 28.5%（`23.20 ms`）**。

### 10.2 压测命令与进阶 A/B 调优（一次只改一个变量）

```bash
cd /data/dp-v41-flash
# 多并发自动预热 A/B 压测（结果追加写入 /data/dsv41/logs/bench/decode/summary.csv）
LABEL=w4a8-baseline CONCURRENCY=1,4,8 REQUESTS=4,16,32 INPUT_LEN=1 OUTPUT_LEN=1024 bash bench-decode.sh
# 交互式自定义长度/并发测速
bash bench-interactive.sh
```

| 调优档 | 变量（4 台同步改 `cluster.env` 并重启） | 基线 → 试验 | 判定标准 |
|---|---|---|---|
| **T0** | `HCCL_INTRA_ROCE_OVERRIDE` | 留空(`1`) → `0` | 对比节点内 HCCS vs RoCE；吞吐或 TPOT 差异超过 5% 才采纳 |
| T1 | `HCCL_BUFFSIZE` | `512` → `1024` | W4A8 当前单卡尚余 4.8GB 物理显存，可实测是否进一步改善 32 卡通信耗时（留意 KV 余量） |
| T2 | `MAX_NUM_SEQS` | `16` → `32` | 短文高并发场景可尝试扩大调度上限，观察图捕获显存与 P95 TTFT |
| T3 | `BLOCK_SIZE` | `128` → `32` | 强系统提示词复用场景可测试细粒度前缀缓存命中率变化 |

## 11. 常见故障排查

| 症状 | 首选检查项 | 处理顺序 |
|---|---|---|
| `Gloo connectFullMesh failed ... No route to host` | 4 台 `firewall-cmd --list-all` 与 `systemctl is-active firewalld` | 按第 4.1 节将 4 个集群 `/32` IP 加入 `trusted` 区域并 reload，随后 4 台重启 |
| 容器内 `/deploy/cluster.env` 不存在 | `docker inspect` 查看 `/deploy` 宿主挂载源 | 确认是从 `/data/dp-v41-flash` 创建或 `DEPLOY_DIR` 指向真实目录；新版 `create-container.sh` 已内置防呆门禁 |
| 只重启了部分节点导致卡在 `Watchdog feed timeout` | 4 台 `pgrep -af vllm` 与日志 | 4 台统一执行 `bash stop-engine.sh --container`，再先 node0 后立即 node1～3 执行 `bash start-engine.sh` |
| `Free memory on device ... less than desired` | `npu-smi info \| grep '0000:'` | 旧 worker 崩溃残留占卡；4 台执行 `bash stop-engine.sh --container` 确认 HBM 回到 `~2660 / 32768 MB` 后重启 |
| `max seq len (262144) is larger than ... KV cache` | `cluster.env` 的 `MODEL_VARIANT` | 确认正在使用 `MODEL_VARIANT=w4a8`（W8A8 单卡仅 217K tokens，不支持 256K） |
| 首次请求耗时 50～80s、后续正常 | 是否未预热 | 服务启动后先并发发 4 条短请求覆盖 4 个 DP rank（`bench-decode.sh` 已内置 `WARMUP=4`） |
| CPU OOM / 进程静默退出 | `dmesg -T`、`free -h`、`LOADER_THREADS` | 将 `LOADER_THREADS` 从 `64` 降至 `32` 或 `0` |

常用取证命令（在对应宿主机执行）：

```bash
cd /data/dp-v41-flash && source ./cluster.env
tail -n 200 "${LOG_DIR}/serve-node${NODE_RANK}/current.log"
grep -nE 'Traceback|ERROR|561000|HCCL|MC2|OutOfMemory|OOM|Watchdog' "${LOG_DIR}/serve-node${NODE_RANK}/current.log" | tail -n 50
npu-smi info | grep -E '910B4|0000:|VLLMWorker'
free -h && df -h /dev/shm /data
```

## 12. 四机协调停止、重启与回滚

```bash
# 优雅停止（4 台均执行）
cd /data/dp-v41-flash && bash stop-engine.sh

# 强制清空 HBM 并重启容器（崩溃残留或切参/切模型推荐，4 台均执行）
cd /data/dp-v41-flash && bash stop-engine.sh --container

# 重新启动（先 910b-1，立即执行 910b-2/3/4）
cd /data/dp-v41-flash && bash start-engine.sh
```

- 升级镜像或改动挂载目录时，先停服再精确删除本服务容器 `docker rm dsv41-node<0..3>` 后重新 `bash create-container.sh`（不会删除 `/data/models` 与 `/data/dsv41/logs`）。
- 4 台旧配置均自动备份在 `/data/dp-v41-flash/cluster.env.bak.<时间戳>`；回滚须 **4 台同步恢复配置**并协调重启，禁止单台回滚。
- 对外生产放量建议由上游网关叠加 TLS 终止、来源 ACL、请求并发/长度限流与长推理超时保护；`/health` 与 `/metrics` 不带 API Key 认证，仅限内网监控访问。

## 13. 上线验收单与核验记录

### 13.1 上线验收单

- [x] 4 台服务器（`10.157.64.19`～`.22`）硬件、OS、192C/1TiB RAM、3.5T `/data` 与 32×910B4 32GB 健康核验通过。
- [x] 4 台宿主机 HDK `26.1.1` 与 `quay.io/ascend/vllm-ascend:v0.32.0rc1`（vLLM `0.32.0` / CANN `9.2.1` / `torch_npu 2.10.0.post7`）实机兼容通过。
- [x] 业务网 `bond0` 互达、`910b-3/4` `firewalld` 集群 `trusted` 放行到位；32 卡 RoCE link 全 `UP` 且 4 台同机 NPU0→NPU1 0% 丢包。
- [x] 主力 W4A8（493G，85 分片）已在 4 台就位并通过离线结构检查；W8A8（728G）4 台保留可回退。
- [x] `DP4 / TP8 / EP32` + W4A8 + `v0.32.0rc1` 全量加速（`FlashComm1` / `NPUGraphEx` / `shared_expert_dp` / `async-scheduling` / `HCCL_BUFFSIZE=512`）4 台启动就绪，实测单 rank KV `682K tokens`（`2.60×` 256K，集群 `2.73M tokens`）。
- [x] API 鉴权（401/200）、数学（`17×23=391`）、工具调用（`get_weather`）、热态多并发 Decode（`c=8` 达 `301.98 tok/s`）及真实 `240K × 8 并发`（`8/8` 成功、0 抢占）实测通过。
- [ ] 锁定 4 台 `cluster.env` 中 `IMAGE` 为不可变 `@sha256:...` digest，并补齐 W4A8 在线 ModelScope SHA-256 清单留档。
- [ ] 完成 60 分钟混合负载长稳压测、业务领域精度/多模态按需验收及网关 TLS/限流接入。

### 13.2 参考来源

1. [vLLM-Ascend v0.32.0rc1 发布说明](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.32.0rc1) 与 [DeepSeek-V4.1-Flash 官方指南](https://docs.vllm.ai/projects/ascend/en/latest/tutorials/models/DeepSeek-V4.1-Flash.html)。
2. [Eco-Tech/DeepSeek-V4.1-Flash-1017-w4a8](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w4a8)（主力）与 [Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8)（备选）。
3. 同级参考包 `v0.32.0rc1/deploy-kit/` 调优基线与 2026-12-01 四台实机（`10.157.64.19`～`.22`）采集及压测实测数据。
