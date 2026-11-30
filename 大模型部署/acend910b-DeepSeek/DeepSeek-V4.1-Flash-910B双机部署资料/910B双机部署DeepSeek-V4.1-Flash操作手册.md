# 910B 双机部署 DeepSeek-V4.1-Flash-1017 操作手册

版本：2026-11-30（已补充当前在用新版 `v0.32.0rc1` 的启动、停止、按天切分日志查看及 `64` 段业务网验活命令）· 目标：两台服务器，每台 8×910B4-1 64GB，Docker + vLLM Ascend，提供 OpenAI 兼容接口。

> [!IMPORTANT]
> **当前生产环境已切换至新版 `v0.32.0rc1`**：
> - 容器名：`dsv41-032-node0`（910B-1）、`dsv41-032-node1`（910B-2），镜像 `quay.io/ascend/vllm-ascend:v0.32.0rc1`
> - 部署目录：`/data/dp-v41-flash-032`（容器内 `/deploy`）
> - 日志路径：`/data/dsv41/logs/serve-node0/current.log`、`/data/dsv41/logs/serve-node1/current.log`（按天切分，**不再使用旧的 `serve-node0.log` / `serve-node1.log`**）
> - 业务网入口：`http://10.157.64.7:7000`（`64` 段，对应 `bond0`）
>
> 下方第 1～6 节保留了最初 `v0.30.0rc2`（`dsv41-node0/1`、`/data/dp-v41-flash`、`127` 段）的建库与基线记录；日常运维请直接按本手册**第 0 节**及更新后的**第 7.5、7.6、10、11.1 节**执行。

## 0. 新版 v0.32.0rc1 运维速查（启动 / 停止 / 查日志）

### 0.1 启动服务（先 910B-1，再立刻 910B-2）

新版使用 `/data/dp-v41-flash-032/start-engine.sh` 做幂等门禁启动（自动校验容器运行、`ENABLE_DSPARK=1`、防重复启动、防止与旧容器 `dsv41-node0/1` 冲突、`TOPOLOGY=b2b` 补丁门禁，并经 `serve-bg.sh` + `logsplit.py` 后台拉起）。

如容器尚未运行，或上一轮异常崩溃后容器内残留 `<defunct>` 僵尸进程，先在两台重启/拉起容器（不删容器、保留补丁）：

```bash
# 910B-1（若容器已退出改用 docker start dsv41-032-node0）
docker restart -t 5 dsv41-032-node0
```

```bash
# 910B-2（若容器已退出改用 docker start dsv41-032-node1）
docker restart -t 5 dsv41-032-node1
```

随后**先第一台，返回后立刻执行第二台**（不要等 910B-1 API 就绪才启 910B-2）：

```bash
# 910B-1
cd /data/dp-v41-flash-032
bash start-engine.sh
```

```bash
# 910B-2（紧接着执行）
cd /data/dp-v41-flash-032
bash start-engine.sh
```

> 启动前如需自检环境/网络，可在两台分别执行 `cd /data/dp-v41-flash-032 && bash preflight.sh`。注意：`docker start` / `docker restart` 只会恢复容器的 `sleep infinity`，不会自动启动 vLLM，必须再执行 `bash start-engine.sh`。

### 0.2 停止服务

**方式 A：仅停 vLLM 引擎、保留容器运行（推荐，适合日常重启或修改 `cluster.env` 后重拉）**

两台分别执行 `stop-engine.sh`（向 `vllm serve` 发 `SIGTERM` 优雅停止，最多等 120 秒，超时自动 `SIGKILL` 兜底）：

```bash
# 910B-1 与 910B-2 分别执行
cd /data/dp-v41-flash-032
bash stop-engine.sh
```

**方式 B：彻底停止容器（用于释放 NPU 给其他任务或停机维护）**

先两台执行 `bash stop-engine.sh` 让在途请求结束，再停止容器：

```bash
# 910B-1
docker stop -t 10 dsv41-032-node0
```

```bash
# 910B-2
docker stop -t 10 dsv41-032-node1
```

### 0.3 查看日志与验证就绪

新版日志按 `Asia/Shanghai` 日期切分到子目录，并用 `current.log` 软链指向当天文件：
- **910B-1**：`/data/dsv41/logs/serve-node0/current.log` → `YYYY-MM-DD.log`
- **910B-2**：`/data/dsv41/logs/serve-node1/current.log` → `YYYY-MM-DD.log`

> **注意两件事**：
> 1. **不要再看 `/data/dsv41/logs/serve-node0.log` / `serve-node1.log`**，那是旧版 `v0.30.0rc2` 停机前的历史文件。
> 2. **日志内时间是 UTC**：文件名按北京时间切分，但容器内 vLLM/CANN 日志行的时间戳为 UTC，换算北京时间需 **+8 小时**（例如日志中 `09:19` 对应北京时间 `17:19`）。

**实时跟看最新日志：**

```bash
# 910B-1（只看刚启动的新输出可用 tail -n 0 -f）
tail -n 100 -f /data/dsv41/logs/serve-node0/current.log
```

```bash
# 910B-2
tail -n 100 -f /data/dsv41/logs/serve-node1/current.log
```

**列出历史按天日志 & 快速排查异常：**

```bash
# 查看按天日志清单与最后更新时间（910B-2 把 serve-node0 改为 serve-node1）
ls -lt /data/dsv41/logs/serve-node0/

# 检索今天日志中的报错与超时关键字
grep -nE 'Traceback|ERROR|507034|561000|HCCL|Watchdog|shm_broadcast|OutOfMemory' \
  /data/dsv41/logs/serve-node0/current.log | tail -n 50

# 查看指定日期的历史日志
tail -n 200 /data/dsv41/logs/serve-node0/2026-11-30.log
```

**确认进程存活并验证业务 API（64 段业务网）：**

```bash
# 1. 确认容器内引擎进程确实在跑（910B-2 改 dsv41-032-node1）
docker exec dsv41-032-node0 ps -ef | grep -E 'vllm|ApiServer|EngineCore'

# 2. 验证 API 就绪（务必 source 新版目录 /data/dp-v41-flash-032/cluster.env）
export SERVICE_URL=http://10.157.64.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" --max-time 5 -o /dev/null -w 'HTTP %{http_code}\n' "$SERVICE_URL/health"
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" --max-time 5 "$SERVICE_URL/v1/models"
```

## 1. 适用范围与证据边界

