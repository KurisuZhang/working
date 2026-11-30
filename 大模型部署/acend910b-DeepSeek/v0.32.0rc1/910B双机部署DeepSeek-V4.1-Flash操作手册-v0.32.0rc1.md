# 910B 双机部署 DeepSeek-V4.1-Flash 操作手册（vLLM-Ascend v0.32.0rc1）

版本：2026-11-16 · 对应 `v0.32.0rc1/` 部署包 · 适用：两台 Atlas 800 A2（每台 8×910B4-1 64GB），NPU RoCE 经**交换机**互联，Docker + vLLM Ascend。

> **与上一版的关系**：本手册与 `v0.32.0rc1/deploy-kit/` 是**全新部署包**；旧手册、旧 `deploy-kit/`、旧 `tests/` 一律保持原样，不修改、不覆盖。切换前保留并核实旧容器、镜像 ID、旧配置及其权重快照，回滚步骤见 13.4。
> 新包使用独立部署目录 `/data/dp-v41-flash-032`，与旧目录 `/data/dp-v41-flash` 并存。

---

## 1. 结论与本次变更

### 1.1 一套固定组合

| 项 | 本手册取值 |
|---|---|
| 镜像 | `quay.io/ascend/vllm-ascend:v0.32.0rc1`（A2 用**无后缀** tag） |
| vLLM / vLLM-Ascend | 0.32.0 / 0.32.0rc1 |
| 权重 | `Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8`（昇腾 W8A8） |
| 拓扑 | 全局 DP2 / TP8 / EP16；node0 = head + API:7000，node1 = headless |
| 上下文 | `--max-model-len 262144`（256K，本期上限） |
| 并发 | `--max-num-seqs 64`（每 DP rank），`--max-num-batched-tokens 8192` |
| 投机解码 | **DSpark 开启，`num_speculative_tokens=5`** |
| Engram | CPU offload，每台一个本地 DP 副本 |
| 日志 | 按天分文件 + 迭代明细日志 + 宿主看门狗 |

### 1.2 相对旧包改了什么、为什么

| # | 旧包 | 新包 | 理由 / 证据 |
|---|---|---|---|
| 1 | `BACK_TO_BACK=0`，从未验证 NPU 组网 | `TOPOLOGY=switch`，preflight 验证节点内/跨机可达 | 现场是 RoCE 交换机；#7606 只影响背靠背。交换机下 MC2 可用且更快，**不需要补丁** |
| 2 | 无 Engram 配置 | `--engram-config '{"cpu_offload":true,"dp_shared_memory":true}'` | 权重含约 196 GB Engram 表，8×64GB HBM 放不下；官方 A2 示例即此配置 |
| 3 | `--model-loader-extra-config` 128 线程 | 去掉，只保留 `--safetensors-load-strategy lazy` | 官方 A2 示例不用；781 GB × 128 线程易触发 CPU OOM |
| 4 | `enable_npugraph_ex:false` | `true` | 0.32 默认 true，A2 硬件画像支持 NPUGraphEx；官方 A2 示例开启 |
| 5 | 缺 `enable_flashcomm1` / `enable_shared_expert_dp` | 均开启 | 官方 A2 示例开启；与 SWA 有界重放互斥，脚本内自动降级 |
| 6 | 无 `--async-scheduling`、无 `--seed` | `--async-scheduling`、`--seed 1024` | 官方 A2 示例；异步调度是解码吞吐的主要来源 |
| 7 | 单文件日志、无迭代明细 | 按天文件 + `--enable-logging-iteration-details` + 看门狗 | 你的要求；也是静默卡死唯一的定位手段 |
| 8 | 按分片数和总量估算 | 按固定 revision 逐文件检查字节数及 SHA-256 | 覆盖常规权重、Engram、QuaRot、量化描述、索引和 tokenizer |
| 9 | W8A8 + DSpark 走旧加载路径 | 升级到 0.32.0rc1 | `patch_dspark.py`（draft 继承目标量化配置）**只在 0.32.0rc1 及以后存在** |
| 10 | 32K / 4 并发 | 256K / 64 并发 | 每请求 KV 约 0.23 GB，容量允许；按第 10 节继续上调 |

### 1.3 两条已被证据否定的做法

**① 投机 token 数不要从 5 改成 3。**
`config.json` 里 `num_nextn_predict_layers=3` 是 **draft 的层数**，而投机块大小是另一个字段：

```text
text_config.dspark_block_size = 5
text_config.dspark_target_layer_ids = [37, 38, 39]
```

vLLM-Ascend 的 DSpark 模型实现直接读这个字段（`self.block_size = int(config.dspark_block_size)`，注释为 "Three serial draft blocks matching the checkpoint's `mtp.*` tree"）；上游 speculator 文档写明 "DSpark drafts a block of `num_speculative_tokens` tokens in one parallel pass"。
官方 DeepSeek-V4.1-Flash 指南中 **10 处** `--speculative-config` 全部是 5。
若仍要验证，只能作为受控 A/B（见 10.4 T4），判据是日志里的 `Mean acceptance length` 与 `Avg Draft acceptance rate`，不是主观感受。

**② 迭代日志要开，但它不是唯一的证据来源。**
`--enable-logging-iteration-details` 确实存在（vLLM 0.32.0 `ObservabilityConfig`），每迭代打印 context/generation 请求数、token 数、`iteration elapsed time` 和 KV 使用率——卡死前最后一条的耗时就是现场。
但引擎真卡死时它自己不会再写日志，所以本包另外提供 `watch-node.sh` 在宿主侧每 10 秒采样，独立留痕（见 12.2）。

---

## 2. 版本基线与证据边界

### 2.1 固定组合

| 组件 | 取值 | 说明 |
|---|---|---|
| 容器镜像 | `quay.io/ascend/vllm-ascend:v0.32.0rc1` | A3 才是 `-a3`、950DT 是 `-a5`；拉错必挂 |
| upstream vLLM | v0.32.0 | 镜像自带 |
| CANN | 9.2.1 | 镜像自带 |
| 宿主 HDK | **26.1.1** | 与上一版相同，**驱动机器不用动** |
| PyTorch / torch_npu | 2.10.0 / 2.10.0.post7 | 镜像自带 |
| Triton Ascend | 3.6.0.post2 | 镜像自带 |
| Python | 3.12 | 镜像基础 |

依据：[v0.32.0rc1 发布说明](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.32.0rc1)、[固定版本的 mkdocs 版本变量](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/mkdocs.yml)。

### 2.2 官方 A2 双机共置配置（本手册的骨架）

[DeepSeek-V4.1-Flash 指南 §5.5](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md) 给出的 A2 双机配置与本现场同构（DP2/TP8/EP16）。本手册参数以它为准，仅两处按现场调整：端口 7000（官方 8000）、上下文 256K（官方 1M）。

官方同时声明了两条限制，必须原样接受：
1. A2 双机共置**只用 W4A8 验证过**启动、冒烟和 16K 输入；长上下文与高并发**未认证**。本现场是 W8A8 + 256K + 64 并发，属于外推，必须按第 10 节实测。
2. A2 的 `--gpu-memory-utilization` **固定 0.9**（该值下每卡已约 61.4 GiB 占用），不要上调。

### 2.3 模型事实（已读取仓库 `config.json` 与索引）

| 字段 | 值 | 对部署的意义 |
|---|---|---|
| `quantization_config.quant_method` | `ascend` | `--quantization ascend` 正确；**不是** `deepseek_v4_fp8` |
| `text_config.num_nextn_predict_layers` | 3 | DSpark draft 层数 |
| `text_config.dspark_block_size` | 5 | **投机块大小 = `num_speculative_tokens`** |
| `text_config.engram_layer_ids` | `[1, 14]` | 必须 CPU offload |
| `text_config.num_hidden_layers` | 40（20 编码 + 20 解码） | — |
| `text_config.n_routed_experts` / `num_experts_per_tok` | 384 / 6 | 384÷EP16 = 每卡 24 专家 |
| `text_config.max_position_embeddings` | 1048576 | 256K 只是服务上限，不动 rope 配置 |