本文按你提供的[双机实践文章](https://ilearnai.online/archives/1734/)选择目标组合：1017 版昇腾 W8A8 权重、`v0.30.0rc2` 镜像、全局 DP2/TP8/EP16；node0 提供 API，node1 以 headless 方式加入。文章使用 16×910B3 64GB 和背靠背 RoCE。其他 910B 子型号、32GB 卡或卡数不同的设备不能直接套用。

**本手册尚未在你的服务器执行。你已确认下载的权重仓库；具体下载 revision、文件完整性及运行时兼容性仍需按实际文件与启动结果验收。**

1. **用户已确认权重来源。** 本次使用 [Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8)，无需重新寻找下载仓库。仓库 ID 由你提供；本次浏览工具未能读取该页面，尚未独立核验其模型卡、revision、分片数量及 draft/Engram 布局。后续以你已下载的发布文件和仓库说明为准，不预设这些细节。
2. **双机是实践配置。** [固定到 rc2 的官方模型部署示例](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.30.0rc2/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md)中，A2 仍使用四机 DP4/TP8/EP32。本文将 DP 改为 2，属于针对目标硬件的配置，需要实机通过加载、通信、容量及质量验收。

资料还存在 Runner 版本描述不同步：[模型指南](https://docs.vllm.ai/projects/ascend/en/v0.30.0rc1/tutorials/models/DeepSeek-V4.1-Flash.html)的部分文字仍限定 V1，而[rc1 发布说明](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.30.0rc1)已经声明 A2/A3 的 V2 支持。因此本手册固定 rc2 并显式选 V2；若出现 Runner 兼容错误，应保留日志、核实实际镜像，再在两节点同时切 V1 对照。

> 背靠背通信补丁只针对该拓扑的已知 MC2 限制。使用 RoCE 交换机的环境先走未修改代码的路径，不要无条件套补丁。

## 2. 部署前填写环境表

| 项目 | node0 | node1 |
|---|---|---|
| 角色 | head，API | headless |
| 服务器（用户输出） | 910B-1，8×910B4-1 64GB | 910B-2，8×910B4-1 64GB |
| 业务/控制 IP（用户已确认） | 10.157.127.7 | 10.157.127.8 |
| 对应 Linux 网卡（依据现场输出） | bond1 | bond1 |
| DP 起始 rank | 0 | 1 |
| 容器名 | dsv41-node0 | dsv41-node1 |
| 模型绝对路径 | /data/models/DeepSeek-V4.1-Flash-1017-w8a8（用户已确认目录存在） | 同路径；目录及文件完整性待确认 |
| 部署目录 | /data/dp-v41-flash | 同左 |
| 日志目录 | /data/dsv41/logs | 同左 |
| NPU RoCE IP/对端/端口 | 逐卡登记 0～7 | 逐卡登记 0～7 |

已知现场信息：910B-1 / 910B-2 均有 192 个 CPU、约 1TiB RAM，驱动均为 26.1.1；系统分别为 openEuler 24.03 LTS-SP1 / 22.03 LTS-SP4，Docker 分别为 27.5.1 / 29.6.1。bond0 地址分别为 10.157.64.7 / 10.157.64.8，bond1 地址分别为 10.157.127.7 / 10.157.127.8。你已确认业务网使用 10.157.127.7 / 10.157.127.8，对应两台的 bond1；本文与附带配置已统一使用该网段，不使用 bond0 的 10.157.64.x 地址。第一台模型实际目录已确认是 `/data/models/DeepSeek-V4.1-Flash-1017-w8a8`；第二台是否已具备同路径模型，以及 NPU RoCE 接线拓扑，仍须确认。

当前卡上的 vLLM 进程属于 GLM，你已确认部署时会停掉 GLM 容器。准备权重、镜像和执行只读检查可先进行；正式切换前按第 7 节停止 GLM 并确认设备释放。B4-1 与文章 B3 的型号差异仍需实机验收。

上述业务 IP 和 bond1 已按你的现场信息填写；第一台模型路径已确认且与附带配置一致；第二台模型目录、部署及日志目录仍须核对。`LOCAL_IP` 应是节点间可达、且属于 `NIC_NAME` 的业务/控制地址；不能填 BMC 地址，也不能直接将 NPU RoCE 地址当作 Linux 网卡地址。

拓扑为：

```text
客户端 ── TCP 7000 ── node0 [DP rank 0，TP8]
                          ║
                    EP 跨两机共 16 rank
                    NPU RoCE 数据通信
                          ║
                     node1 [DP rank 1，TP8，headless]
```

两台共同组成一个服务；node1 不是独立副本，也不是备用服务器。DP2 不意味着有两份完整独立的 MoE 专家权重；EP 将专家分布在 16 个 rank 上，普通层仍有 TP/DP 对应的分布与复制开销。不能仅凭总 HBM 大于磁盘权重大小就认定能启动。

### 2.1 最新现场检查结果（2026-10-22）

| 项目 | 910B-1（node0） | 910B-2（node1） | 结论 |
|---|---|---|---|
| 业务 IP / 网卡 | 10.157.127.7 / bond1 | 10.157.127.8 / bond1 | 与当前部署配置一致 |
| 对端路由 | 到 .8：dev bond1 src .7 | 本次查的是本机 .8：local / dev lo | node0 路由已确认；node1 尚需查询对端 .7 |
| RAM available | 917GiB | 916GiB | free 较小伴随较大 buff/cache，不能据此认定内存耗尽 |
| /data 可用 | 1.1TB | 1.7TB | 第一台已有模型，不按重新下载完整模型规划；另核实镜像存储空间 |
| /var/lib/docker | 对应根分区剩余约 36GB | 该路径不存在 | 实际 DockerRootDir/镜像存储路径仍待查询 |
| NPU | 8×910B4-1 64GB，全部 OK | 同左 | 当前 GLM 仍占卡，按已确认计划在切换时停止 |
| 驱动 | 26.1.1 | 26.1.1 | 两端 version.info 输出一致；不等于已核验固件版本 |

node1 的 `ip route get 10.157.127.8` 查询的是它自己的地址，返回 `local ... dev lo` 正常；不能据此判断跨机路径异常或已经互通。请在 node1 补充：

```bash
ip route get 10.157.127.7
ping -c 3 10.157.127.7
```

node0 的对端路由已确认，但尚未提供对端 ping 结果，可补充 `ping -c 3 10.157.127.8`。这仍只是业务网检查，NPU RoCE 地址、接线拓扑及集合通信尚未由本批输出验证。

两端分别核实 Docker 数据目录、其所在分区空间和现有镜像：

```bash
docker info --format '{{.DockerRootDir}}'
docker image ls --digests
```

对输出的真实数据目录执行 `df -h <实际目录>`。若启用 containerd image store，还需检查其实际镜像存储路径及所在分区，不能仅凭 DockerRootDir 判断全部镜像空间。不要因为第二台默认目录不存在而新建该目录或迁移现有 Docker 数据。

## 3. 服务器、系统及版本准备

### 3.1 两台宿主机都执行

以下命令在 Linux 服务器执行。本文假定使用 root 管理 Docker、设备和部署目录；当前编写文档的电脑不是目标服务器。

```bash
uname -m
cat /etc/os-release
lscpu
free -h
df -h /data /var/lib/docker
docker version
npu-smi info
cat /usr/local/Ascend/driver/version.info
ip -br address
ip route get 10.157.127.8   # node1 改查 10.157.127.7
```

通过条件：每台识别到 8 个预期型号设备，健康正常，无其他任务占用拟使用的 NPU；两机架构、驱动和固件组合一致；业务 IP 的路由落在配置网卡上。

推荐为每台预留至少 1.5TB 模型盘空间，镜像盘另留数十到上百 GB；如果同时保留旧模型、源权重、量化中间文件，应按实际体积另外扩容。内存没有脱离量化布局、Engram 加载方式和加载策略的通用最低值，建议按每台约 1TB RAM 规划并以权重发布者要求为准。线程加载时监控宿主机 RAM，不能将共享内存额度理解为已预留的物理内存。

### 3.2 固定软件组合

| 组件 | 本手册基线 |
|---|---|
| 容器镜像 | quay.io/ascend/vllm-ascend:v0.30.0rc2 |
| vLLM | 0.30.0 |
| CANN | rc2 镜像自带 9.2.0_20260930220649 |
| 宿主 Ascend HDK | 发布依赖为 26.1.1，驱动/固件按服务器支持组合安装 |
| PyTorch / torch_npu | 2.10.0 / 2.10.0.post4 |
| Python / Triton Ascend | 3.12 / 3.2.2 |

依据：[rc1 依赖与硬件范围](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.30.0rc1)、[rc2 Dockerfile 修复](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.30.0rc2)。镜像内使用其配套依赖，宿主提供兼容驱动/固件。不要把宿主整个 Ascend toolkit 覆盖挂入镜像，也不要启动后随意升级 torch、transformers 或 vLLM。

驱动安装涉及操作系统、CPU 架构和服务器固件包；应从华为适配该整机的安装包按厂商步骤部署，重启后再次运行 `npu-smi info`。本文不提供脱离机型的通用驱动安装命令。

### 3.3 拉镜像并锁定 digest

两台执行：

```bash
docker pull quay.io/ascend/vllm-ascend:v0.30.0rc2
docker image inspect quay.io/ascend/vllm-ascend:v0.30.0rc2 \
  --format '{{.Architecture}} {{json .RepoDigests}}'
```

确认两台架构和 RepoDigest 一致，将输出记入部署记录。正式部署时，把配置中的 `IMAGE` 换成实际查询到的 `quay.io/ascend/vllm-ascend@sha256:...`。本文不预填未经拉取确认的 digest。

离线场景可在同架构联网服务器保存镜像，然后复制并校验归档文件：

```bash
docker save quay.io/ascend/vllm-ascend:v0.30.0rc2 -o vllm-ascend-rc2.tar
sha256sum vllm-ascend-rc2.tar > vllm-ascend-rc2.tar.sha256
# 目标机收到两个文件后执行
sha256sum -c vllm-ascend-rc2.tar.sha256
docker load -i vllm-ascend-rc2.tar
```

离线 load 后 RepoDigest 可能不保留，需同时核对镜像 ID、归档校验值及原始来源记录。

## 4. 网络检查：先通信，后模型

### 4.1 业务/控制网络

node0：

```bash
ping -c 3 10.157.127.8
ip route get 10.157.127.8
ss -lntup
```

node1 执行反向检查：

```bash
ping -c 3 10.157.127.7
ip route get 10.157.127.7
ss -lntup
```

预期 node0 到 10.157.127.8 的路由使用 `dev bond1 src 10.157.127.7`，node1 到 10.157.127.7 使用 `dev bond1 src 10.157.127.8`。如实际输出不符，先核对路由与 bond 配置，再启动引擎。这里检查的是业务/控制网，NPU RoCE 地址仍按第 4.2 节逐卡核验。

允许节点间分布式运行所需的业务网络连接：7000 是客户端 API，13399 是本手册固定的 DP RPC 端口；后端可能使用其他 rendezvous/动态端口，不能只开放这两个端口就宣称网络完整。按实际版本的端口分配和日志配置防火墙；专用集群网络可在两节点 IP 间开放所需互访，API 只允许业务侧来源。不要关闭整台服务器的防火墙来长期运行。

若配置代理，确保节点 IP 与 localhost 走直连；部署脚本会在容器内去掉 HTTP 代理变量，避免内部分布式连接绕到代理。

### 4.2 NPU RoCE 网络

先检查工具帮助和每卡现状：

```bash
HCCN=/usr/local/Ascend/driver/tools/hccn_tool
"$HCCN" -h
for dev in {0..7}; do
  echo "NPU $dev"
  "$HCCN" -i "$dev" -ip -g
  "$HCCN" -i "$dev" -link -g
  "$HCCN" -i "$dev" -net_health -g
done
```

**必须逐卡单独检查 `-link -g`，预期所有参与跨机通信的端口返回 `link status: UP`。** `-net_health -g` 的 `Init` 不是物理链路 UP/DOWN 的输出，不能用它替代 link 查询，也不能仅据 Init 判定网口 DOWN。[华为环境检查说明](https://www.hiascend.com/doc_center/source/zh/mindx-dl/60rc2/faultdiag/fdug/MindX%20DL%206.0.RC2%20%E6%95%85%E9%9A%9C%E8%AF%8A%E6%96%AD%E7%94%A8%E6%88%B7%E6%8C%87%E5%8D%97.pdf)分别给出了 `net health status: Init` 和 `link status: UP` 示例。

最新用户输出：node0 的 8 个 NPU 地址为 `192.168.200.11`～`.18`，node1 为 `192.168.200.21`～`.28`，掩码均为 `255.255.255.0`，net_health 均为 Init。若输出确实按 0～7 顺序采集，可据此登记卡号；尚未收到 link 查询结果，物理链路状态仍未验收。这些为 NPU 地址，业务网继续使用 `10.157.127.7/.8` 和 `bond1`。

若有 DOWN，先读取该卡光模块信息 `hccn_tool -i <卡号> -optical -g`，结合物理接线及对端端口检查；不要在 GLM 运行期间直接重配网口或重启设备。全部 UP 后还需验证实际对端 NPU 的可达性及 HCCL collective，UP 本身不代表跨机通信验收完成。直连时按实际接线配对，不能仅凭末位数字假设 `.11` 一定连接 `.21`。

工具参数以本机 HDK 帮助为准。逐卡登记本端地址、实际物理对端和端口；背靠背接线不能假定一定是 0→0、1→1。

下面只是一条链路的检查模板，将地址换成该卡的真实对端：

```bash
HCCN=/usr/local/Ascend/driver/tools/hccn_tool
"$HCCN" -i 0 -netdetect -s address 10.20.0.2
"$HCCN" -i 0 -ping -g address 10.20.0.2
```

两端、所有使用链路都检查，不能只测 0 号卡。NPU 口不要仅用 Linux `ping` 判断。已有集群不应照抄示例改 IP、MTU 或网关；新集群按整机组网指南配置物理接线、IP、MTU 和交换机 RoCE 参数。

模型启动前，使用与当前 HDK/CANN 匹配的 HCCL test 工具进行跨 16 卡的 collective 检查，至少覆盖 all-reduce 与 all-gather，保存 rank 映射、结果及带宽。具体构建和调用由该版本工具说明决定，不混用其他版本生成的 rank table。单卡探活成功只证明基础链路，不代表集合通信或 MC2 可用。

## 5. 准备权重并检查一致性

### 5.1 使用已下载的 Eco-Tech W8A8 发布包

本次部署使用你确认的 ModelScope 仓库：

- 仓库 ID：`Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8`
- [仓库页面](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8)
- 第一台（910B-1）已确认模型位于 `/data/models/DeepSeek-V4.1-Flash-1017-w8a8`，与附带配置的 `MODEL_PATH` 一致，无需改路径或重新下载。第二台需准备同一绝对路径并校验文件一致。目录存在不等于分片及组件完整，仍需执行第 5.2 节检查。
- 加载配置继续以 `--quantization ascend` 为基线；仓库名不能替代量化配置、索引完整性和运行时兼容性检查。

**你已经下载模型，无需为更新文档重新下载。** 先保留原下载日志及本地元数据，记录实际下载版本、日期和文件校验清单。若需要给第二台下载或补齐文件，可使用下列 ModelScope 命令；不要把 ModelScope 仓库 ID 直接传给 `hf download`。

```bash
# 在独立下载环境执行；先确认该客户端支持以下参数。
modelscope download --help
export W8A8_REPO='Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8'
export MODEL_PATH=/data/models/DeepSeek-V4.1-Flash-1017-w8a8
modelscope download --model "$W8A8_REPO" --local_dir "$MODEL_PATH"
```

此命令未固定 revision，获取的是执行时的默认版本，不能用来证明与此前下载完全一致。需要精确复现时，使用仓库实际存在、且当前客户端支持的版本标识：

```bash
# W8A8_REV 须先设置为你已核实的仓库版本；不预填虚构版本号。
: "${W8A8_REV:?请先设置实际核实的仓库版本}"
modelscope download --model "$W8A8_REPO" \
  --revision "$W8A8_REV" --local_dir "$MODEL_PATH"
```

命令依据：[ModelScope 官方 CLI 文档](https://github.com/modelscope/modelscope/blob/master/docs/source/command.md)。若两台此前独立下载，应比较实际文件校验值，不能仅比较仓库名或默认分支名。

从下载日志、仓库说明及本地文件继续确认：源模型版本、量化配置/recipe、tokenizer/encoding 文件、视觉和 DSpark draft 组件、是否含 Engram 及其存储要求。本文尚未读取该仓库模型卡，不声明其分片数量、精确体积或组件必然齐全；按第 5.2 节检查，并在启用 DSpark 前确认匹配 draft 已包含。

[DeepSeek 官方原始模型](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017)仅作为源模型和编码协议参考；服务模型目录指向本次 Eco-Tech W8A8 下载目录。

### 5.2 同步与校验

#### 5.2.1 两台独立 ModelScope 下载：优先对照仓库验证

你已说明两台均使用 `modelscope download` 独立下载，因此不需要默认同步模型。请在两台分别使用下载时的同一 Python/ModelScope 环境执行下面的只读检查，获取仓库文件清单、比较本地大小并逐文件计算 SHA256；不调用下载、不修改模型文件、不占 NPU，但会产生完整磁盘读取负载。需要访问 ModelScope 网络。

默认比较 `master` 当前版本。如原下载指定了版本，先 `export W8A8_REV='实际下载版本'`；原版本未知时，结果只能说明是否与查询时的 master 清单一致。版本更新也会造成缺失或哈希不同，不能立即判定为下载损坏。两台应使用同一清单对应的版本。

```bash
python3 -u - <<'PY'
import hashlib
import os
import re
import sys
from pathlib import Path
from modelscope.hub.api import HubApi

root = Path('/data/models/DeepSeek-V4.1-Flash-1017-w8a8').resolve()
repo = 'Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8'
revision = os.environ.get('W8A8_REV', 'master')
print('仓库:', repo, '比较版本:', revision, flush=True)
files = HubApi().get_model_files(repo, revision=revision, recursive=True)
files = [f for f in files if f.get('Type') == 'blob']
if not files:
    sys.exit('未获取到仓库文件清单，不能判定通过')
passed = failed = unverified = 0
for n, item in enumerate(files, 1):
    name = item['Path']
    path = (root / name).resolve()
    if root not in path.parents:
        sys.exit('异常仓库路径: ' + name)
    prefix = f'[{n}/{len(files)}] {name}'
    if not path.is_file():
        print(prefix, 'MISSING', flush=True)
        failed += 1
        continue
    size = item.get('Size')
    if size is None or not re.fullmatch(r'[0-9]+', str(size)):
        print(prefix, 'UNVERIFIED: 仓库未提供有效大小', flush=True)
        unverified += 1
        continue
    if path.stat().st_size != int(size):
        print(prefix, 'SIZE_MISMATCH', path.stat().st_size, '!=', size, flush=True)
        failed += 1
        continue
    expected = str(item.get('Sha256') or '').lower()
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        print(prefix, 'SIZE_OK / UNVERIFIED: 无有效仓库 SHA256', flush=True)
        unverified += 1
        continue
    print(prefix, '正在读取并计算 SHA256...', flush=True)
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() == expected:
        passed += 1
        print('  OK', flush=True)
    else:
        failed += 1
        print('  HASH_MISMATCH', flush=True)
print(f'汇总: SHA256通过={passed}, 失败={failed}, 未完成哈希验证={unverified}')
sys.exit(1 if failed else 2 if unverified else 0)
PY
```

结果说明：`OK` 为大小与仓库 SHA256 均一致；`MISSING`、`SIZE_MISMATCH`、`HASH_MISMATCH` 为对应文件未匹配；`UNVERIFIED` 表示仓库未提供足够元数据，不能记为完整验证通过。退出码 0 表示 API 返回清单内文件全部通过，1 表示存在不匹配，2 表示有文件尚未完成哈希验证。API/网络失败也不算通过。API 清单不包含的额外本地文件不由本命令验证；它也不证明量化质量或运行时兼容性。

若缺少 `modelscope` 模块，请切换到原下载环境的 Python，不必为校验升级服务容器依赖。SDK 不支持相应接口或字段时保留报错，不应跳过检查后宣称通过。接口与 `Sha256` 字段参考：[ModelScope SDK 文件清单接口](https://github.com/modelscope/modelscope/blob/v1.31.0/modelscope/hub/api.py)、[哈希字段定义](https://github.com/modelscope/modelscope/blob/v1.31.0/modelscope/hub/constants.py)。该代码已做语法检查，尚未在你的 SDK 及该仓库上执行。

#### 5.2.2 可选：模型同步与两机一致性检查

两台独立下载且仓库校验通过时，无需执行 rsync。以下只用于第二台缺文件时的受控同步或额外一致性检查。由第一台本地生成的哈希不替代上一节的仓库校验。若比较整个目录，ModelScope 下载元数据也可能因下载过程不同而不同，需区分模型文件与缓存元数据。

第一台目录已确认存在；先完成其结构与文件校验。若第二台尚未下载，可在来源文件检查通过后从 node0 同步到 node1，保留源目录结尾的 `/`。若第二台已经下载，先比较校验清单，无需重复下载或同步：

```bash
ssh root@10.157.127.8 'mkdir -p /data/models/DeepSeek-V4.1-Flash-1017-w8a8'
rsync -aH --partial --info=progress2 \
  /data/models/DeepSeek-V4.1-Flash-1017-w8a8/ \
  root@10.157.127.8:/data/models/DeepSeek-V4.1-Flash-1017-w8a8/
```

在来源可信的前提下，生成全文件清单；大文件哈希需要时间。优先验证发布者提供的清单，自己生成的哈希只能证明复制一致，不能证明下载源可信。

```bash
cd /data/models/DeepSeek-V4.1-Flash-1017-w8a8
find . -type f ! -name SHA256SUMS.local -print0 | sort -z | \
  xargs -0 sha256sum > SHA256SUMS.local
scp SHA256SUMS.local root@10.157.127.8:/data/models/DeepSeek-V4.1-Flash-1017-w8a8/
# node1 在同一模型目录执行
sha256sum -c SHA256SUMS.local
```

两端运行以下结构检查（只检查索引及文件存在，不验证张量内容或量化语义）：

```bash
python3 - <<'PY'
import json
from pathlib import Path
root = Path('/data/models/DeepSeek-V4.1-Flash-1017-w8a8').resolve()
config = json.loads((root / 'config.json').read_text())
print('model_type:', config.get('model_type'))
print('architectures:', config.get('architectures'))
print('quantization_config:', config.get('quantization_config'))
indexes = list(root.rglob('*.safetensors.index.json'))
assert indexes, '没有 safetensors 索引，需核对发布包结构'
for index in indexes:
    weight_map = json.loads(index.read_text()).get('weight_map', {})
    assert weight_map, f'空索引: {index}'
    for name in set(weight_map.values()):
        target = (index.parent / name).resolve()
        assert target.is_relative_to(root), f'索引越界: {name}'
        assert target.is_file() and target.stat().st_size > 0, f'缺失/空分片: {target}'
    print(index.relative_to(root), 'files:', len(set(weight_map.values())))
assert not list(root.rglob('*.incomplete')), '存在未完成下载文件'
print('索引结构检查通过；仍须验证发布清单和 Ascend 量化格式')
PY
```

检查量化说明文件及 DSpark 组件是否齐全。不能把单一分片数量当作完整性证明。模型卡明确采用专用编码协议，不应随手补旧版 Jinja chat template；对应 tokenizer 与解析器必须来自配套运行时。[官方 prompt encoding 说明](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017)

## 6. 准备统一部署文件

两台统一使用 `/data/dp-v41-flash` 存放部署文件。第一台已确认该目录存在且有 `cluster.env`，无需重建或覆盖已有配置；第二台准备相同目录。将下面四个文件放在该目录；本手册附带的 `deploy-kit` 中也提供同内容文件。两台共用脚本，只修改 `cluster.env` 的节点字段。

宿主部署目录 `/data/dp-v41-flash` 由创建容器脚本自动挂载为容器内 `/deploy`，因此后续容器内命令仍使用 `/deploy/serve.sh`、`/deploy/cluster.env` 等路径，不需要改为宿主路径。`MODEL_PATH` 继续指向 `/data/models/DeepSeek-V4.1-Flash-1017-w8a8`；日志按当前配置仍写到宿主 `/data/dsv41/logs`。

目录中最终应有 `cluster.env`、`create-container.sh`、`serve.sh`、`patch-allgather.py`。已有 `cluster.env` 保留并核对节点字段，不能将 node0 的配置原样覆盖到 node1。

### 6.1 cluster.env

```bash
# FILE: cluster.env
# node0（910B-1）配置；业务网地址已按用户现场信息填写。
# 两机 IMAGE、MODEL_PATH 和全局参数必须相同。
NODE_RANK=0
NODE0_IP=10.157.127.7
LOCAL_IP=10.157.127.7
NIC_NAME=bond1
IMAGE=quay.io/ascend/vllm-ascend:v0.30.0rc2
MODEL_PATH=/data/models/DeepSeek-V4.1-Flash-1017-w8a8
LOG_DIR=/data/dsv41/logs
# 下行为文档占位示例；配套 env 已生成随机密钥，两台使用相同值。
VLLM_API_KEY='请替换为你设置的同一密钥'
# 默认不打补丁；仅确认 NPU RoCE 双机直连且需要该规避时改为 1。
BACK_TO_BACK=0
# 初次部署先使用较短上下文和较少并发，验收后逐级调整。
MAX_MODEL_LEN=32768
MAX_NUM_SEQS=4
MAX_BATCHED_TOKENS=4096
MEMORY_UTIL=0.90
MODEL_RUNNER_V2=1
# 仅在发布包确认含匹配 draft 组件时设为 1；基线使用 DSpark。
ENABLE_DSPARK=1
```

node1（910B-2）将附带的 `cluster.node1.env.example` 复制为该机的 `cluster.env`；其节点字段应为：

```bash
NODE_RANK=1
NODE0_IP=10.157.127.7
LOCAL_IP=10.157.127.8
NIC_NAME=bond1
```

两台的 `NODE0_IP` 都为 `10.157.127.7`，只有本机 `LOCAL_IP` 与 `NODE_RANK` 不同；`NIC_NAME` 两台均为 `bond1`。若无完整 draft 产物，先两机同时设 `ENABLE_DSPARK=0` 做加载诊断；这种变更需要重新验收性能及质量。

API 密钥：配套 `cluster.env` 与 `cluster.node1.env.example` 已写入同一个随机 `VLLM_API_KEY`；上方正文只展示占位值，不包含真实密钥。不要把正文占位值用于部署。你已有服务器配置时，仅添加该密钥字段并更新 serve.sh，不必覆盖原有节点或调优参数。两台使用相同密钥。可执行 `chmod 600 /data/dp-v41-flash/cluster.env` 限制配置文件读取权限。

启动脚本在 source 配置后检查密钥非空，再 `export VLLM_API_KEY`；vLLM 0.30.0 会读取它启用认证，不需要把密钥放进 `--api-key` 参数。参考：[认证注册逻辑](https://github.com/vllm-project/vllm/blob/v0.30.0/vllm/entrypoints/serve/middleware/register.py)。修改密钥后须重启引擎才能生效；后台启动命令保持第七节的方式。

### 6.2 create-container.sh

此版本恢复为与原文接近的逐行 `docker run`，没有 Bash 数组和设备循环。它使用已有镜像创建容器；不是构建镜像。两台都在 `/data/dp-v41-flash` 执行 `bash create-container.sh`，从各自的 `cluster.env` 读取 IMAGE、NODE_RANK、MODEL_PATH、LOG_DIR。

与原文的差异逐项说明：

| 项目 | 当前写法与原因 |
|---|---|
| 容器名 | 保留本手册已统一的 `dsv41-node0` / `dsv41-node1`，由 NODE_RANK 选择；后续 docker exec/stop 用同一名称 |
| 模型目录 | MODEL_ROOT=/data/models，挂载整个模型根目录，与原文挂载方式一致 |
| 日志目录 | 从 cluster.env 的 LOG_DIR 读取，默认 /data/dsv41/logs，容器内仍映射到 /root/logs |
| 部署文件 | 增加 /data/dp-v41-flash:/deploy:ro，后续无需 docker cp 即可访问脚本与配置 |
| 删除旧容器 | 不自动执行 docker rm -f；同名容器存在时由 Docker 报错，需要重建时按第 11 节明确停止并删除 |
| 共享内存 | 恢复原文 --ipc=host，共享宿主 IPC；不再使用上一版独立 512GB /dev/shm 配置 |

`--ipc=host` 使用宿主 IPC，因此此版本不叠加 `--shm-size=512g`；它不表示替宿主设置了 512GB 共享内存。创建前两机分别执行 `df -h /dev/shm` 查看宿主共享内存容量。[Docker IPC 模式说明](https://docs.docker.com/reference/cli/docker/container/run/#ipc-settings---ipc)

```bash
# FILE: create-container.sh
#!/usr/bin/env bash
# 两台共用此脚本，节点编号从各自的 cluster.env 读取。
set -euo pipefail
cd /data/dp-v41-flash
source ./cluster.env

# NODE_RANK=0 时名称为 dsv41-node0，=1 时为 dsv41-node1。
CONTAINER_NAME="dsv41-node${NODE_RANK}"
MODEL_ROOT=/data/models
mkdir -p "$LOG_DIR"
test -f "$MODEL_PATH/config.json"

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
  -v /data/dp-v41-flash:/deploy:ro \
  "$IMAGE" \
  sleep infinity

echo "container $CONTAINER_NAME started on $HOSTNAME"
```

最后的 `sleep infinity` 只保持容器运行；模型服务仍按第 7 节单独启动。驱动与模型挂载沿用原文的读写形式；`/deploy:ro` 表示容器不能经该挂载修改部署文件。

### 6.3 patch-allgather.py（可选，默认跳过）

“背靠背”指两台机器的 NPU RoCE 端口用光纤/线缆直接互连，不经过交换机，不是机内背板。若 NPU 端口通过 RoCE 交换机互联，先使用原镜像、不应用此补丁，保持两台 `BACK_TO_BACK=0`。业务网 bond1 的接线方式不能单独证明 NPU RoCE 拓扑。

该补丁强制 MoE 专家通信选择 ALLGATHER，绕开特定直连环境的 MC2 路径；它不是通用性能优化，不会将普通以太网变成可用的 RoCE 网络，也不能修复端口 DOWN。


[上游 issue #7606](https://github.com/vllm-project/vllm-ascend/issues/7606)记录 A2 背靠背 MC2 限制及 ALLGATHER 临时规避，最初报告的模型是 MiniMax。它不是针对所有 DeepSeek 通信错误的通用修复。

下面的补丁定位已安装插件中的 `select_moe_comm_method`，检查 AST 结构、备份原文件，强制该函数的最终通信选择为 ALLGATHER。它保留非 MoE 提前返回；补丁只在确认背靠背且该版本仍需要规避时使用。与全文件字符串替换相比，源码结构变化时会停止。

```python
# FILE: patch-allgather.py
import ast
import importlib.util
from pathlib import Path

spec = importlib.util.find_spec('vllm_ascend')
if not spec or not spec.submodule_search_locations:
    raise SystemExit('找不到 vllm_ascend')
path = Path(next(iter(spec.submodule_search_locations))) / 'ascend_forward_context.py'
source = path.read_text()
marker = '# local-back-to-back-allgather-workaround'
if marker in source:
    print('already-patched:', path)
    raise SystemExit(0)
module = ast.parse(source)
functions = [n for n in module.body if isinstance(n, ast.FunctionDef)
             and n.name == 'select_moe_comm_method']
if len(functions) != 1:
    raise SystemExit('函数结构不匹配；拒绝修改')
function = functions[0]
last = function.body[-1]
if not (isinstance(last, ast.Return) and isinstance(last.value, ast.Name)
        and last.value.id == 'moe_comm_type'):
    raise SystemExit('最终返回值不匹配；拒绝修改')
lines = source.splitlines(keepends=True)
indent = ' ' * last.col_offset
lines.insert(last.lineno - 1,
             f'{indent}{marker}\n{indent}moe_comm_type = MoECommType.ALLGATHER\n')
updated = ''.join(lines)
compile(updated, str(path), 'exec')
backup = path.with_suffix('.py.before-allgather')
if backup.exists():
    raise SystemExit('已有备份且当前文件无补丁标记，请人工核对')
backup.write_text(source)
path.write_text(updated)
print('patched:', path)
print('backup:', backup)
```

若已经运行过补丁，将 `BACK_TO_BACK` 改回 0 只会阻止后续执行，不会撤销已有源码修改。回到原版需要在停止相关服务后恢复备份并重启引擎，或使用未修改的基础镜像重建该服务容器；不要在运行中的引擎上直接切换。

源码核对入口：[rc2 通信选择实现](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.30.0rc2/vllm_ascend/ascend_forward_context.py)。补丁修改的是容器可写层，删除/重建容器后须重新检查及应用；生产可在验收后将改动做进带版本的内部镜像。

### 6.4 serve.sh

并行参数来自官方 A2 多节点模式，修改为两节点；其他开关是本手册的可调环境项。**DP 缩减不是对硬件容量的官方保证。** [官方 A2 配置](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.30.0rc2/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md)

```bash
# FILE: serve.sh
#!/usr/bin/env bash
set -euo pipefail
source /deploy/cluster.env
# vLLM 原生读取此环境变量；缺失或为空时拒绝启动。
: "${VLLM_API_KEY:?请在 cluster.env 中设置非空 VLLM_API_KEY}"
export VLLM_API_KEY
[[ "$NODE_RANK" == 0 || "$NODE_RANK" == 1 ]]
[[ -f "$MODEL_PATH/config.json" ]]
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY all_proxy
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export ASCEND_RT_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export VLLM_USE_V2_MODEL_RUNNER="$MODEL_RUNNER_V2"
export VLLM_ENGINE_READY_TIMEOUT_S=36000
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=3000
if [[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ]]; then
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
fi
args=(serve "$MODEL_PATH" --host 0.0.0.0 --port 7000
      --served-model-name deepseek-v4.1-flash-1017
      --data-parallel-address "$NODE0_IP" --data-parallel-rpc-port 13399
      --data-parallel-size 2 --data-parallel-size-local 1
      --tensor-parallel-size 8 --enable-expert-parallel
      --max-model-len "$MAX_MODEL_LEN" --max-num-seqs "$MAX_NUM_SEQS"
      --max-num-batched-tokens "$MAX_BATCHED_TOKENS"
      --gpu-memory-utilization "$MEMORY_UTIL" --block-size 128
      --quantization ascend --tokenizer-mode deepseek_v41
      --reasoning-parser deepseek_v41 --tool-call-parser deepseek_v41
      --enable-auto-tool-choice --trust-remote-code
      --safetensors-load-strategy lazy
      --model-loader-extra-config '{"enable_multithread_load":true,"num_threads":128}'
      --additional-config '{"enable_cpu_binding":true,"ascend_compilation_config":{"enable_npugraph_ex":false,"enable_static_kernel":false}}'
      --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY"}')
if [[ "$NODE_RANK" == 1 ]]; then
  args+=(--headless --data-parallel-start-rank 1)
fi
if [[ "$ENABLE_DSPARK" == 1 ]]; then
  args+=(--speculative-config '{"method":"dspark","num_speculative_tokens":5,"enforce_eager":true}')
fi
exec vllm "${args[@]}"

```

注意：3000 秒是引擎执行超时配置，不等于网络超时、HCCL 超时或反向代理超时。增大它不能修复链路故障。

## 7. 按现有三个文件创建容器并启动

两台统一使用宿主目录 `/data/dp-v41-flash`。第一台已提供如下目录清单，第二台按同样结构准备：

```text
/data/dp-v41-flash/
├── cluster.env
├── create-container.sh
└── serve.sh
```

本节按这三个文件执行，不要求 `patch-allgather.py`。默认两台 `BACK_TO_BACK=0`；仅在确认 NPU RoCE 直连且需要第 6.3 节的临时规避时，再单独处理补丁。

宿主 `/data/dp-v41-flash` 应由 `create-container.sh` 挂载到容器内 `/deploy`。因此宿主创建命令使用 `/data/dp-v41-flash`，容器启动命令使用 `/deploy/serve.sh`。本节容器名与第 6.2 节一致：第一台 `dsv41-node0`，第二台 `dsv41-node1`。

### 7.1 两台分别核对文件与节点配置

在两台宿主机分别执行：

```bash
cd /data/dp-v41-flash
ls -l cluster.env create-container.sh serve.sh
bash -n cluster.env
bash -n create-container.sh
bash -n serve.sh
source ./cluster.env
printf 'NODE_RANK=%s\nNODE0_IP=%s\nLOCAL_IP=%s\nNIC_NAME=%s\nMODEL_PATH=%s\nLOG_DIR=%s\n' \
  "$NODE_RANK" "$NODE0_IP" "$LOCAL_IP" "$NIC_NAME" "$MODEL_PATH" "$LOG_DIR"
test -f "$MODEL_PATH/config.json"
```

预期节点字段如下；不要把第一台的 `cluster.env` 原样复制给第二台：

| 字段 | 第一台 910B-1（node0） | 第二台 910B-2（node1） |
|---|---|---|
| NODE_RANK | 0 | 1 |
| NODE0_IP | 10.157.127.7 | 10.157.127.7 |
| LOCAL_IP | 10.157.127.7 | 10.157.127.8 |
| NIC_NAME | bond1 | bond1 |
| MODEL_PATH | /data/models/DeepSeek-V4.1-Flash-1017-w8a8 | 同左 |
| LOG_DIR | /data/dsv41/logs | 同左 |

`bash -n` 无输出表示语法检查通过；它不能证明运行参数或权重完整。若任一步报错，先处理该项。两台模型仍应按第 5.2 节校验。

上下文与并发以你服务器现有 `cluster.env` 为准：若要对齐原文，设置 `MAX_MODEL_LEN=1048576`、`MAX_NUM_SEQS=32`；资料包之前的首次验收配置为 32768 / 4。两者不同，不要混淆；本次仅修改第七节，不自动替你切换参数。

### 7.2 切换前停止 GLM，再分别创建容器

切换窗口先停止新请求并等待已有请求结束。你已确认届时会停止两台 GLM 容器。在各自宿主机执行以下模板，将尖括号内容替换为本机真实容器名后再运行：

```bash
docker stop -t 60 <本机GLM容器名>
npu-smi info
```

确认 GLM worker 已退出、HBM 占用明显下降后，在两台分别创建容器：

```bash
cd /data/dp-v41-flash
bash create-container.sh
```

若同名容器已经存在，本手册的创建脚本不会自动删除它。先确认该容器用途；需要重建时按第 11 节停止并删除对应的 DeepSeek 容器，保留 GLM 容器用于回滚。仅修改容器的设备/挂载参数不能靠 `docker start` 应用，需要重建容器。

### 7.3 第一台检查容器环境和挂载

在第一台 910B-1 执行：

```bash
docker exec dsv41-node0 ls -l /deploy/cluster.env /deploy/serve.sh
docker exec dsv41-node0 test -r /data/models/DeepSeek-V4.1-Flash-1017-w8a8/config.json
docker exec dsv41-node0 npu-smi info
docker exec dsv41-node0 python3 -c \
  'import torch,torch_npu; print(torch.__version__,torch_npu.__version__); print("NPU count:",torch.npu.device_count())'
docker exec dsv41-node0 python3 -m pip show vllm vllm-ascend
```

### 7.4 第二台检查容器环境和挂载

在第二台 910B-2 执行：

```bash
docker exec dsv41-node1 ls -l /deploy/cluster.env /deploy/serve.sh
docker exec dsv41-node1 test -r /data/models/DeepSeek-V4.1-Flash-1017-w8a8/config.json
docker exec dsv41-node1 npu-smi info
docker exec dsv41-node1 python3 -c \
  'import torch,torch_npu; print(torch.__version__,torch_npu.__version__); print("NPU count:",torch.npu.device_count())'
docker exec dsv41-node1 python3 -m pip show vllm vllm-ascend
```

两机都应识别 8 卡，镜像与包版本应符合固定基线。若 `/deploy/serve.sh` 不存在，核对创建脚本是否包含 `-v /data/dp-v41-flash:/deploy:ro`，以及是否已用正确挂载重建容器。若模型 config 不可读，核对模型目录挂载。

CLI 参数需要进一步确认时，在相应节点执行 `docker exec dsv41-node0 vllm serve --help=all` 或 `docker exec dsv41-node1 vllm serve --help=all`。不要通过随意删掉报错参数拼凑启动。

### 7.5 后台启动：先第一台，再第二台

#### 当前在用：新版 `v0.32.0rc1`（`dsv41-032-node0` / `dsv41-032-node1`）

新版使用 `/data/dp-v41-flash-032/start-engine.sh` 统一拉起，内部通过 `docker exec -d` 执行容器内 `/deploy/serve-bg.sh`（经 `logsplit.py` 按天切分日志），并自带防重复启动、DSpark 门禁与补丁校验。

如需要重启或清理崩溃残留的 `<defunct>` 进程，先在两台优雅停引擎并按需重启容器：

```bash
# 第一台 910B-1
cd /data/dp-v41-flash-032 && bash stop-engine.sh
docker restart -t 5 dsv41-032-node0
```

```bash
# 第二台 910B-2
cd /data/dp-v41-flash-032 && bash stop-engine.sh
docker restart -t 5 dsv41-032-node1
```

两台容器均运行后，**先第一台执行，返回后立刻在第二台执行**（不要等待第一台 API ready 才启动第二台）：

```bash
# 第一台 910B-1
cd /data/dp-v41-flash-032
bash start-engine.sh
```

```bash
# 第二台 910B-2
cd /data/dp-v41-flash-032
bash start-engine.sh
```

`start-engine.sh` 返回仅表示后台命令已提交，不代表模型就绪；容器主进程仍是 `sleep infinity`，`docker ps` 显示 `Up` 不代表 vLLM 引擎存活，停止或重启容器后也不会自动恢复引擎，须重新执行 `bash start-engine.sh`。

<details>
<summary>历史归档：旧版 v0.30.0rc2（dsv41-node0 / dsv41-node1，已停用，仅回滚时参考）</summary>

使用 `docker exec -d` 让引擎在容器内后台运行；将标准输出和错误输出直接追加到 `/root/logs` 下的文件（宿主 `LOG_DIR`，默认 `/data/dsv41/logs`）。切换旧版前须先停止新版容器 `dsv41-032-node0/1`，避免抢卡。

```bash
# 第一台 910B-1（旧版容器 dsv41-node0）
cd /data/dp-v41-flash
source ./cluster.env
mkdir -p "$LOG_DIR"
docker exec dsv41-node0 test -d /root/logs
docker exec -d dsv41-node0 bash -c \
  'exec bash /deploy/serve.sh >> /root/logs/serve-node0.log 2>&1'
```

```bash
# 第二台 910B-2（旧版容器 dsv41-node1）
cd /data/dp-v41-flash
source ./cluster.env
mkdir -p "$LOG_DIR"
docker exec dsv41-node1 test -d /root/logs
docker exec -d dsv41-node1 bash -c \
  'exec bash /deploy/serve.sh >> /root/logs/serve-node1.log 2>&1'
```

</details>

### 7.6 查看日志并验证就绪

以下 `tail -f` 只用于查看日志，按 Ctrl+C 退出查看或关闭终端都不会停止后台推理服务。

#### 当前在用：新版 `v0.32.0rc1` 按天切分日志

新版日志位于子目录 `/data/dsv41/logs/serve-node0/` 与 `/data/dsv41/logs/serve-node1/`，`current.log` 软链始终指向当天日志（不要误看根目录下已停用的旧版 `serve-node0.log` / `serve-node1.log`）。注意容器内日志行时间戳为 **UTC**（+8 小时为北京时间）。

第一台 910B-1：

```bash
tail -n 100 -f /data/dsv41/logs/serve-node0/current.log
```

第二台 910B-2：

```bash
tail -n 100 -f /data/dsv41/logs/serve-node1/current.log
```

> 刚重启服务时建议改用 `tail -n 0 -f`，跳过今天早前的旧日志只看本次启动输出。查看历史按天文件使用 `ls -lt /data/dsv41/logs/serve-node0/`（node1 对应 `serve-node1/`）。

在第一台或第二台另开终端，确认进程在跑并访问第一台 `64` 段业务地址检查 API（注意 `source` 新版目录 `/data/dp-v41-flash-032/cluster.env`）：

```bash
# 确认进程存活（非历史残留日志）
docker exec dsv41-032-node0 ps -ef | grep -E 'vllm|ApiServer|EngineCore'

# 检查健康与模型列表
export SERVICE_URL=http://10.157.64.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" --max-time 5 -o /dev/null -w 'HTTP %{http_code}\n' "$SERVICE_URL/health"
curl -fsS -H "Authorization: Bearer $VLLM_API_KEY" --max-time 5 "$SERVICE_URL/v1/models"
```

启动未完成时连接失败不等于确认启动故障；同时查看两端加载和编译进度。如果 worker 已退出或出现 Traceback，则先定位首个错误。`/health` 正常返回、`/v1/models` 包含 `deepseek-v4.1-flash-1017` 后，再执行第 8 节功能验收。headless 的第二台不是客户端 API 入口。

## 8. 功能验收

### 8.0 验证 API 密钥生效

以下命令在两台服务器任一台执行。未带密钥请求 `/v1/models` 应为 401；带正确密钥应为 200。`/health` 在该版本不要求密钥，因此不能以 health 返回 200 作为认证生效证明。[认证中间件源码](https://github.com/vllm-project/vllm/blob/v0.30.0/vllm/entrypoints/serve/middleware/authenticate.py)

```bash
export SERVICE_URL=http://10.157.64.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"
# 故意不带认证头，预期 HTTP 401
curl -sS --max-time 10 -o /dev/null -w 'HTTP %{http_code}\n' \
  "$SERVICE_URL/v1/models"
# 带正确认证头，预期 HTTP 200
curl -sS --max-time 10 -o /dev/null -w 'HTTP %{http_code}\n' \
  -H "Authorization: Bearer $VLLM_API_KEY" "$SERVICE_URL/v1/models"
```

后续调用示例都通过 `source` 读取密钥；若在其他客户端机器测试，先在客户端设置相同的 `VLLM_API_KEY`，替换 source 那一行，不要把服务器完整配置复制给业务用户。认证不等于传输加密，外部访问按业务要求配置 TLS/网关。

### 8.1 文本与流式输出

在任一台服务器或能访问第一台业务地址的客户端执行。**每个测试命令块都先设置 SERVICE_URL**，不依赖其他终端中的变量。所有生成请求统一使用 `curl -N -fS --max-time 300`、多行 JSON、`max_tokens=1024`、`stream=true`。

数学与解释测试：

```bash
export SERVICE_URL=http://10.157.64.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"
curl -N -fS --max-time 300 "$SERVICE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $VLLM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4.1-flash-1017",
    "messages": [
      {
        "role": "user",
        "content": "请计算 17×23，并解释你的计算过程。"
      }
    ],
    "temperature": 0,
    "max_tokens": 1024,
    "stream": true
  }'
```

中文介绍测试：

```bash
export SERVICE_URL=http://10.157.64.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"
curl -N -fS --max-time 300 "$SERVICE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $VLLM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4.1-flash-1017",
    "messages": [
      {
        "role": "user",
        "content": "请用三句话介绍昇腾双机推理。"
      }
    ],
    "temperature": 0,
    "max_tokens": 1024,
    "stream": true
  }'
```

验收：数学结果为 391，解释与结果一致；中文连贯；流式响应按 `data: ...` 分块返回并正常以 `data: [DONE]` 结束；检查终止原因和两端日志。若输出预算被推理内容占用，检查 reasoning 相关字段并按需提高输出预算；不要仅根据 content 为空认定引擎失败。

`temperature=0` 用于便于复验的冒烟检查，业务采样应另行选择。`max_tokens` 是输出预算，不是 `max_model_len`；输入与输出须落在服务总上下文预算内。`-N` 关闭 curl 输出缓冲，使收到的流式数据及时显示。

若报 `URL rejected: No host part in the URL`，先确认当前终端执行过命令块第一行；可用 `printf '%s\n' "$SERVICE_URL"` 查看变量。此错误发生在客户端 URL 解析阶段，请求尚未发到服务端。

### 8.2 工具调用（同样使用流式请求）

```bash
export SERVICE_URL=http://10.157.64.7:7000
source /data/dp-v41-flash-032/cluster.env
: "${VLLM_API_KEY:?请先配置 API 密钥}"
curl -N -fS --max-time 300 "$SERVICE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $VLLM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "deepseek-v4.1-flash-1017",
    "messages": [
      {
        "role": "user",
        "content": "请调用 get_weather 查询北京天气。"
      }
    ],
    "temperature": 0,
    "max_tokens": 1024,
    "stream": true,
    "tool_choice": "auto",
    "tools": [
      {
        "type": "function",
        "function": {
          "name": "get_weather",
          "description": "查询指定城市天气",
          "parameters": {
            "type": "object",
            "properties": {
              "city": {
                "type": "string"
              }
            },
            "required": ["city"]
          }
        }
      }
    ]
  }'
```

流式工具调用应检查 `choices[].delta.tool_calls`，按 index 拼接各块中的函数名与 arguments，再解析完整 JSON 参数，并检查终止原因是否为 `tool_calls`；不能把每个 arguments 片段当作完整 JSON。此处不再按非流式响应的 `message.tool_calls` 字段验收。

这一请求只验收工具调用生成，服务器不会替你执行天气函数。完整业务还需客户端执行工具，再带着原 assistant 的完整 tool_calls 与匹配的 tool_call_id 回传 tool 消息，验证最终答复。

### 8.3 多模态（业务需要时）

先用发布者允许的本地小图片做 base64 data URL 请求，避免依赖服务端访问外网。验证图片描述、图中文字及图片与文本组合的问题。若报处理器/视觉权重缺失，核对完整量化包和镜像适配；不要用纯文本通过替代多模态验收。

如果目标仅是文本服务，可把多模态列为未验收功能，不应对外宣称支持。

## 9. 扩容到 1M 上下文并压测

### 9.1 分阶段调整

基线通过后，两机同时修改 `cluster.env`，按第 11 节停服务并重新启动：

| 阶段 | MAX_MODEL_LEN | MAX_NUM_SEQS | 目的 |
|---|---:|---:|---|
| 初始 | 32768 | 4 | 加载与短请求验证 |
| 中间 | 131072 / 262144 | 4 | 长 prefill、稳定性与内存 |
| 目标 | 1048576 | 4 | 单请求接近 1M 的边界验证 |
| 并发 | 业务目标长度 | 8 → 16 → 32 | 找业务可接受的容量与延迟 |

保持 `MAX_BATCHED_TOKENS=4096` 和其他参数不变，先一次只改一个维度。`MAX_NUM_SEQS=32` 是调度上限，并不承诺能同时容纳 32 个 1M 请求；batch token 限额也不等于单请求上下文长度。

长输入测试使用真实 tokenizer 统计最终聊天请求 token 数，预留聊天协议、图片和输出开销。不得用字符数、文件大小或固定“每个汉字几个 token”的估算冒充实际长度。记录 API `usage.prompt_tokens`、实际输出及终止原因。

为了验收“接近 1M”，可以将输入目标设在约 100 万 token 并预留输出；若精确测极限，逐步逼近服务总长度上限，避免输入本身已占满而输出无预算。请求返回 HTTP 200 只证明生成完成，仍须设计跨段检索/定位问题验证内容使用情况。

**`--max-model-len 1048576` 是服务配置，不是实测结论；KV 容量估计也不是长文本质量验收。**

### 9.2 测量规范

先预热，再测并发 1、2、4、8、16；每档请求数量要显著大于并发数，并使用相同输入/输出长度分布。每档至少记录：

- 成功/失败、HTTP 错误及引擎异常；
- TTFT P50/P95/P99、每输出 token 延迟、端到端延迟；
- 输出 tokens 总和、该档真实墙钟时间、输出吞吐；
- 两机 HBM、RAM、CPU、磁盘和通信链路状况；
- 固定前缀是否重复、是否命中缓存、实际 `usage` 和生成终止原因。

吞吐定义为 `本档成功请求输出 token 总数 / 本档墙钟时间`。并发请求时不能用各请求耗时之和替代墙钟时间。短上下文压测和长上下文容量测试应分别报告，不能把不同请求长度的结果直接对比。

可选使用镜像内的 `vllm bench serve`；先执行以下命令查看该固定版本支持的 backend、随机长度和并发参数，再生成符合你业务输入长度的压测命令：

```bash
docker exec dsv41-node0 vllm bench serve --help
```

接口、长度、并发配置以该版本帮助为准。客户端资源应足够，长文本构造和 tokenization 不应成为压测瓶颈。生产上线前补充你自己的长时间稳定性测试与领域精度评测，记录结果而不是沿用他人吞吐数字。

## 10. 常见故障排查

| 症状 | 先检查 | 处理顺序 |
|---|---|---|
| 节点等待、初始化卡住 | 两端首条异常、IP/NIC、DP 参数、node1 是否启动 | 确认 rank 0/1、DP2/local1/TP8 一致；再检查分布式端口和路由 |
| HCCL timeout / ret=4 | 逐卡链路、集合通信、物理拓扑 | 先修链路；背靠背且栈指向 MC2 再核对 ALLGATHER 补丁 |
| 561000 | 首个失败算子、上游日志和设备健康 | 错误码本身不唯一，不能看到它就断言必须补丁 |
| NPU OOM | 两端 HBM、失败阶段、KV 分配、权重布局 | 排除其他占用；降低并发/上下文；核对是否误用源权重；再评估容量 |
| CPU OOM / 容器内进程消失 | free、dmesg、cgroup 限额、加载线程 | 降低加载线程、查 Engram/RAM 需求，避免反复重启造成并发加载 |
| CPU binding/NUMA 错误 | lscpu、cpuset、容器允许的 CPU | 先验证 NUMA 和权限；双端临时关闭 enable_cpu_binding 对照 |
| unknown parser / tokenizer | pip show、镜像 digest、CLI 帮助 | 使用配套运行时，不能改成旧 deepseek_v3 解析器蒙混通过 |
| DSpark key/shape 不匹配 | draft 版本、索引、量化配置 | 修复权重组件；双端关闭 DSpark 可用于定位，但需重新验收 |
| undefined symbol / 算子缺失 | 驱动、CANN、torch_npu、插件、挂载 | 重新核对固定组合，排除宿主 toolkit 覆盖镜像 |
| 服务 ready 但外部不通 | 本机 health、绑定地址、节点防火墙、客户端路由 | 由本机→业务网逐层排查；node1 不应当作 API 入口 |
| 首次慢、后续正常 | 编译/捕获/磁盘加载、缓存命中 | 分开记录冷启动和热态性能；保持相同负载对比 |
| 长上下文超时 | 引擎是否仍有进度、代理/read timeout、客户端 timeout | 区分执行超时与网络超时，先测较短长度再递增 |
| 输出乱码/回答退化 | 权重完整性、源模型 revision、量化、Runner、DSpark | 建立固定问题集；一次关闭一个可选项对照，不以 health 代替质量 |

常用取证命令（在对应宿主机，按新版 `v0.32.0rc1` 路径）：

```bash
ls -lt /data/dsv41/logs/serve-node0/
tail -n 200 /data/dsv41/logs/serve-node0/current.log
grep -nE 'Traceback|ERROR|507034|561000|HCCL|Watchdog|shm_broadcast|runner|cache|OutOfMemory' \
  /data/dsv41/logs/serve-node0/current.log | tail -n 80
docker exec dsv41-032-node0 ps -ef
npu-smi info
free -h
df -h / /data
dmesg -T | tail -n 80
docker stats --no-stream dsv41-032-node0
```

如出现 `Watchdog` 超时或 `507034` / MC2 异常，对应堆栈和算子转储位于容器内 `/root/ascend/log/vllm_ascend/` 和 `/workspace/extra-info/data-dump/`（会占用容器可写层空间，需留意根分区使用率，尤其 `910B-2`）。node1 将上述命令中的 `serve-node0` 和 `dsv41-032-node0` 改为 `serve-node1` 和 `dsv41-032-node1`。上报问题时附两端同时间段日志（注意日志内时间为 UTC）、镜像 ID/digest、版本、rank/IP、NPU 型号和权重 revision，不上传访问凭据。

## 11. 停止、重启、回滚和日常运维

### 11.1 停服务与重启

先在入口停止新请求并等待现有请求结束，再按新版 `v0.32.0rc1` 方式操作：

**1. 日常仅停/重启引擎（保留容器运行，推荐）**

两台分别优雅停止引擎（`stop-engine.sh` 会发送 `SIGTERM`，最多等 120 秒，超时 `SIGKILL` 兜底）：

```bash
# node0（910B-1）与 node1（910B-2）分别执行
cd /data/dp-v41-flash-032
bash stop-engine.sh
```

需要重新拉起时，**先 node0、返回后立刻 node1** 执行：

```bash
# node0（910B-1）
cd /data/dp-v41-flash-032
bash start-engine.sh

# node1（910B-2，紧接着执行）
cd /data/dp-v41-flash-032
bash start-engine.sh
```

**2. 清理 `<defunct>` 僵尸进程或彻底停容器**

若引擎异常崩溃后 `docker exec dsv41-032-node0 ps -ef` 出现大量 `<defunct>` 进程，或需要完全停机释放容器：

```bash
# 先优雅停引擎，再按需重启或停止容器
# node0（910B-1）
cd /data/dp-v41-flash-032 && bash stop-engine.sh
docker restart -t 5 dsv41-032-node0   # 若需彻底停机改为：docker stop -t 10 dsv41-032-node0

# node1（910B-2）
cd /data/dp-v41-flash-032 && bash stop-engine.sh
docker restart -t 5 dsv41-032-node1   # 若需彻底停机改为：docker stop -t 10 dsv41-032-node1
```

停止容器会终止其中引擎；仅 `docker start` / `docker restart` 不会恢复由 `exec` 启动的引擎，容器起来后仍须按上方执行 `bash start-engine.sh`。原容器可写层中的补丁保留；节点配置改变后需确认两端同步。

换镜像需要停止并删除对应服务容器后重新创建：

```bash
# 只在对应节点执行精确名称，先确认日志与版本已保存。
docker rm dsv41-032-node0
```

node1 对应改名为 `dsv41-032-node1`（旧版遗留容器名为 `dsv41-node0` / `dsv41-node1`）。删除容器不会删除本手册的宿主模型和日志目录。不要用全局 `pkill python` 或批量删除全部容器。

### 11.2 回滚

每次上线前保存：旧 `cluster.env`、旧镜像 digest/离线包、补丁文件及校验值、模型 revision/校验清单、验收记录。回滚时两机同时恢复旧配置和旧镜像，重建容器、按旧基线处理补丁并重新做 health/文本/工具调用验收。不能只回滚一台的镜像或 Runner。

正式托管时建议将引擎作为容器主进程或使用 systemd 管理前台 exec 命令；双机有启动顺序和故障联动需求，不宜只依赖容器 restart 策略。入口健康检查应检测真实 `/health`，worker 失败时告警并协调重启两机。

### 11.3 服务入口和日志

7000 已通过 VLLM_API_KEY 启用受保护 API 的 Bearer 认证；密钥由 cluster.env 读取。它不覆盖所有管理/健康路由，仍需限制网络访问范围。对业务开放前按需求配置内部网关/TLS、请求长度和并发限制、长请求超时策略。记录请求延迟、错误率、队列、HBM/RAM；日志按大小和时间轮转，避免模型盘被日志写满。

## 12. 上线验收单

- [ ] 两机均为现场确认的 8×910B4-1 64GB，设备健康；切换时 GLM 已停止并释放设备。
- [ ] 镜像、驱动/固件组合、vLLM/插件版本记录完整且两端一致。
- [ ] W8A8 发布源为已确认的 Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8；实际 revision、量化说明、draft/视觉/Engram 布局已记录核对。
- [ ] 所有索引指向文件存在；发布校验和通过；两机文件哈希一致。
- [ ] 业务网 IP/NIC 正确，逐卡 RoCE 与 16 卡 collective 检查通过。
- [ ] 背靠背时核对补丁应用在实际加载的源码上；交换机拓扑不盲目打补丁。
- [ ] 两端 rank/并行配置一致，日志确认预期 Runner，API health 和模型列表正常。
- [ ] 中文、数学、流式、工具调用及业务所需多模态验证完成。
- [ ] 长上下文以实际 token 计数验收，输入与输出未超总预算。
- [ ] 压测有墙钟吞吐、延迟分位、错误率和资源记录；质量及稳定性达标。
- [ ] 重启引擎后，不带密钥访问 /v1/models 返回 401、带正确密钥返回 200；已演练双机停启与回滚，限流、超时、监控和日志轮转到位。

## 13. 来源与核验记录

公开资料核验日期：2026-10-20；业务网按用户于 2026-10-22 的确认更新。以下来源职责不同，部署参数以固定版本和实机结果共同确认。

1. [用户提供的双机实践文章](https://ilearnai.online/archives/1734/)：用于选择目标拓扑与实践组合，不当作官方双机认证或性能保证。
2. [vLLM Ascend rc1 发布说明](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.30.0rc1)：A2/A3 范围、V2 与依赖组合。
3. [vLLM Ascend rc2 发布说明](https://github.com/vllm-project/vllm-ascend/releases/tag/v0.30.0rc2)：镜像构建修复和 CANN 更新。
4. [固定 rc2 的官方模型指南源码](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.30.0rc2/docs/source/tutorials/models/DeepSeek-V4.1-Flash.md)：设备映射、A2 多节点模式与启动参数的依据。
5. [官方模型卡](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017)：模型发布和专用编码协议；不是本文 W8A8 量化包的下载地址。
6. [背靠背通信 issue #7606](https://github.com/vllm-project/vllm-ascend/issues/7606)：MC2 限制和临时 ALLGATHER 规避的背景。
7. [固定 rc2 的通信源码](https://raw.githubusercontent.com/vllm-project/vllm-ascend/v0.30.0rc2/vllm_ascend/ascend_forward_context.py)：本地补丁的函数与返回值核对依据。

8. [用户提供的 Eco-Tech W8A8 仓库](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8)：用户已确认实际下载来源；本次浏览未读取到页面正文，未独立核验仓库文件和 revision。
9. [ModelScope 官方 CLI 文档](https://github.com/modelscope/modelscope/blob/master/docs/source/command.md)：下载命令及 `--model`、`--local_dir`、`--revision` 参数。
10. 用户提供的两台服务器终端输出：硬件、系统、驱动、Docker、网卡和现有 GLM 占用信息。

附带脚本只做本地语法/结构验证，未连接服务器、未运行 Docker 推理或取得硬件性能数据。