本包固定 ModelScope revision `12b85455a58c7df345c1abc43934624a76bac576`。根目录有 **138 个常规权重分片和 4 个 Engram 文件**，共 781,343,665,008 字节（约 781.34 GB 或 728 GiB）。另有 `optional/quarot.safetensors`，大小为 104,857,696 字节。“138 分片、728 GiB”也可能描述同一份权重。版本一致性以第 5 节的逐文件摘要为准。[固定 revision 的发布清单](https://www.modelscope.cn/api/v1/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8/repo/files?Revision=12b85455a58c7df345c1abc43934624a76bac576&Recursive=true)

### 2.4 组网与 MC2

- 现场为 RoCE 交换机全互联 → MC2 的 HCCL 建链正常，**不需要 ALLGATHER 补丁**。
- v0.32.0rc1 的 A2 硬件画像 `moe_comm_policy = CAPACITY_AND_EXPERT_DENSITY`；本模型 384 专家 / EP16 = 每卡 24（阈值 `<= 24`）且 `ep_world_size >= 16` → 命中 MC2 分支，符合预期。
- `HCCL_INTRA_ROCE_ENABLE=1` 的官方释义是"**A2 上让节点内 HCCL 也走 RoCE**"。它要求节点内 8 个 NPU 口经交换机互达；preflight 会逐项验证（3.2）。
- 兜底：若交换机旁路/端口不全导致 MC2 报 561000，改 `TOPOLOGY=b2b` 并打 ALLGATHER 补丁（12.4）。

---

## 3. 组网判定与 RoCE 检查（先做这步）

### 3.1 判定表

| 现象 | 判定 | `TOPOLOGY` | `HCCL_INTRA_ROCE_ENABLE` | ALLGATHER 补丁 |
|---|---|---|---|---|
| 节点内卡间可 ping、LLDP 指向交换机 | 交换机全互联 | `switch` | 1 | 不需要 |
| 节点内卡间不可达、LLDP 无交换机 | 双机背靠背直连 | `b2b` | 0 | **必须** |

### 3.2 检查命令（两台都执行）

```bash
HCCN=/usr/local/Ascend/driver/tools/hccn_tool

# 每卡 IP / 链路 / 健康
for i in {0..7}; do
  echo "== NPU $i"
  "$HCCN" -i "$i" -ip -g
  "$HCCN" -i "$i" -link -g          # 必须 link status: UP
  "$HCCN" -i "$i" -net_health -g    # 期望 Success
  "$HCCN" -i "$i" -lldp -g | grep -i ifname
done
```

节点内可达性（决定 `HCCL_INTRA_ROCE_ENABLE` 能不能为 1）：

```bash
# 以 node0 为例：卡 0 → 本机卡 1 的 NPU 地址
"$HCCN" -i 0 -netdetect -s address 192.168.200.12
"$HCCN" -i 0 -ping -g address 192.168.200.12    # 期望 success
```

跨机可达性：

```bash
"$HCCN" -i 0 -netdetect -s address 192.168.200.21   # 对端某张卡
"$HCCN" -i 0 -ping -g address 192.168.200.21
```

> `-netdetect -s` 只是设置探测目标地址，不改网卡 IP/MTU/网关。
> 不要把 NPU RoCE 地址当业务网卡地址；业务网仍是 `bond1` + `10.157.127.7/.8`。

### 3.3 结论怎么落到配置

- 全部可达 → `cluster.env` 保持 `TOPOLOGY=switch`（本包默认）。
- 节点内不通 → 改 `TOPOLOGY=b2b`，并按 12.4 打补丁；此时 `HCCL_INTRA_ROCE_ENABLE` 自动变 0。

`preflight.sh` 已内置上述检查，会直接给出 PASS/FAIL（见 4.1）。

---

## 4. 硬件、系统与驱动体检

### 4.1 双机部署前体检

先按 7.1 分发部署包并配置两端 rank，按 5.3 确认权重目录（默认复用现有目录），按 6.1 拉取镜像。已有旧服务时，先按 13.4 确认回滚材料并释放端口和 NPU。

```bash
cd /data/dp-v41-flash-032
PEER_NPU_IP=192.168.200.21 bash preflight.sh    # node1 填 node0 的某张卡地址
```

退出码 0 表示没有 FAIL。它会检查：主机架构/内存、8 个 davinci 设备、`npu-smi` 健康数、驱动版本、`/data` 与 `/dev/shm` 容量、DockerRootDir、**权重指纹**、镜像架构、本机业务 IP 归属、从本机 IP 到对端业务 IP 的路由与连通、7000/13399 端口、逐卡 RoCE 状态、节点内与跨机 NPU 可达。

### 4.2 手工核对（preflight 以外的）

```bash
uname -m                     # aarch64
cat /etc/os-release
nproc
free -h                      # 每台约 1 TiB，MemAvailable 期望 > 900 GiB
df -h /data /dev/shm
docker version
npu-smi info                 # 8 卡，Health OK
cat /usr/local/Ascend/driver/version.info
ip -br address
ip route get 10.157.127.8     # node1 改查 10.157.127.7
ping -c 3 10.157.127.8        # node1 改 ping .7
```

通过条件：每台 8 卡健康且没有被其他任务占用；业务 IP 路由落在 `bond1`；驱动 26.1.1。

### 4.3 资源预留

| 项 | 要求 | 原因 |
|---|---|---|
| `/data` 可用 | ≥ 250 GiB（权重就位后） | 日志（迭代日志约 20 行/秒/节点）与压测结果 |
| `/dev/shm` | 记录启动前、加载中和压测时可用量 | 本拓扑每节点仅一个 DP rank，Engram 节点内共享组大小为 1 |
| 宿主 `MemAvailable` | ≥ 600 GiB | 加载 781 GB 权重 + Engram 宿主表 |
| 镜像盘 | 数十 GB | 单个 rc1 镜像 |

建容器时检查宿主 `MemAvailable` 至少 600 GiB，并记录共享内存用量。600 GiB 是本包的宿主内存预算。建议两机在第 8 节启动前按 10.5 各启动一份看门狗，记录加载期间宿主和共享内存的最低采样可用量、各卡 HBM 采样峰值。以服务 ready 时间分隔加载观察窗口与 60 分钟稳定性验收窗口。官方参数中的 `dp_shared_memory=true` 表示请求共享，Ascend 仅在本机共享组大小超过 1 时启用。[Ascend Engram 共享判定](https://github.com/vllm-project/vllm-ascend/blob/v0.32.0rc1/vllm_ascend/models/deepseek_v41/engram/parallel.py)

---

## 5. 权重完整性核验

### 5.1 你使用的权重是昇腾量化版（没有问题）

`quantization_config.quant_method = "ascend"`，所以启动参数用 `--quantization ascend`，由运行时按 `config.json` 的量化描述加载 W8A8。
三点注意：
1. **不要**改成 `--quantization deepseek_v4_fp8`（那是官方 MXFP 权重给 950DT 的路径）。
2. 官方 A2 共置只用 W4A8 做过验收；W8A8 属"also supported"，性能需自测（第 10 节）。
3. W8A8 + DSpark 的 draft 量化继承修复在 **0.32.0rc1 才出现**（`vllm_ascend/patch/worker/patch_dspark.py`），旧镜像会因缺 `weight_scale`/`weight_offset` 加载失败。

### 5.2 两机校验固定 revision

`preflight.sh` 已调用下列校验器。也可单独运行，提前在旧服务运行期间校验新目录，注意磁盘读取负载。

```bash
cd /data/dp-v41-flash-032
source ./cluster.env
python3 verify-weights.py "$MODEL_PATH" "$W8A8_REV"
```

校验器先核对文件名和字节数，再流式读取固定清单内 149 个 JSON 和 safetensors 文件 的 SHA-256，包括索引、两层 Engram、QuaRot 及 tokenizer。每台需顺序读取约 781 GB，可离线执行。缺件、摘要错误、模型根目录或 optional 目录有额外的 JSON/权重或残留下载文件都会返回非零；完整预检也将此项计入 FAIL。上线记录保留两端的 revision 和校验退出状态。

### 5.3 权重目录：默认复用现有目录

本包**默认直接复用现有权重目录**，不拷贝、不克隆：

```text
MODEL_PATH="$MODEL_ROOT/DeepSeek-V4.1-Flash-1017-w8a8"   # 两台一致
ALLOW_LEGACY_WEIGHTS=1                                    # 允许复用旧部署的权重目录
```

- 建容器时该目录以 **`:ro` 只读**挂载，旧部署目录不会被修改；回滚时继续用旧容器即可。
- revision 仍被锁定：`W8A8_REV` + 5.2 的 SHA-256 清单校验，与目录名无关。
- 建容器时打印一行 `WARN: 复用旧部署的权重目录（只读挂载）`，属正常提示。

只要目录是完整的固定 revision，执行一次内容校验即可（约 10~20 分钟/台）：

```bash
cd /data/dp-v41-flash-032
source ./cluster.env
python3 verify-weights.py "$MODEL_PATH" "$W8A8_REV"
```

**可选：改用独立目录**（仅当你要与旧部署物理隔离，例如准备在原目录里修权重）

1. 硬链接克隆：秒级、不额外占空间，需与源目录同一文件系统：

```bash
cd /data/dp-v41-flash-032
source ./cluster.env
cp -al "$MODEL_ROOT/DeepSeek-V4.1-Flash-1017-w8a8" "$MODEL_ROOT/DeepSeek-V4.1-Flash-1017-w8a8-$W8A8_REV"
# 然后：MODEL_PATH 改指新目录，ALLOW_LEGACY_WEIGHTS=0
```

2. 或完整复制 / 重新下载到独立目录（约 782 GB）。先把 `cluster.env` 的 `MODEL_PATH`
   指向该新目录、`ALLOW_LEGACY_WEIGHTS` 改为 `0`，再执行：

```bash
(
  set -eu
  cd /data/dp-v41-flash-032
  source ./cluster.env
  : "${W8A8_REV:?请使用本包随附的固定 revision 配置}"
  target=$(realpath -m "$MODEL_PATH")
  legacy=$(realpath -m "$MODEL_ROOT/DeepSeek-V4.1-Flash-1017-w8a8")
  case "$target/" in "$legacy/"*) echo '目标落入旧权重目录，停止下载' >&2; exit 1 ;; esac
  modelscope download --model Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8 \
    --revision "$W8A8_REV" --local_dir "$MODEL_PATH"
)
```

两端下载完成后执行 4.1。若需修复正在服务的权重目录，先排空并停止两端引擎；断点续传或替换损坏文件后重新校验。

---

## 6. 镜像与 digest

### 6.1 拉取与锁定

两台执行：

```bash
docker pull quay.io/ascend/vllm-ascend:v0.32.0rc1
docker image inspect quay.io/ascend/vllm-ascend:v0.32.0rc1 \
  --format '{{.Architecture}} {{json .RepoDigests}}'
```

要求：`Architecture` 为 `aarch64`；两台 `RepoDigests` 一致；把输出记入部署记录。
本手册不预填 digest——必须以现场拉取结果为准（quay 上该 tag 当前对应 `sha256:ff6d1ea5…`，仅供核对是否拉到了预期发布）。

### 6.2 离线场景

```bash
# 联网机
docker save quay.io/ascend/vllm-ascend:v0.32.0rc1 -o vllm-ascend-v0320rc1.tar
sha256sum vllm-ascend-v0320rc1.tar > vllm-ascend-v0320rc1.tar.sha256
# 目标机
sha256sum -c vllm-ascend-v0320rc1.tar.sha256
docker load -i vllm-ascend-v0320rc1.tar
```

离线 load 后 RepoDigest 可能不保留，需同时核对镜像 ID、归档校验值和来源记录。

### 6.3 容器内版本自检

```bash
docker exec dsv41-032-node0 python3 -m pip show vllm vllm-ascend | grep -E '^(Name|Version)'
docker exec dsv41-032-node0 python3 -c \
  'import torch,torch_npu;print(torch.__version__,torch_npu.__version__,torch.npu.device_count())'
```

期望：`0.32.0` / `0.32.0rc1` / `2.10.0 2.10.0.post7 8`。

---

## 7. 部署文件与容器

### 7.1 目录结构

把 `v0.32.0rc1/deploy-kit/` 整体拷到两台宿主的 `/data/dp-v41-flash-032/`：

```text
/data/dp-v41-flash-032/
├── cluster.env                 # node0 用原文件；node1 用 cluster.node1.env.example 覆盖
├── cluster.node1.env.example
├── model-path.sh               # MODEL_PATH 解析：兼容带/不带 -<revision> 后缀，自动纠正时告警
├── weights-manifest.json        # 固定 revision 的发布清单
├── verify-weights.py            # 离线核验模型文件字节数及 SHA-256
├── preflight.sh
├── create-container.sh
├── serve.sh                    # 容器内执行
├── serve-bg.sh                 # 容器内执行（serve.sh + logsplit）
├── logsplit.py
├── start-engine.sh
├── stop-engine.sh
├── watch-metrics.py             # 按 engine 解析 vLLM 指标
├── watch-node.sh
├── patch-allgather.py          # 仅 b2b 兜底
├── bench-interactive.sh
├── bench-throughput.sh
├── bench-remote.sh
└── README.md
```

node1：

```bash
cd /data/dp-v41-flash-032
cp cluster.node1.env.example cluster.env
```

### 7.2 关键配置项

| 键 | node0 / node1 | 说明 |
|---|---|---|
| `NODE_RANK` | 0 / 1 | 决定容器名与 headless |
| `NODE0_IP` / `NODE1_IP` | 两机均填 `.7` / `.8` 的完整业务 IP | node0 为 DP 协调地址，预检按本机 rank 选择对端 |
| `W8A8_REV` / `MODEL_PATH` | 两机均使用本包配置 | 固定版本用于内容校验；`MODEL_PATH` 指向真实权重目录（默认复用现有目录） |
| `ALLOW_LEGACY_WEIGHTS` | 1 | 1 = 允许复用旧部署的权重目录（只读挂载）；0 = 要求独立目录 |
| `LOCAL_IP` | `.7` / `.8` | 本机业务网地址 |
| `NIC_NAME` | `bond1` / `bond1` | — |
| `DEPLOY_DIR` | `/data/dp-v41-flash-032` | 挂载为容器内 `/deploy:ro` |
| `TOPOLOGY` | `switch` | 交换机组网；背靠背才改 `b2b` |
| `MAX_MODEL_LEN` | 262144 | 256K |
| `MAX_NUM_SEQS` / `MAX_BATCHED_TOKENS` | 64 / 8192 | 每 DP rank 的调度上限 |
| `ENABLE_DSPARK` / `SPEC_NUM_TOKENS` | 1 / 5 | 见 1.3 ① |
| `ENABLE_ITER_LOG` | 1 | 迭代明细日志 |
| `HCCL_INTRA_ROCE_OVERRIDE` | 留空 | 仅 T0 调优用：显式 0/1 覆盖节点内 RoCE，两台必须一致 |
| `LOG_KEEP_DAYS` | 14 | 按天日志保留天数 |

校验：

```bash
cd /data/dp-v41-flash-032
for f in *.sh; do bash -n "$f" || echo "语法错误: $f"; done
bash -n cluster.env
source ./cluster.env
printf 'NODE_RANK=%s NODE0_IP=%s LOCAL_IP=%s NIC_NAME=%s TOPOLOGY=%s\n' \
  "$NODE_RANK" "$NODE0_IP" "$LOCAL_IP" "$NIC_NAME" "$TOPOLOGY"
test -f "$MODEL_PATH/config.json" && echo "模型 OK"
```

### 7.3 建容器

```bash
cd /data/dp-v41-flash-032
bash create-container.sh
```

脚本检查模型与部署路径、宿主内存预算、镜像及新容器名，记录 `/dev/shm` 用量。新容器名为 `dsv41-032-node0/1`，权重目录以只读方式挂载。
容器参数与官方 A2 示例一致：`--net=host --ipc=host --privileged` + 8 个 davinci 设备 + 驱动挂载；**不要**再叠加 `--shm-size`（与 `--ipc=host` 冲突且被忽略）。

容器内自检：

```bash
docker exec dsv41-032-node0 ls -l /deploy/cluster.env /deploy/serve.sh
docker exec dsv41-032-node0 npu-smi info
docker exec dsv41-032-node0 bash -c 'source /deploy/cluster.env && test -r "$MODEL_PATH/config.json"'
docker exec dsv41-032-node0 python3 -m pip show vllm vllm-ascend | grep -E '^(Name|Version)'
```

### 7.4 背靠背才需要的补丁（本现场跳过）

仅当 3.3 判定为 `b2b` 时执行：

```bash
docker exec dsv41-032-node0 python3 /deploy/patch-allgather.py
docker exec dsv41-032-node0 python3 /deploy/patch-allgather.py --verify   # 0 = 已打
```

补丁改的是容器可写层，**删除/重建容器后必须重打**；`start-engine.sh` 在 `TOPOLOGY=b2b` 时会做校验，未打补丁直接拒绝启动。

---

## 8. 首次启动与就绪判定

### 8.1 启动顺序

**先 node0，再 node1（间隔约 90 秒）**；不要等 node0 ready 才起 node1，DP 组要在同一 rendezvous 上会合。

> **重启必须两端都做。** 只重启一端时，新 DP 组永远只有 8 个 rank，日志会停在 `rank=7`，约 2 分钟后出现 `Watchdog ... feed timeout` 并 dump 栈；此时客户端请求会一直挂住。改任何启动参数都要两端一起停、一起起。

node0：

```bash
cd /data/dp-v41-flash-032 && bash start-engine.sh
```

node1（约 90 秒内）：

```bash
cd /data/dp-v41-flash-032 && bash start-engine.sh
```

`start-engine.sh` 会检查：容器在跑、`ENABLE_DSPARK=1`（可在明确知情时用 `ALLOW_DSPARK_OFF=1` 绕过）、容器内没有残留 `vllm serve`、b2b 时补丁已打；然后 `docker exec -d` 启动 `serve-bg.sh`（引擎输出经 `logsplit` 按天落盘）。

### 8.2 加载预期

- 权重 781 GB + 图捕获：**15–25 分钟**；`VLLM_ENGINE_READY_TIMEOUT_S=36000` 足够。
- 期间不要重复执行 `start-engine.sh`（会因已有进程被拒绝，这是设计行为）。
- 可关闭 SSH 窗口：`docker exec -d` 启动的引擎不受终端影响；但 `docker restart`/`docker stop` 会终止它且不会自动恢复。

### 8.3 日志位置（按天）

```text
/data/dsv41/logs/serve-node0/2026-11-16.log     # 当天
/data/dsv41/logs/serve-node0/current.log        # 软链，永远指向当天
/data/dsv41/logs/serve-node0/2026-11-15.log     # 历史（保留 LOG_KEEP_DAYS 天）
```

```bash
tail -n 100 -f /data/dsv41/logs/serve-node0/current.log
grep -c 'Iteration(' /data/dsv41/logs/serve-node0/current.log
```

零点自动换文件，`tail -f current.log` 可以无缝跨天。
**文件名的日期按容器本地时区计算**（`LOG_TZ` + `LOG_UTC_OFFSET`）；若镜像缺 tzdata 又没设偏移，文件名会比宿主日期慢 8 小时。所以运维命令一律用 `current.log`，不要用 `$(date +%F)` 拼文件名。

### 8.4 就绪与"日志真的在工作"的四条验证

```bash
export SERVICE_URL=http://10.157.127.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"

# ① 健康检查
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" --max-time 5 \
  -o /dev/null -w 'HTTP %{http_code}\n' "$SERVICE_URL/health"

# ② 模型列表（确认服务名与 256K）
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" --max-time 5 "$SERVICE_URL/v1/models"

# ③ 发一个最小请求，触发统计行
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" -H 'Content-Type: application/json' \
  --max-time 60 "$SERVICE_URL/v1/chat/completions" -d '{
    "model":"deepseek-v4.1-flash-1017",
    "messages":[{"role":"user","content":"1+1=?"}],
    "max_tokens":16,"temperature":0
  }' >/dev/null

# ④ 日志证据
logf=/data/dsv41/logs/serve-node0/current.log
grep -c 'Iteration('                 "$logf"    # 应持续递增
grep -c 'Avg prompt throughput'      "$logf"    # 应 > 0
grep -c 'SpecDecoding metrics'       "$logf"    # 应 > 0（DSpark 在跑）
grep -m1 'num_speculative_tokens'    "$logf"    # 应含 5
grep -i 'model runner' "$logf" | head -3        # 应看到 v2 相关行（具体措辞以镜像为准）
```

**注意**：`Avg prompt throughput … Running … Waiting` 这一行在引擎**空闲**时走 debug 级别，看不到是正常的。判断"统计在工作"必须先有流量（③），再看 ④。

再确认日志里没有：

```bash
grep -nE 'Traceback|ERROR|HCCL.*(timeout|error)|561000|OutOfMemory' "$logf" | tail -20
```

### 8.5 DSpark 是否真的生效

除了 `num_speculative_tokens: 5`，每统计周期还会有一行：

```text
SpecDecoding metrics: Mean acceptance length: 2.83, Accepted throughput: ..., 
Drafted throughput: ..., Accepted: ..., Drafted: ..., Per-position acceptance rate: ..., 
Avg Draft acceptance rate: 56.7%
```

验收：`Mean acceptance length > 1`（说明有 token 被接受），并把 `Mean acceptance length` 与 `Avg Draft acceptance rate` 记入验收表作为基线。
若完全不出现该行，说明投机没生效或没有解码流量——先确认 ④ 的 stats 行正常，再查 `--speculative-config` 是否在启动参数里（`serve.sh` 会把最终参数打进日志）。

---

## 9. 功能验收

### 9.1 鉴权

```bash
export SERVICE_URL=http://10.157.127.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"

curl -sS --max-time 10 -o /dev/null -w '无密钥 HTTP %{http_code}\n' "$SERVICE_URL/v1/models"          # 期望 401
curl -sS --max-time 10 -o /dev/null -w '带密钥 HTTP %{http_code}\n' \
  -H "Authorization: Bearer $VLLM_API_KEY" "$SERVICE_URL/v1/models"                                     # 期望 200
```

`/health` 在该版本不要求密钥，所以它返回 200 不能证明认证生效。

### 9.2 数学与中文（流式）

```bash
export SERVICE_URL=http://10.157.127.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"

curl -N -fS --max-time 300 "$SERVICE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $VLLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{
    "model":"deepseek-v4.1-flash-1017",
    "messages":[{"role":"user","content":"请计算 17×23，并解释你的计算过程。"}],
    "temperature":0,"max_tokens":1024,"stream":true
  }'
```

验收：结果为 391；流式按 `data: ...` 分块并以 `data: [DONE]` 结束；若 `content` 为空先看 reasoning 字段（这是推理模型，不是故障）。

### 9.3 工具调用

```bash
curl -N -fS --max-time 300 "$SERVICE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $VLLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{
    "model":"deepseek-v4.1-flash-1017",
    "messages":[{"role":"user","content":"请调用 get_weather 查询北京天气。"}],
    "temperature":0,"max_tokens":1024,"stream":true,"tool_choice":"auto",
    "tools":[{"type":"function","function":{
      "name":"get_weather","description":"查询指定城市天气",
      "parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]
  }'
```

验收：流式 `choices[].delta.tool_calls` 按 index 拼接后是完整 JSON，`finish_reason=tool_calls`。服务器只生成调用，不执行函数。

### 9.4 多模态（业务需要时）

用本地小图的 base64 data URL，避免服务端访问外网。若报视觉权重/处理器缺失，核对权重是否含 `vision_config` 对应张量、镜像是否匹配；不要用纯文本通过冒充多模态通过。
仅做文本服务时，把多模态列为"未验收"，不要对外宣称支持。

### 9.5 推理强度（可选）

该模型支持 1–100 的连续推理强度，通过 `chat_template_kwargs.reasoning_effort` 传入；`128`、`512`、`50` 各跑一次确认行为符合预期即可，不必精确标定。

---

## 10. 压测与吞吐优化

### 10.1 长度阶梯（先功能，后性能）

| 档 | 目标输入 | 目的 | 通过判据 |
|---|---|---|---|
| L1 | 1K | 冒烟、冷启动后首包 | 200、内容正确 |
| L2 | 32K | 常规长文 | 200、`usage.prompt_tokens` 接近预期 |
| L3 | 128K | 长上下文稳定性 | 200、跨段检索题答对 |
| L4 | 256K | 本期上限边界 | 200、不超 `MAX_MODEL_LEN` |

要求：输入 + 输出 + 聊天协议开销必须小于 262144；用真实 tokenizer 统计，不要用字数估算。每次记录 `usage.prompt_tokens`、TTFT、总耗时、终止原因。
配置不需要为一档档改：`MAX_MODEL_LEN` 从一开始就是 256K，阶梯只改**请求长度**，避免反复重启（每次重启 15–25 分钟）。

### 10.2 压测脚本

```bash
cd /data/dp-v41-flash-032
bash bench-interactive.sh     # 容器内 vllm bench serve，可输入并发/长度
# 或
bash bench-throughput.sh      # 固定 random 数据集，输出 tok/s
```

口径固定：`vllm bench serve`、`--dataset-name random`（固定长度的**随机 token 文本，不是真实语料**，也不评测模型质量）、`--request-rate inf` + 并发上限、固定种子、`--random-range-ratio 0`、`--random-prefix-len 0`、`ignore_eos`、`temperature=0`。
吞吐 = 成功请求输出 token 总数 ÷ 墙钟时间；**不要**用各请求耗时之和替代墙钟。
结果写到 `$LOG_DIR/bench/`，与引擎日志分开。

**多轮运行会不会影响结果？会，主要是两件事：**

| 影响 | 来源 | 处理 |
|---|---|---|
| 首轮偏慢 | 引擎刚启动后的 JIT/图捕获、宿主页缓存未热 | 正式测之前先跑一轮**预热**（不计入结果），并标注冷/热 |
| 第二轮突然变快 | 相同种子 → 完全相同 prompt → 命中服务端 **prefix cache** | 脚本默认每轮带新的 `cache_salt` 打散缓存；要复现缓存命中则 `BENCH_CACHE_SALT=fixed bash bench-interactive.sh` |
| 结果不可比 | 各轮改了并发/输入输出长度/请求数 | 比较吞吐时这些必须完全一致，一次只改一个变量 |

因此：**比吞吐时保证"同一组参数 + 已预热 + 每轮新 salt"**；报告里写清冷/热与 salt 策略。
`cache_salt` 是 vLLM 0.32 正式支持的请求字段（`chat_completion/protocol.py`，1–1024 字符），只影响前缀缓存命名空间，不影响生成结果。

### 10.3 阶梯与记录

并发 1 / 8 / 32 / 64 各跑一轮（每轮请求数明显大于并发数），记录：
成功/失败数、TTFT P50/P95、TPOT P50/P95、输出吞吐 tok/s、`Mean acceptance length`、两机 HBM、CPU、`/dev/shm` 使用。

### 10.4 调优矩阵（一次只改一项）

| 档 | 变量 | 基线 → 试验 | 预期 | 停止条件 |
|---|---|---|---|---|
| **T0** | `HCCL_INTRA_ROCE_OVERRIDE`（节点内走 RoCE 还是 HCCS） | 1 → 0 | 官方 A2 用 1；若本机 HCCS 更快，0 可能更优，**必须实测** | 取高者；节点内 ping 不通则强制 0 |
| T1 | `MAX_BATCHED_TOKENS` | 8192 → 16384 | 长文 prefill 吞吐↑、TTFT↓ | OOM 或 KV 使用率长期 < 5% 回退 |
| T2 | `MAX_NUM_SEQS` | 64 → 128 | 短请求吞吐↑ | TTFT P95 明显恶化即回退 |
| T3 | `ENABLE_SWA_REPLAY` | 0 → 1（脚本自动关 flashcomm1） | 长前缀 prefill 加速 | 出现 hang/Traceback 立即回退 |
| T4 | `SPEC_NUM_TOKENS` | 5 → 3 | 大概率下降 | `Mean acceptance length` 低于 5 档即回退 |
| — | 固定不动 | `MEMORY_UTIL=0.90`、`block-size=128`、`FULL_DECODE_ONLY`、`npugraph_ex=true`、`shared_expert_dp=true`、`static_kernel=0` | | 官方 A2 明确 0.9 不再上调 |

T0 的测法：用 `cluster.env` 的 `HCCL_INTRA_ROCE_OVERRIDE`（留空=按 `TOPOLOGY` 推导）。
先跑默认（switch → 1）记一轮，再两台同时把它改成 `0` 重启记一轮；其它参数、负载、种子完全不变。
比较同一档的输出吞吐与 TTFT，差异超过噪声（约 5%）才采纳；测完把该键清空恢复默认。

### 10.5 稳定性

服务 ready 后跑 60 分钟混合负载。若加载前已启动看门狗，继续使用现有进程；首次启动时在两机分别执行：

```bash
cd /data/dp-v41-flash-032
setsid nohup bash watch-node.sh >/dev/null 2>&1 &
```

验收以本轮起止时间为界。两机监控记录覆盖完整 60 分钟且采样连续，node0 两个 engine 均有有效数值且在分配到请求后 token 计数增长。核查 `COLLECTION ERROR`、`STALL DETECTED` 和采样中断；任何一项出现均须调查并重测。同步核对客户端成功数、两机 HBM 和 Traceback。

---

## 11. 参数总表（每个参数为什么是这个值）

| 参数 | 值 | 依据 |
|---|---|---|
| `--data-parallel-size 2` / `--data-parallel-size-local 1` | 每机 1 个 DP rank | 官方 A2 双机拓扑 |
| `--tensor-parallel-size 8` | 机内 8 卡 | 同上 |
| `--enable-expert-parallel` | EP = 2×8 = 16 | 同上；384 专家 ÷ 16 = 每卡 24 |
| `--data-parallel-start-rank 1` | 仅 node1 | 官方示例用 `NODE_RANK` 作起始 rank |
| `--headless` | 仅 node1 | 只有 node0 暴露 API |
| `--max-model-len 262144` | 256K | 你的本期要求；模型本身支持 1M |
| `--max-num-seqs 64` | 每 DP rank | 256K 下 KV 约 0.23 GB/请求，容量允许；比官方 32 更利于吞吐 |
| `--max-num-batched-tokens 8192` | 每 DP rank | 官方 A2 示例值 |
| `--gpu-memory-utilization 0.90` | 固定 | 官方 A2 明确 0.9 时每卡已用约 61.4 GiB，不要上调 |
| `--block-size 128` | 固定 | 官方示例 |
| `--quantization ascend` | 昇腾 W8A8 | 权重 `quant_method=ascend` |
| `--tokenizer-mode/reasoning-parser/tool-call-parser deepseek_v41` + `--enable-auto-tool-choice` | 四件套 | 专用编码协议；缺一个就用不了思考/工具 |
| `--trust-remote-code` | 开 | 模型需要自带实现 |
| `--safetensors-load-strategy lazy` | 开 | 781 GB / 142 分片，避免一次性物化 |
| `--engram-config {"cpu_offload":true,"dp_shared_memory":true}` | 开 | Engram 表放宿主，本拓扑每机一个 DP 副本，共享请求由运行时解析 |
| `--compilation-config {"cudagraph_mode":"FULL_DECODE_ONLY"}` | 开 | 只捕获解码图，官方示例 |
| `--additional-config …enable_npugraph_ex:true, enable_static_kernel:false, enable_cpu_binding:true, enable_flashcomm1:true, enable_shared_expert_dp:true` | 开 | 官方 A2 示例；flashcomm1 与 SWA 互斥（脚本强制） |
| `--async-scheduling` | 开 | 官方 A2 示例 |
| `--enable-prefix-caching` | 开 | 多轮/长文复用 |
| `--seed 1024` | 固定 | 官方 A2 示例，便于复现 |
| `--enable-logging-iteration-details` | 开 | 静默卡死定位 |
| `--speculative-config {"method":"dspark","num_speculative_tokens":5,"enforce_eager":true}` | 开 | 权重 `dspark_block_size=5`；draft 层 3 |
| `HCCL_BUFFSIZE=1024` / `HCCL_CONNECT_TIMEOUT=1200` | 固定 | 官方 A2 示例 |
| `HCCL_INTRA_ROCE_ENABLE=1`（switch）/ 0（b2b） | 随组网 | 官方 A2 释义 + 3.2 实测 |
| `PYTORCH_NPU_ALLOC_CONF=expandable_segments:True` | 固定 | 官方示例，减少碎片 |
| `VLLM_ENGINE_READY_TIMEOUT_S=36000` | 固定 | 781 GB 加载远超默认 600 s |
| `VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=3000` | 固定 | 256K prefill 留足时间（默认 300 s） |
| `VLLM_LOG_STATS_INTERVAL=10` | 固定 | 默认值，写显式便于核对 |
| `VLLM_USE_V2_MODEL_RUNNER=1` | 固定 | MRV2 在 0.32 是默认，显式固定避免漂移 |

### 11.1 投机解码参数（`SPEC_NUM_TOKENS`）

`SPEC_NUM_TOKENS` 对应 `--speculative-config` 的 `num_speculative_tokens`：**每个解码步、每条请求"打草稿"的 token 数 N**。

一步的流程：

1. draft（DSpark，3 层，权重里的 `mtp.*`）一次并行算出 N 个位置（anchor + N−1 个 noise token）；
2. 目标模型对这 N 个草稿做**一次前向校验**；
3. 连续接受 k 个，再额外送 1 个 bonus token → 本步产出 k+1 个 token。

所以 `Mean acceptance length = 1 + Σ(逐位接受率)`，稳态吞吐 ≈ `并发 × 接受长度 ÷ 步耗时`。

**三个容易混淆的数字：**

| 数字 | 出处 | 含义 |
|---|---|---|
| `dspark_block_size = 5` | 权重 `config.json` | 训练时的投机块宽度；**N 应取它** |
| `num_nextn_predict_layers = 3` | 权重 `config.json` | draft 的层数（深度），与 N 无关 |
| `num_speculative_tokens` | 启动参数 | 实际运行的块宽度 N |

**为什么不是越大越好**：第 i 位的接受率随 i 递减（本现场实测 75% / 55% / 40% / 29% / 20%），
而每步成本随 N 增长（draft 前向 + 目标校验 + 通信）。
按实测接受率算，N=1…5 的期望每步产出分别是 1.75 / 2.31 / 2.71 / 3.00 / 3.20 个 token。
改成 N=3 时每步产出下降 15.3%，**只有步耗时降幅超过 15.3% 才更划算**。

**耦合项**：N 决定图捕获上限 `max_cudagraph_capture_size = max_num_seqs × (N+1)`
（N=5、64 并发 → 384，可在启动日志 `cudagraph_capture_sizes` 里看到）；改 N 会改变捕获尺寸与显存。

**怎么调**：改 `cluster.env` 的 `SPEC_NUM_TOKENS`（两台一致）→ 重启两端 → 用 `bench-decode.sh`
与 `analyze-iterations.py` 对比"接受长度"和"步耗时"。
投机解码是无损的（拒绝采样保证输出分布不变），调整 N **只影响速度，不影响输出质量/分布**。

---

## 12. 故障排查

### 12.1 常见症状

| 症状 | 先看 | 处理 |
|---|---|---|
| `模型不可读: .../xxxx-<revision>/config.json` | `MODEL_PATH` 是否指向不存在的目录（常见于照抄带 revision 后缀的目录名） | 默认配置已指向真实目录；若手改过，改回 `$MODEL_ROOT/DeepSeek-V4.1-Flash-1017-w8a8`。脚本也会自动识别带/不带 revision 后缀的目录并告警 |
| 两端都卡在初始化 | 两端最后 50 行、`rank/NODE0_IP`、node1 是否已启动 | 确认 DP2/local1/TP8 一致、node1 在同一 rendezvous；确认 13399 可达 |
| 日志出现 `Watchdog ... feed timeout` + `Dumped stack` | **是否只重启了一端**；两端 `world_size=16 rank=` 各几条 | DP2 必须两端一起停、一起起；只起一端永远等不到另外 8 个 rank，约 2 分钟后 watchdog 打栈。两端 `stop-engine.sh` → 先 node0 再 node1 |
| `EE9999` / `507011` / `rtDeviceSynchronizeWithTimeout` / `Model execution failed` | 是否只停了/只起了一端 | 另一端在集合通信中途被切断的必然结果；两端 `stop-engine.sh` 后一起重启，禁止单端操作 |
| `Free memory on device (.../60.96 GiB) is less than desired GPU memory utilization` | 卡上剩余 HBM；`docker exec <容器> ps -ef | grep -E 'vllm|VllmWorker|EngineCore|ApiServer'` | 旧引擎崩溃后 **worker 残留占着显存**。执行 `bash stop-engine.sh --container`（停并重启容器）→ 用 `npu-smi info | grep '0000:'` 确认 HBM 回到 ~3441 / 65536 （**卡名行末尾的 `0 / 0` 是 Hugepages，不是 HBM**）→ 两端顺序重启。**不要靠调低 `MEMORY_UTIL` 绕过** |
| `[N] is setting up HCCL communicator and retrieving hcclUniqueId from [0] ... store->get('0') got error: Failed to recv, got 0 bytes` | 对端（rank 0）的 store 是否还在；node0 的 `pgrep` 与日志 | 两种可能：① node0 没起/已退出（顺序问题）→ 严格 node0→node1 重启；② node0 同时刻有 HCCL/507011 报错 → 该 HCCL 参数组合不被支持，把 `HCCL_INTRA_ROCE_OVERRIDE` 清空（=按 TOPOLOGY 推导）后两端重启 |
| `561000` / `ret=4` / MC2 报错 | 组网判定（3.2）、`TOPOLOGY` | 交换机拓扑本不该出现；若节点内不通就改 `b2b` 并打补丁；不要看到 561000 就盲打补丁 |
| HBM OOM | 两端 HBM、失败阶段、`/dev/shm`、Engram 是否 offload | 确认 CPU offload 生效并查看宿主内存和共享内存的实测水位；降 `MAX_NUM_SEQS`/`MAX_BATCHED_TOKENS` |
| CPU OOM / 容器内进程消失 | `dmesg -T`、`free -h`、加载线程配置 | 本包已去掉 128 线程加载；确认没有残留的旧 `--model-loader-extra-config` |
| `KeyError: weight_scale` / 加载缺张量 | 镜像版本、`quantization_config` | 这是旧镜像的 W8A8+DSpark 加载缺陷；确认用的是 0.32.0rc1 镜像 |
| `unknown parser` / `unknown tokenizer` | `pip show`、镜像 digest | 必须用 v0.32.0rc1 镜像，不能改回旧 parser |
| 服务 ready 但外部不通 | 本机 `/health`、绑定地址、防火墙、客户端路由 | 由本机→业务网逐层排查；node1 不是 API 入口 |
| 首包慢、之后正常 | 图捕获/编译/冷缓存 | 分开记录冷/热启动，压测前必须预热 |
| 日志突然不增长 | 见 12.2 | — |

### 12.2 静默卡死取证（本包重点）

引擎卡死时不会再写自己的日志，所以证据来自三处：

1. **看门狗**写入 `$LOG_DIR/monitor/watch-nodeN-YYYY-MM-DD.log`。服务 ready 后两机运行 `bash watch-node.sh --once`，成功返回 0。node0 每轮分别记录 engine 0、1 的 running、waiting、KV 使用率和累计 prompt/generation token。某个 engine 持续有请求且两个计数均停滞满 120 秒，会记录 `STALL DETECTED engine=…`。空闲和采集中断会重置该 engine 的计时；缺失标签、指标、端点或本机进程记录为 `COLLECTION ERROR`。node1 是 headless，仅采本机进程与资源。
2. **迭代明细**来自 `current.log`。结合两个 engine 的指标、最后完成的迭代和两端 HCCL 日志定位。
3. **系统侧**看门狗每轮记录 `MemAvailable_KiB`、`shm_free_KiB`，约每分钟采集一次 `npu-smi info`。另行保存故障时的 `dmesg -T` 和 `ss -lntp`。

把两端同时间段的日志、`Iteration` 末条、`npu-smi`、`dmesg`、镜像 digest、rank/IP 一起留存，不要上传 API Key。

常用命令：

```bash
logf=/data/dsv41/logs/serve-node0/current.log
grep -nE 'Traceback|ERROR|HCCL|561000|OutOfMemory' "$logf" | tail -20
grep 'Iteration(' "$logf" | tail -5
grep 'SpecDecoding metrics' "$logf" | tail -3
tail -n 30 /data/dsv41/logs/monitor/watch-node0-$(date +%F).log
npu-smi info
free -h
df -h /dev/shm /data
dmesg -T | tail -n 80
```

### 12.3 DSpark 没生效

| 现象 | 检查 |
|---|---|
| 日志无 `SpecDecoding metrics` | 是否启用 `--speculative-config`；是否有解码流量（纯 prefill 压测不会出） |
| 出现但 `Mean acceptance length` ≈ 1.0 | 权重 draft 组件异常，或用了不匹配的镜像 |
| 启动即报错 | 确认 `dspark_block_size=5`、`SPEC_NUM_TOKENS=5`；确认镜像 ≥ 0.32.0rc1 |

### 12.4 背靠背兜底（本现场不需要）

若确认是背靠背直连：`TOPOLOGY=b2b` → `HCCL_INTRA_ROCE_ENABLE` 自动变 0 → 打补丁：

```bash
docker exec dsv41-032-node0 python3 /deploy/patch-allgather.py
docker exec dsv41-032-node0 python3 /deploy/patch-allgather.py --verify
```

补丁把 `select_moe_comm_method` 的最终结果强制为 ALLGATHER；结构不匹配会拒绝修改，并留 `.py.before-allgather` 备份。
本现场是交换机，**不要**为了"稳妥"提前打补丁：ALLGATHER 比 MC2 慢。


### 12.5 decode 变慢的定位与优化（升级回归）

**先把 TPOT 拆开**：有投机解码时

```text
吞吐 ≈ (每步生成 token) ÷ (每步耗时)          # 每步 token ≈ 并发数 × 平均接受长度
TPOT ≈ 每步耗时 ÷ 平均接受长度
```

所以"decode 变慢"只有两种来源：**每步耗时变大**（通信/Engram/调度/图捕获）或**接受长度变小**（DSpark draft 异常）。先测出来，再改参数，不要盲调。

引擎日志开了迭代明细，直接统计（每条迭代一行）：

```bash
python3 /data/dp-v41-flash-032/analyze-iterations.py \
  /data/dsv41/logs/serve-node0/current.log --last 3000
```

输出：步耗时的 mean/p50/p95/p99、每步生成 token、每输出 token 毫秒、以及最近的 `Mean acceptance length` / `Avg Draft acceptance rate`。
两个配置各跑一次，比"步耗时"和"接受长度"两列，就能判断是哪种回归。

**实验矩阵（一次只改一项，两端必须一致，改完重启两端引擎）**

| 编号 | 变量 | 改法（`cluster.env`） | 观察 |
|---|---|---|---|
| E1 | 节点内集合通信走 RoCE 还是 HCCS | `HCCL_INTRA_ROCE_OVERRIDE=0` | 步耗时；官方 A2 用 1，但旧版默认是 0，必须实测取优 |
| E2 | FlashComm1 / shared expert DP | `ENABLE_FLASHCOMM1=0`、`ENABLE_SHARED_EXPERT_DP=0` | 步耗时；解码小 batch 下 SP MoE 可能只是额外通信 |
| E3 | 异步调度 + DP 同步路径 | `ENABLE_ASYNC_SCHED=0` | 步耗时与 P99；日志有 "Disabling NCCL for DP synchronization" |
| E4 | 投机 token 数 | `SPEC_NUM_TOKENS=3` | 接受长度与步耗时：每步 token 少了，但单步可能更便宜 |
| E5 | 图捕获 | `ENABLE_NPUGRAPH_EX=0` | 确认 npugraph_ex 是否真的更快 |
| E6 | 迭代日志开销 | `ENABLE_ITER_LOG=0` | 仅正式压测时关；定位阶段必须开 |
| E7 | 调度上限 | `MAX_NUM_SEQS=32`（配合 `MAX_MODEL_LEN=32768` 对照） | 图捕获规格/显存是否影响单步 |

**每项只测三点，够快**：`1→1024` decode，并发 1 / 8 / 32（并发 1 最干净，约 40 秒一轮）。
记录 `TPOT`、`output tok/s`、`analyze-iterations.py` 的步耗时与接受长度。

**已知无关项（不要被日志误导）**

- `causal_conv1d_update is unavailable … stalls ACL graph capture at decode-FULL`：该补丁只服务 KDA/Mamba 层（GLM-5.3-Flash、Kimi KDA），DeepSeek-V4.1 不含该结构，不走这条回退。
- `disable_cascade_attn … resetting to False`、`Speculative quantization … resetting to None`：平台层重置通用参数，属正常。
- `triton … FutureWarning`：镜像内 Triton-Ascend 的弃用提示。

**优化顺序建议**：E1 → E2 → E4 → E3 → E7。E1 是旧版与当前配置唯一的"节点内通信介质"差异，单变量、成本最低，优先验证。

---

## 13. 运维

### 13.1 日志

- 路径：`$LOG_DIR/serve-nodeN/YYYY-MM-DD.log`；`current.log` 是当天软链。
- 保留：`LOG_KEEP_DAYS=14`，`logsplit.py` 在启动与跨天时自动清理更早的文件。
- 体量：迭代日志约 20 行/秒/节点，单日约 200–400 MB；`/data` 预留 250 GB 足够 14 天。
- 若想改用系统 logrotate（不推荐）：需 `copytruncate` 且仍有跨天丢行风险；按天切分正是为避免这个问题。

### 13.2 日常操作

| 动作 | 命令 |
|---|---|
| 停引擎（保留容器） | `bash stop-engine.sh`（SIGTERM → 等 120 s → SIGKILL） |
| 重启引擎 | `bash stop-engine.sh` 后 `bash start-engine.sh` |
| 强制释放显存（崩溃/worker 残留） | `bash stop-engine.sh --container`（停并重启容器，容器内进程全部结束，HBM 归零）；核对 `docker exec <容器> npu-smi info | grep '0000:'` 的行尾 `used / 65536` |
| 重启容器 | `docker restart dsv41-032-node0` 后必须重新 `start-engine.sh`（引擎不会自动恢复） |
| 删除容器 | 在本机先停引擎，再 `docker stop dsv41-032-node0 && docker rm dsv41-032-node0`（node1 换对应名称） |
| 看资源 | `docker stats --no-stream dsv41-032-node0`、`npu-smi info` |

### 13.3 上线保护

- 入口只暴露 7000，且由 `VLLM_API_KEY` 保护 `/v1/*`；`/health`、`/metrics` 不鉴权，须用网络 ACL 限制。
- 对外建议经内部网关做 TLS、请求长度、并发与超时限制。
- 监控至少覆盖：`/health`、`/metrics` 的 `running/waiting`、TTFT、错误率、两机 HBM、`/dev/shm`、日志末条 `Iteration` 的时间戳。
- 看门狗建议常驻：`setsid nohup bash watch-node.sh >/dev/null 2>&1 &`。

### 13.4 双机切换与回滚

**切换前**，在两机核对旧容器的镜像 ID、部署目录及模型挂载，并记录旧权重 revision 或其存储快照。保留旧容器的可写层（包括现场补丁）。如果曾用同名容器部署过早期 rc1，先按镜像 ID 和挂载确认旧环境身份；已经被覆盖的旧权重需先从备份恢复。首次部署可跳过旧服务步骤。

```bash
cd /data/dp-v41-flash-032
source ./cluster.env
old="dsv41-node${NODE_RANK}"
docker inspect --format '{{.Config.Image}} {{.Image}} {{range .Mounts}}{{.Source}}:{{.Destination}} {{end}}' "$old"
```

先准备好新镜像、确认权重目录（默认复用现有目录）并完成权重校验。摘除入口流量、等待在途请求结束，再在各自宿主执行 `docker stop -t 120 "$old"`。确认两机均已停旧引擎、NPU 与端口已释放，再按 4.1、7.3、8.1 启动新服务并验收。

**回滚时**先摘流、排空。两台分别在新包目录执行以下命令，保留新容器和日志：

```bash
cd /data/dp-v41-flash-032
source ./cluster.env
bash stop-engine.sh && docker stop -t 120 "dsv41-032-node${NODE_RANK}"
```

确认两台新容器均已停止、NPU 和端口已释放，并核对旧镜像 ID 及其旧权重快照。在两台分别执行 `docker start "dsv41-node${NODE_RANK}"`。随后按旧包的后台启动方式，先在 node0、随即在 node1 执行：

```bash
cd /data/dp-v41-flash
source ./cluster.env
docker exec -d "dsv41-node${NODE_RANK}" bash -c \
  'exec bash /deploy/serve.sh >> "/root/logs/serve-node${1}.log" 2>&1' _ "$NODE_RANK"
```

验证旧服务的 health、文本及工具调用，并确认两个节点均使用旧配置，再恢复流量。再次切回新版本前先排空、停旧容器，两端 `docker start "dsv41-032-node${NODE_RANK}"` 后按 8.1 启动引擎。

上线前请归档：镜像 digest、`cluster.env`、权重 revision/指纹、T0–T4 结果、验收记录。

---

## 14. 上线验收清单

- [ ] 两台 8×910B4-1 健康，驱动 26.1.1，业务网 `bond1` 路由正确，旧 GLM/旧引擎已停。
- [ ] `preflight.sh` 无 FAIL（含 `/dev/shm`、内存、权重指纹、镜像、RoCE 节点内/跨机）。
- [ ] 两台固定 revision 的清单校验均成功，覆盖 138 个常规分片、4 个 Engram 文件、QuaRot、索引及配置。
- [ ] 镜像 digest 两端一致；容器内 `vllm 0.32.0`、`vllm-ascend 0.32.0rc1`、`torch_npu 2.10.0.post7`。
- [ ] 启动参数日志里能看到 `num_speculative_tokens: 5`、`max_model_len=262144`、`max_num_seqs=64`、engram 与 flashcomm1 的实际取值。
- [ ] `/health`=200；`/v1/models` 无密钥 401、带密钥 200，且 `max_model_len=262144`。
- [ ] 日志按天落在 `serve-nodeN/YYYY-MM-DD.log`，`Iteration(` 递增，`Avg prompt throughput` 与 `SpecDecoding metrics` 均出现过。
- [ ] `Mean acceptance length > 1`，数值已记录。
- [ ] 17×23=391、中文流式、工具调用 `finish_reason=tool_calls` 通过；多模态按业务需要验收或明确标注未验收。
- [ ] 长度阶梯 1K/32K/128K/256K 通过，`usage.prompt_tokens` 与内容可用性有记录。
- [ ] 并发 1/8/32/64 压测 0 失败，output tok/s、TTFT/TPOT 分位已记录。
- [ ] 60 分钟两机采样连续，两个 engine 均有有效负载和 token 进度，无 `COLLECTION ERROR`、`STALL DETECTED` 或 Traceback。
- [ ] 看门狗与日志保留（14 天）已就位；回滚路径已演练。

---

## 15. 来源与核验记录

公开资料核验时间：2026-11-16。本手册的每条关键结论都可回溯到下列来源之一。

1. [vLLM-Ascend v0.32.0rc1 发布说明](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.32.0rc1)：A2/A3/950DT 支持范围、依赖版本、已知问题（本模型不在已知问题内）。
2. [固定版本的 mkdocs 版本变量](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/mkdocs.yml)：vLLM 0.32.0、CANN 9.2.1、HDK 26.1.1、torch 2.10.0、torch_npu 2.10.0.post7、Triton-Ascend 3.6.0.post2、Python 3.12。
3. [DeepSeek-V4.1-Flash 部署指南（v0.32.0rc1）](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md)：A2 双机 DP2/TP8/EP16 的完整参数、`HCCL_INTRA_ROCE_ENABLE` 的 A2 释义、`--gpu-memory-utilization` 固定 0.9、W4A8 验证边界、10 处 DSpark 参数。
4. [镜像 tag v0.32.0rc1](https://quay.io/ascend/vllm-ascend/tag/v0.32.0rc1)：A2 无后缀 tag 存在（部署时仍需各机实取 digest）。
5. [权重仓库 config.json](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8/resolve/12b85455a58c7df345c1abc43934624a76bac576/config.json)：`quant_method=ascend`、`dspark_block_size=5`、`num_nextn_predict_layers=3`、`engram_layer_ids`、384 专家。
6. [权重仓库 best_practice.yaml](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8/resolve/12b85455a58c7df345c1abc43934624a76bac576/DeepSeek-V4.1-Flash_best_practice.yaml)：`engram_quant_type=int8_sym`、`dspark=true`、`export_embedding_storage=true`（解释 Engram 表为何存在）。
7. [vLLM 0.32.0 `envs.py`](https://raw.githubusercontent.com/vllm-project/vllm/v0.32.0/vllm/envs.py)：`VLLM_LOG_STATS_INTERVAL`、`VLLM_ENGINE_READY_TIMEOUT_S`、`VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS`、`VLLM_API_KEY`、`VLLM_USE_V2_MODEL_RUNNER`。
8. [vLLM 0.32.0 `observability.py`](https://raw.githubusercontent.com/vllm-project/vllm/v0.32.0/vllm/config/observability.py)：`--enable-logging-iteration-details` 的语义。
9. [vLLM 0.32.0 `metrics/loggers.py`](https://raw.githubusercontent.com/vllm-project/vllm/v0.32.0/vllm/v1/metrics/loggers.py)：`Avg prompt throughput … Running … Waiting` 行；空闲时走 debug。
10. [vLLM 0.32.0 `spec_decode/metrics.py`](https://raw.githubusercontent.com/vllm-project/vllm/v0.32.0/vllm/v1/spec_decode/metrics.py)：`SpecDecoding metrics: Mean acceptance length / Avg Draft acceptance rate`。
11. [DSpark speculator](https://raw.githubusercontent.com/vllm-project/vllm/v0.32.0/vllm/v1/worker/gpu/spec_decode/dspark/speculator.py) 与 [vLLM-Ascend DSpark 模型](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/vllm_ascend/models/deepseek_v41/dspark.py)：投机块大小取 `num_speculative_tokens`，draft 层取 `num_nextn_predict_layers`。
12. [vLLM-Ascend `patch_dspark.py`](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/vllm_ascend/patch/worker/patch_dspark.py)：W4A8/W8A8 目标 + DSpark 的量化继承（v0.30.0rc1/rc2 无此文件）。
13. [vLLM-Ascend `hardware_profile.py`](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/vllm_ascend/device/hardware_profile.py)：A2 的 `moe_comm_policy=CAPACITY_AND_EXPERT_DENSITY`、`NPUGRAPH_EX` 能力。
14. [vLLM-Ascend `ascend_forward_context.py`](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.32.0rc1/vllm_ascend/ascend_forward_context.py)：MC2/ALLGATHER 选择逻辑，ALLGATHER 补丁的落点。
15. [上游 issue #7606](https://github.com/vllm-project/vllm-ascend/issues/7606)：背靠背组网下 MC2 需要 ALLGATHER 规避（仍 open，仅影响背靠背）。
16. [vLLM `engram.py`](https://raw.githubusercontent.com/vllm-project/vllm/v0.32.0/vllm/config/engram.py)：`cpu_offload` 默认 true、`dp_shared_memory` 的自动启用条件与 `/dev/shm` 依赖。

**本地验证**覆盖 Shell 与手册命令语法、Python 编译、双机路由、固定清单、容器隔离、共享内存预算、分 engine 告警，以及原有启动参数和日志测试。运行 `python3 -B -m unittest discover -s tests -v` 可以复查。上一版已验证 `patch-allgather.py` 对 v0.32.0rc1 真实 `ascend_forward_context.py` 完成 verify→打补丁→再 verify→幂等。
**未验证**：任何 NPU/Docker 实机行为、真实吞吐与质量——必须由你在服务器上按第 8–10 节执行并记录。
