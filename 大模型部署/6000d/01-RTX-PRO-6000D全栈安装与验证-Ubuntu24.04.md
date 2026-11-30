# RTX PRO 6000D（Blackwell）全栈安装与验证：Ubuntu 24.04

适用环境：**Ubuntu Server 24.04 LTS、x86_64、RTX PRO 6000D（Blackwell）、以 GPU 计算和大模型推理为用途**。用户已确认系统和 GPU 架构；本次工具实际枚举八张 `NVIDIA RTX 6000D`，每卡 85651 MiB。运行内核、完整 PCI / subsystem ID 和 Secure Boot 状态仍待补充。

资料核对及实测记录更新日期：2026-10-26。**本机 Open 驱动 595.91.07 已加载，八卡枚举与拓扑查询正常；最新回传 Docker 已运行，目前镜像、容器、卷和构建缓存均为 0，准备配置 /data 存储。** CUDA 计算、容器接入及模型运行仍未验收，不把原 T4 服务器的成功记录当作本机结果。按节执行，上一层通过后再继续。

## 1. 安装哪些组件，与 T4 有什么区别

推荐沿用原 T4 教程的 Docker 路线：

```text
Ubuntu 24.04
  ├─ NVIDIA 驱动：Open 内核模块 + 驱动库 + nvidia-smi
  ├─ Docker
  └─ NVIDIA Container Toolkit
        ├─ 计算验证容器：CUDA 运行库 + PyTorch + cuDNN + NCCL
        ├─ 按需使用的开发容器：再增加 nvcc、头文件和开发库
        └─ 推理容器：vLLM 及其配套依赖
```

这套环境覆盖通常所说的“英伟达全家桶”。CUDA Toolkit、NVIDIA Container Toolkit 是两个不同组件；前者提供 CUDA 开发工具，后者负责把宿主机 GPU 接入容器。

| 项目 | 原 T4 环境 | 本机 6000D 的处理 |
|---|---|---|
| 架构 | Turing，SM75 | Blackwell；本系列按 SM120 检查，最终以运行时查询为准 |
| NVIDIA 内核模块 | 支持 Open 模块 | **Blackwell 要求 Open 模块**，包名应包含 `-open` |
| 驱动分支 | 原文已装 595-server-open | 本文用有明确官方支持记录的 R595 Open 方案，重新检查本机候选 |
| 计算验证镜像 | PyTorch 2.6.0 / CUDA 12.4 | 本文选固定的 PyTorch 2.11.0 / CUDA 12.8 / cuDNN 9 镜像 |
| BF16 | 原 T4 流程使用 FP16 | 本机分别验证 FP16、BF16 |
| GPU 数量 | 原文是八卡 | 本次 `nvidia-smi` 已枚举八张独立 GPU；实物清单仍应核对 |
| 显存 | 原 T4 实测每卡 15360 MiB | 本机实测每卡 85651 MiB，约 83.64 GiB |
| 宿主机 CUDA Toolkit | 原路线不安装 | 跑容器仍不必安装；需要宿主机 `nvcc` 时再执行第 11 节 |

NVIDIA 明确说明 Blackwell 仅支持 Open 内核模块；这里的 Open 模块仍由 `nvidia` 驱动使用，与 `nouveau` 不同。见 [NVIDIA 内核模块说明](https://download.nvidia.com/XFree86/Linux-x86_64/570.144/README/kernel_open.html)。

官方 R595.91.07 文档列出 RTX 6000D 和 Ubuntu 24.04；其 GPU 支持表中的 RTX 6000D 包含 `10de:2bb9`，具体还应核对 subsystem ID。销售名称、PCI 名称和 `nvidia-smi` 名称可能不同，应保留完整输出。见 [R595.91.07 支持范围](https://docs.nvidia.com/datacenter/tesla/tesla-release-notes-595-91-07/index.html#hardware-and-software-support)、[支持的 PCI 设备表](https://download.nvidia.com/XFree86/Linux-x86_64/595.91.07/README/supportedchips.html)。

本文采用 CUDA 12.8 是为使用已核对的固定计算基线，并非要求只能使用这个版本。PyTorch 从 2.7 开始提供 Blackwell / CUDA 12.8 支持；不能直接复用原文的 CUDA 12.4 测试镜像。见 [PyTorch Blackwell 支持说明](https://pytorch.org/blog/pytorch-2-7/)。

## 2. 安装前检查

以下命令在 **6000D 服务器**上执行。普通管理员用户使用 `sudo`；已经是 root 时可以保留 `sudo`，也可以去掉。本文 shell 命令按 Bash 编写；不要把 `root@主机:/目录#` 提示符一起复制。

### 2.1 先确认系统、内核和包源

```bash
cat /etc/os-release
uname -m
uname -r
hostname
df -h / /boot
findmnt --mountpoint /data
```

要求系统为 Ubuntu 24.04、架构为 `x86_64` / `amd64`。`/data` 未挂载时命令可能无输出；不要因此在该目录直接存放大型镜像或模型。本文小型检查脚本放在当前用户的 `~/6000d-checks`。

刷新索引成功后再装基础工具：

```bash
sudo apt-get -o APT::Update::Error-Mode=any update
sudo apt-get install --no-install-recommends \
  pciutils mokutil ubuntu-drivers-common ca-certificates curl gnupg
```

两条命令分别执行。第一条失败就先处理包源，不继续使用旧索引安装。

### 2.2 采集 GPU 与已有环境

```bash
lspci -Dnnk -d 10de:
mokutil --sb-state
lsmod | grep -E '^(nouveau|nvidia)'
command -v nvidia-smi
command -v nvcc
command -v docker
dpkg-query -W -f='${binary:Package} ${Version} ${db:Status-Abbrev}\n' \
  'nvidia-*' 'libnvidia-*' 'linux-modules-nvidia-*' \
  'cuda-*' docker.io docker-ce docker-ce-cli containerd containerd.io runc
ubuntu-drivers devices
ubuntu-drivers list --gpgpu
```

没有匹配包或命令时出现“未找到”是采集结果，不等于 GPU 损坏。`lspci -d 10de:` 也可能列出音频等功能，**GPU 数量只统计 VGA / 3D / Display 控制器**，不要统计所有 NVIDIA PCI 功能。

如果 `nvidia-smi` 已存在，补充：

```bash
nvidia-smi
nvidia-smi -L
cat /proc/driver/nvidia/version
```

已有可用驱动、厂商预装栈或运行中任务时，先记录当前状态，再决定是否升级；不要直接清空 NVIDIA 软件包。本文主安装命令用于首次部署。

如果这台机器承担本地图形桌面，headless 包不足以提供完整桌面组件，应改用同分支的完整 `nvidia-driver-595-server-open` 等图形方案，并重新模拟依赖。本文后续按计算服务器处理。

### 2.3 你贴出的 APT 404 怎么处理

你提供的日志中，多项驱动包及 `libpciaccess0` 下载返回 `404 Not Found`。**这只能证明该次安装未成功，不能证明驱动不支持 6000D，也不能证明驱动已安装完成。** 该日志未提供 6000D 的 PCI 信息，不能据此确认来自新机器。

常见原因是本机索引过旧，或者镜像站的索引与包文件暂时不同步。先执行：

```bash
sudo apt-get -o APT::Update::Error-Mode=any update
apt-cache policy libpciaccess0 \
  nvidia-headless-no-dkms-595-server-open nvidia-utils-595-server
sudo dpkg --audit
sudo apt-get check
```

索引更新成功后，**重新做第 3 节的安装模拟**，不要沿用日志里的旧版本号、下载地址或“11 个新增包”作为新机器的标准。

若更新仍失败，查看实际源配置：

```bash
grep -R -nE '^(deb |Types:|URIs:|Suites:|Components:)' \
  /etc/apt/sources.list /etc/apt/sources.list.d 2>/dev/null
```

Ubuntu 24.04 对应 `noble`；驱动相关源需包含相应的 `restricted` / `multiverse` 组件。检查错误具体来自哪个源、是否混入其他 Ubuntu 发行版、是否存在失效的第三方源。若需换镜像，先备份源文件，使用可信且同步正常的 Ubuntu 镜像，再成功刷新索引。

不要把 `--fix-missing`、关闭签名校验、手工下载零散旧 `.deb` 或全量 purge 当作 404 的通用修复。如果 `dpkg --audit` 确实报告未配置包，先依据具体错误修复；普通下载 404 不等于必须运行 `dpkg --configure -a`。

## 3. NVIDIA 驱动：Ubuntu APT + Open 内核模块

本节沿用原教程的 Ubuntu 驱动来源，不添加 Graphics Drivers PPA，不混用 `.run` 安装器。**595.91.07 是本文核对过的支持参考，并非声称它是 6000D 的最低驱动版本或永远最新版本。**

### 3.1 检查候选

```bash
uname -r
ubuntu-drivers list --gpgpu
apt-cache policy \
  "linux-modules-nvidia-595-server-open-$(uname -r)" \
  nvidia-headless-no-dkms-595-server-open \
  nvidia-headless-595-server-open \
  nvidia-utils-595-server
```

继续条件：

- 硬件识别结果和官方支持表覆盖这张卡。
- 选用的分支是 `server-open`；用户态库与工具来自同一分支、同一套仓库。
- 驱动用户态候选达到本文参考的 `595.91.07` 或已核对的后续修订；若更旧，先确认该修订对本卡的支持再安装。
- APT 刷新无失败，所选安装路径的包有 `Candidate`。

如果本机只有其他分支，不要直接把所有 `595` 替换成任意数字。先核对该分支的设备支持表、应用要求及对应包名；更大的分支号本身不是验收依据。若包为过渡包，还要检查其实际依赖，避免以为装了 595，实际跳到另一分支。

### 3.2 首选：当前内核已有预编译模块

若 `linux-modules-nvidia-595-server-open-$(uname -r)` 有候选，先模拟：

```bash
sudo apt-get -s install --no-install-recommends \
  "linux-modules-nvidia-595-server-open-$(uname -r)" \
  nvidia-headless-no-dkms-595-server-open \
  nvidia-utils-595-server
```

确认没有意外卸载、跨驱动分支替换或冲突后，实际安装：

```bash
sudo apt-get install --no-install-recommends \
  "linux-modules-nvidia-595-server-open-$(uname -r)" \
  nvidia-headless-no-dkms-595-server-open \
  nvidia-utils-595-server
```

这个组合分别提供当前内核的 Open 模块、计算驱动用户态依赖和 `nvidia-smi` 等工具。依赖中有固件和 kernel-source 包属于正常情况，不代表要求刷 GPU VBIOS，也不等于使用 DKMS 编译。

**安装失败时先处理错误，不继续重启。** 不在线强制卸载正在使用的 `nouveau` 或 `nvidia` 模块。

### 3.3 备选：当前内核没有预编译模块

仅在 **尚未执行 3.2 安装**、当前内核无匹配预编译包时考虑这一节；两条路径选一条。已经装了预编译模块后，不要直接叠加 DKMS。

```bash
apt-cache policy "linux-headers-$(uname -r)" nvidia-headless-595-server-open
sudo apt-get -s install --no-install-recommends \
  "linux-headers-$(uname -r)" build-essential dkms \
  nvidia-headless-595-server-open nvidia-utils-595-server
```

模拟正常、头文件匹配后：

```bash
sudo apt-get install --no-install-recommends \
  "linux-headers-$(uname -r)" build-essential dkms \
  nvidia-headless-595-server-open nvidia-utils-595-server
dkms status
modinfo -k "$(uname -r)" nvidia
```

DKMS 应显示该驱动已为当前内核成功安装。Secure Boot 开启时，按 Ubuntu 安装提示完成模块签名及重启时的 MOK 注册；必须能进入控制台完成注册。不要仅因安装 Open 模块就认为不需要签名，也不要默认关闭 Secure Boot。

如果头文件或驱动候选缺失，先恢复受支持的 Ubuntu 内核与包源组合；不要为绕过依赖随意更换系统内核。Ubuntu 的预编译模块与 DKMS 路径说明见 [Ubuntu NVIDIA 驱动安装文档](https://ubuntu.com/server/docs/how-to/graphics/install-nvidia-drivers/)。

### 3.4 预编译方案还要跟随内核更新

仅安装带完整 `$(uname -r)` 的包，只覆盖当前内核。以后升级内核前，应同时有新内核对应的 NVIDIA 模块。

先查看本机使用的内核跟踪包：

```bash
dpkg-query -W -f='${binary:Package} ${Version} ${db:Status-Abbrev}\n' \
  linux-generic linux-generic-hwe-24.04
apt-cache policy \
  linux-modules-nvidia-595-server-open-generic \
  linux-modules-nvidia-595-server-open-generic-hwe-24.04
```

使用 GA `linux-generic` 的机器，可模拟后安装 `linux-modules-nvidia-595-server-open-generic`；使用 HWE 的机器，应选匹配 HWE 的元包。只选本机使用的内核轨道，不能同时照装。

GA 示例，**仅在上一步已确认使用 GA 且该包有候选时执行**：

```bash
sudo apt-get -s install --no-install-recommends linux-modules-nvidia-595-server-open-generic
sudo apt-get install --no-install-recommends linux-modules-nvidia-595-server-open-generic
```

模拟和安装分开执行。若元包会引入新内核，还须确认新内核具备相应模块；不能只检查当前内核就假定下次启动一定可用。

### 3.5 重启前检查

```bash
sudo dpkg --audit
sudo apt-get check
modinfo -k "$(uname -r)" nvidia | head -n 25
```

确认包配置无错误，模块版本、路径与所选分支一致。`modinfo` 检查的是磁盘上的模块，不能证明驱动已加载。若使用预编译路径，不要求存在 `dkms` 命令。

具备远程控制台恢复入口、没有运行任务后执行维护重启：

```bash
sudo reboot
```

## 4. 重启后验收宿主机驱动

重新连接服务器后执行：

```bash
uname -r
mokutil --sb-state
lsmod | grep -E '^(nouveau|nvidia)'
lspci -Dnnk -d 10de:
cat /proc/driver/nvidia/version
modinfo -F license nvidia
nvidia-smi
nvidia-smi -L
nvidia-smi --query-gpu=index,name,uuid,pci.bus_id,driver_version,memory.total,temperature.gpu --format=csv
nvidia-smi topo -m
sudo journalctl -k -b --no-pager | grep -Ei \
  'NVRM|Xid|nouveau|verification failed|key was rejected|PCIe Bus Error|AER'
```

通过条件：实际 GPU 均由 `nvidia` 绑定，数量和独立 UUID 与实物一致；`nvidia-smi` 正常；`/proc/driver/nvidia/version` 表明运行的是 Open Kernel Module；没有未解决的初始化、签名或 Xid 错误。日志筛选无匹配可能返回状态 1，需结合完整日志判断。

`lspci` 的 `Kernel modules` 是候选列表，实际绑定看 `Kernel driver in use`。Open 模块许可证通常为 `Dual MIT/GPL`。

**`nvidia-smi` 顶部的 `CUDA Version` 是驱动支持信息，不代表宿主机已经安装 CUDA Toolkit。** 没有 `nvcc` 不影响后续容器计算。若实际启动了新内核且驱动不可用，先检查该内核的模块，不要先重装 PyTorch。

普通 RTX PCIe 计算机器不因为“多卡”或“Blackwell”就安装 Fabric Manager；只有实际存在并使用 NVSwitch 的平台才按对应平台文档配置。

### 4.1 本次回传：Open 驱动及八卡基础识别通过

用户回传显示 `NVIDIA UNIX Open Kernel Module for x86_64 595.91.07` 已加载，模块许可证为 `Dual MIT/GPL`；`nvidia-smi` 驱动版本也是 595.91.07。八张卡均可读取独立 UUID、显存和温度：

| GPU | PCI 地址 | UUID | 温度 |
|---|---|---|---|
| 0 | 19:00.0 | GPU-fd8568af-a2c5-13dc-eeef-cf8175ef2a7f | 30°C |
| 1 | 1A:00.0 | GPU-55d19442-3d49-012b-23b4-95a0ae4fb468 | 30°C |
| 2 | 29:00.0 | GPU-185e7dc8-1233-012f-90dc-b9110d00699a | 30°C |
| 3 | 2C:00.0 | GPU-1d381c43-103a-e07e-c12c-afe9ed397c07 | 30°C |
| 4 | 9C:00.0 | GPU-78385463-c144-20c2-4b87-1f8d78e5aba9 | 31°C |
| 5 | 9D:00.0 | GPU-3ed7cc33-0e8c-98eb-d441-bb4a44cecc23 | 31°C |
| 6 | AD:00.0 | GPU-da578aa4-15a7-17a2-f7c8-0a73abb92b70 | 30°C |
| 7 | AE:00.0 | GPU-44a8f1e6-f369-5189-99bf-87e8d203b02c | 33°C |

每卡报告显存总量 85651 MiB，显存占用 0 MiB，所显示的 Volatile Uncorr. ECC 为 0，未显示运行中的 GPU 进程。以上是采集快照，不是持续稳定性或全部历史错误验收。`CUDA Version: 13.2` 仍仅作为驱动能力信息记录。

拓扑显示 GPU0–3 位于 NUMA 0，GPU4–7 位于 NUMA 1；0/1、2/3、4/5、6/7 卡对为 PIX，跨 NUMA 为 SYS。本次矩阵中没有 NV# 链路，不根据卡数宣称具有 NVLink。两张列出的 NIC 为 `mlx5_4`、`mlx5_5`；本次未验证其通信功能或带宽。

所贴内核筛选日志包含 ACPI `_OSC: platform does not support [...]` 能力提示及 Open 模块加载记录，**未显示 Xid 或明确驱动初始化失败**；这些 ACPI 行本身不能当作已发生 PCIe AER 硬件错误。原始 `uname -r`、Secure Boot 和 PCI 驱动绑定输出未完整提供，仍保留待采集状态。

本机已经有可用 Open 驱动，不再执行第 3.3 节的 DKMS 备用安装。第 3.4 节内核更新跟踪配置是否完成尚未确认，不影响本次已运行驱动的枚举结果。

## 5. 安装 Docker

为便于沿用原教程及已验证的 Ubuntu 包源，本指南使用 Ubuntu 的 `docker.io`。它与 Docker 官方仓库的 `docker-ce` 是两种打包来源，选一套维护。

### 5.0 前次安装阻塞记录：APT 域名解析失败

**最新状态已推进：用户后续回传 `docker ps`、`docker info` 和 `docker system df` 均正常，Docker 已可运行。** 下文保留此前的失败原因供排障参考，不再把“未安装 Docker”作为当前状态；本次未提供具体 DNS 修复过程，不自行补记。

安装前包查询未发现所列的 Docker / containerd / runc 包，PATH 中也没有 `docker`。随后 APT 更新及下载均出现：

```text
Temporary failure resolving 'archive.ubuntu.com'
Temporary failure resolving 'security.ubuntu.com'
```

因此本次直接失败点是主机域名解析，和此前的 HTTP 404 不同；尚不能断定是 DNS 未配置、解析服务异常、DNS 服务器不可达，还是路由 / 出口问题。安装模拟使用了缓存索引，只说明本地依赖可解析，不证明更新或下载成功。

`docker.service does not exist` 与 `docker: command not found` 均发生在包下载失败之后，是未完成安装的后续结果。当前不重装驱动，不继续 Container Toolkit；先在 6000D 服务器执行以下只读检查并保留输出：

```bash
ip -br addr
ip route
systemctl is-active systemd-resolved
resolvectl status
ls -l /etc/resolv.conf
cat /etc/resolv.conf
getent ahostsv4 archive.ubuntu.com
getent ahostsv4 security.ubuntu.com
```

解析失败的 `getent` 可能无输出。结合实际出口网卡、路由、DNS 地址和解析服务状态选择修复方式；不从旧 T4 文档照搬网卡名或 DNS 地址，也不直接覆盖 `/etc/resolv.conf`。若使用 Netplan / systemd-resolved，应通过对应配置管理 DNS，见 [Ubuntu 网络与 DNS 配置说明](https://ubuntu.com/server/docs/explanation/networking/configuring-networks/#dns-client-configuration)。

DNS 恢复后，重新成功刷新 APT 索引和模拟安装，再继续第 5.1 节。后续安装命令块已改为遇错停止，避免包下载失败后仍继续启用不存在的服务。

### 5.1 检查是否已经安装

```bash
command -v docker
dpkg-query -W -f='${binary:Package} ${Version} ${db:Status-Abbrev}\n' \
  docker.io docker-ce docker-ce-cli containerd containerd.io runc podman-docker
```

已有 Docker 时，先运行 `sudo docker version`、`sudo docker info` 和 `sudo docker ps -a`。可用的 Docker CE 环境可以继续使用，**跳过下面 `docker.io` 的安装**。不要为统一包名卸载已有运行环境。

首次安装：

```bash
(
set -e
sudo apt-get -o APT::Update::Error-Mode=any update
sudo apt-get -s install --no-install-recommends docker.io
)
```

确认模拟没有与已有组件冲突后执行：

```bash
(
set -e
sudo apt-get install --no-install-recommends docker.io
sudo systemctl enable --now docker
sudo docker version
sudo docker info
sudo docker run --rm hello-world
)
```

`hello-world` 拉取失败时，保留 registry、TLS、认证或超时信息。引擎安装和外网镜像获取是不同环节，不用重装 Docker 处理镜像站超时。需要代理时使用实际可用的企业代理或镜像仓库，不关闭 TLS 校验。

Docker 官方也有自己的安装路线及包冲突说明，见 [Docker Ubuntu 文档](https://docs.docker.com/engine/install/ubuntu/)；不要把该页的 Docker CE 包名与本节混装。

### 5.2 大镜像下载前检查存储

```bash
df -h / /var/lib/docker /var/lib/containerd
sudo docker info --format 'DockerRootDir={{.DockerRootDir}} Driver={{.Driver}}'
sudo docker system df
sudo du -sh /var/lib/docker /var/lib/containerd
```

不存在的路径报错可记录。按镜像大小预留压缩层、解包层和缓存空间；尤其开发镜像可能很大。Docker 29 新安装默认使用 containerd image store；此时单改 Docker `data-root` 不等于迁移了 containerd 的全部数据，见 [Docker 存储说明](https://docs.docker.com/engine/storage/containerd/)。

空间不足时先完成存储规划再下载，不在运行中直接 `mv /var/lib/docker`，也不清理现有镜像来掩盖容量问题。

### 5.3 本机最新状态与 /data 存储配置

最新回传：`DockerRootDir=/var/lib/docker`、`Driver=overlayfs`；镜像、容器、Local Volumes 和 Build Cache 均为 0，原目录分别约 184K、96K。上述目录当前都在 98G 根逻辑卷上，剩余约 82G；本次尚未提供 `/data` 挂载及 containerd 服务配置。

用户希望将镜像存到 `/data`。按本机使用的后端，需要分别配置 Docker 的 `data-root=/data/docker` 与 containerd 的 `root=/data/containerd`。完整步骤已单独整理为 [Docker 与 containerd 数据迁移到 /data](02-Docker与containerd数据迁移到data.md)，包含挂载核对、备份、停机复制、配置合并、挂载依赖、验证及回退；**当前仍是待执行状态，先不要下载大型镜像。**

## 6. 安装 NVIDIA Container Toolkit

宿主机驱动已通过第 4 节后再执行。这里只添加 GPU 容器工具仓库，不更换驱动仓库。

### 6.1 添加生产仓库

下载到临时目录并验证格式，成功后再写入配置；已有配置会先留备份：

```bash
(
set -eu
task_repo_dir=$(mktemp -d /tmp/6000d-container-repo.XXXXXX)
trap 'rm -rf -- "$task_repo_dir"' EXIT
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
  -o "$task_repo_dir/gpgkey"
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  -o "$task_repo_dir/repo.list"
gpg --batch --dearmor --output "$task_repo_dir/keyring.gpg" "$task_repo_dir/gpgkey"
grep -q '^deb https://' "$task_repo_dir/repo.list"
sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  "$task_repo_dir/repo.list" > "$task_repo_dir/signed.list"
task_backup_tag=$(date +%Y%m%d-%H%M%S)
for task_config in \
  /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg \
  /etc/apt/sources.list.d/nvidia-container-toolkit.list; do
  if [ -f "$task_config" ]; then
    sudo cp -a "$task_config" "$task_config.bak.$task_backup_tag"
  fi
done
sudo install -m 0644 "$task_repo_dir/keyring.gpg" /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
sudo install -m 0644 "$task_repo_dir/signed.list" /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt-get -o APT::Update::Error-Mode=any update
)
```

不启用 experimental 源。若已有其他文件重复定义该仓库，先整理重复项，保留 `signed-by`，再继续。

### 6.2 检查并安装配套组件

```bash
apt-cache policy nvidia-container-toolkit nvidia-container-toolkit-base \
  libnvidia-container-tools libnvidia-container1
sudo apt-get -s install --no-install-recommends \
  nvidia-container-toolkit nvidia-container-toolkit-base \
  libnvidia-container-tools libnvidia-container1
```

确认四个包都有来自 stable 源的配套候选、模拟正常后：

```bash
sudo apt-get install --no-install-recommends \
  nvidia-container-toolkit nvidia-container-toolkit-base \
  libnvidia-container-tools libnvidia-container1
nvidia-ctk --version
nvidia-container-cli --version
```

### 6.3 为 Docker 注册 NVIDIA runtime

若已经运行容器，安排可以重启 Docker 的时段。先备份现有配置，再使用工具合并配置：

```bash
if [ -f /etc/docker/daemon.json ]; then
  sudo cp -a /etc/docker/daemon.json "/etc/docker/daemon.json.bak.$(date +%Y%m%d-%H%M%S)"
fi
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
sudo docker info --format '{{json .Runtimes}}'
sudo docker run --rm --runtime=nvidia --gpus all ubuntu:24.04 nvidia-smi
```

容器应显示与宿主机一致的 GPU 和驱动。这里通过只代表 GPU 管理接口接入正常，CUDA 计算由下一节验证。

安装与 Docker 配置方法依据 [NVIDIA Container Toolkit 安装文档](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)，GPU 管理测试参考 [官方容器示例](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/sample-workload.html)。

## 7. 安装 CUDA / PyTorch / cuDNN / NCCL 计算环境并验收

### 7.1 拉取固定计算镜像，记录实际 digest

本文选择 `pytorch/pytorch:2.11.0-cuda12.8-cudnn9-runtime` 作为基础验收环境。该标签可在 [PyTorch 官方镜像仓库](https://hub.docker.com/r/pytorch/pytorch/tags?page=2) 核对。它不是对“最新版本”的声明，也不要求之后的 vLLM 使用相同的 PyTorch 版本。

```bash
(
set -eu
mkdir -p "$HOME/6000d-checks"
TORCH_CANDIDATE='pytorch/pytorch:2.11.0-cuda12.8-cudnn9-runtime'
sudo docker pull "$TORCH_CANDIDATE"
TORCH_IMAGE=$(sudo docker image inspect "$TORCH_CANDIDATE" --format '{{index .RepoDigests 0}}')
test -n "$TORCH_IMAGE"
printf '%s\n' "$TORCH_IMAGE" | tee "$HOME/6000d-checks/torch-image.txt"
)
```

后续从文件读取本机实际 digest，不填写未经本机获取的 digest。拉取失败时停止，不换成 `latest`。如经企业镜像仓库获取，核对上游来源和 digest，并将后续引用改为实际获取的引用。

### 7.2 创建逐卡计算检查脚本

脚本只用少量显存，逐卡验证 FP16 / BF16 矩阵乘法与卷积结果，并记录 CUDA、cuDNN、NCCL 信息。

```bash
mkdir -p "$HOME/6000d-checks"
cat > "$HOME/6000d-checks/compute_check.py" <<'PY'
import os
import torch
import torch.nn.functional as F

print('PyTorch:', torch.__version__, flush=True)
print('CUDA build:', torch.version.cuda, flush=True)
print('Compiled arch list:', torch.cuda.get_arch_list(), flush=True)
print('cuDNN:', torch.backends.cudnn.version(), flush=True)
assert torch.cuda.is_available(), 'CUDA unavailable'
assert torch.backends.cudnn.is_available(), 'cuDNN unavailable'
assert torch.distributed.is_nccl_available(), 'NCCL backend unavailable'
print('NCCL:', torch.cuda.nccl.version(), flush=True)

count = torch.cuda.device_count()
expected = int(os.environ['EXPECTED_GPUS'])
assert count == expected, f'Expected {expected} GPUs, visible {count}'
print('GPU count:', count, flush=True)

for i in range(count):
    with torch.cuda.device(i):
        props = torch.cuda.get_device_properties(i)
        capability = torch.cuda.get_device_capability(i)
        print(f'GPU {i}: {props.name}; CC={capability}; '
              f'VRAM={props.total_memory / 2**30:.2f} GiB', flush=True)
        assert capability == (12, 0), f'Unexpected GPU architecture: {capability}'
        assert torch.cuda.is_bf16_supported(), 'BF16 unavailable'
        for dtype in (torch.float16, torch.bfloat16):
            a = torch.ones((1024, 1024), device=f'cuda:{i}', dtype=dtype)
            b = a @ a
            torch.testing.assert_close(b.float(), torch.full_like(b.float(), 1024),
                                       rtol=0, atol=0)
            x = torch.ones((1, 4, 16, 16), device=f'cuda:{i}', dtype=dtype)
            w = torch.ones((8, 4, 3, 3), device=f'cuda:{i}', dtype=dtype)
            with torch.backends.cudnn.flags(enabled=True):
                y = F.conv2d(x, w)
            torch.testing.assert_close(y.float(), torch.full_like(y.float(), 36),
                                       rtol=0, atol=0)
            torch.cuda.synchronize(i)
            print(f'GPU {i}: {dtype} matmul / convolution PASS', flush=True)
            del a, b, x, w, y

print('COMPUTE PASS: short per-GPU checks only', flush=True)
PY
```

GPU 运行时查询若不是 `(12, 0)`，保留型号、PCI ID 和完整输出，重新核对硬件；不要删除架构检查后直接宣布通过。RTX PRO 6000 Blackwell 的 SM120 信息可参考 [NVIDIA Compute Capability 表](https://developer.nvidia.com/cuda/gpus)。

### 7.3 按实际卡数运行

**本次已枚举八张 RTX 6000D，下面按 `EXPECTED_GPUS=8` 检查。** 仍应与实物清单及 PCIe GPU 控制器数量核对；不要在后续发生少卡时，反过来降低期望值来通过检查。其他机器复用时再按实际配置修改。

```bash
(
set -eu
set -o pipefail
EXPECTED_GPUS=8
TORCH_IMAGE=$(cat "$HOME/6000d-checks/torch-image.txt")
sudo docker run --rm -i --pull=never --runtime=nvidia --gpus all \
  --network none --shm-size=2g \
  -e EXPECTED_GPUS="$EXPECTED_GPUS" -e PYTHONUNBUFFERED=1 \
  --entrypoint python3 "$TORCH_IMAGE" - \
  < "$HOME/6000d-checks/compute_check.py" \
  2>&1 | tee "$HOME/6000d-checks/compute-check.log"
)
```

最终出现 `COMPUTE PASS` 且无报错，才表示逐卡短时计算检查完成。`get_arch_list()` 是构建信息，真正执行成功才是本次计算证据；支持 SM100 的 B200 专用内核不能自动当作支持 SM120。

这些检查不等于长时间显存测试或模型推理验收。卷积在 cuDNN 可用且启用时执行，若要严格确认每个算子的后端派发及性能，还需 profiler；NCCL 版本查询也不等于已经完成跨卡通信。

### 7.4 多卡机器补充 NCCL AllReduce

**单卡跳过本节。** 多卡部署计划使用 TP 时执行，确认 `EXPECTED_GPUS` 已改成实物数量。

```bash
cat > "$HOME/6000d-checks/nccl_check.py" <<'PY'
import os
from datetime import timedelta
import torch
import torch.distributed as dist

local_rank = int(os.environ['LOCAL_RANK'])
torch.cuda.set_device(local_rank)
dist.init_process_group('nccl', timeout=timedelta(seconds=120))
try:
    rank = dist.get_rank()
    world = dist.get_world_size()
    expected = world * (world + 1) / 2
    for _ in range(10):
        x = torch.full((1024,), float(rank + 1), device=f'cuda:{local_rank}')
        dist.all_reduce(x)
        torch.testing.assert_close(x, torch.full_like(x, expected), rtol=0, atol=0)
    torch.cuda.synchronize(local_rank)
    dist.barrier()
    if rank == 0:
        print(f'NCCL ALLREDUCE PASS: {world} GPUs', flush=True)
finally:
    dist.destroy_process_group()
PY
```

本机八卡命令（已针对本次容器主机名解析重试修正）：

前一次使用 `--network none` 与 `torchrun --standalone`，用户回传显示 c10d 反复尝试解析容器主机名 `b96885514f0b`，未出现 NCCL 初始化或 AllReduce 通过结果。这里的失败对象是容器自身的会合地址，不能直接归因于宿主机外网 DNS 或 GPU 硬件故障。

先用 Ctrl+C 停止旧测试。脚本无需修改，启动命令改用 static 会合、显式 IPv4 回环地址，并为当前单容器隔离网络选择 NCCL 的 `lo` 接口：

```bash
(
set -eu
set -o pipefail
EXPECTED_GPUS=8
test "$EXPECTED_GPUS" -gt 1
TORCH_IMAGE=$(cat "$HOME/6000d-checks/torch-image.txt")
sudo docker run --rm --pull=never --runtime=nvidia --gpus all \
  --network none --shm-size=2g \
  -e NCCL_DEBUG=INFO -e PYTHONUNBUFFERED=1 -e OMP_NUM_THREADS=1 \
  -e NCCL_SOCKET_IFNAME=lo -e NCCL_SOCKET_FAMILY=AF_INET \
  --mount "type=bind,src=$HOME/6000d-checks,dst=/checks,readonly" \
  --entrypoint torchrun "$TORCH_IMAGE" \
  --rdzv-backend=static --rdzv-conf=timeout=120 \
  --master-addr=127.0.0.1 --master-port=29500 \
  --nnodes=1 --node-rank=0 --nproc-per-node="$EXPECTED_GPUS" /checks/nccl_check.py \
  2>&1 | tee "$HOME/6000d-checks/nccl-check-static.log"
)
```

本次修正依据：`--standalone` 会选择 c10d 动态会合，而 static 路径使用明确的 master 地址，见 [PyTorch torchrun 参数与实现](https://github.com/pytorch/pytorch/blob/v2.11.0/torch/distributed/run.py)；`--network none` 只提供 loopback，见 [Docker none 网络说明](https://docs.docker.com/engine/network/drivers/none/)；NCCL 的接口与 IPv4 选择见 [NCCL 环境变量](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html#nccl-socket-ifname)。

这些地址设置用于**同一容器内的单机八进程测试**，不能照搬到多机通信。`OMP_NUM_THREADS=1` 用于明确 CPU 线程数，原输出中关于它的提示本身不是失败。原日志继续保留，新运行写入 `nccl-check-static.log`。当前仅完成文档修正与命令语法检查，等待实际运行结果；最终出现 `NCCL ALLREDUCE PASS: 8 GPUs` 才记录通信通过。

通过说明小规模 AllReduce 结果正确；NCCL 可能按实际拓扑选择 PCIe、共享内存等路径，**不能据此宣称具有 NVLink 或某个 P2P 带宽**。失败时先查看具体报错与 `nvidia-smi topo -m`，不要先设置 `NCCL_P2P_DISABLE=1` 等变量掩盖问题。

计算测试完成后再检查一次内核日志，确认未出现新的 GPU 错误：

```bash
sudo journalctl -k -b --no-pager | grep -Ei 'NVRM|Xid|PCIe Bus Error|AER'
```

## 8. 需要 CUDA 编译工具时：优先使用开发容器

第 7 节的 `runtime` 镜像用于运行，不保证包含 `nvcc`。编译自定义 CUDA 扩展时，可以另外使用同系列 `devel` 镜像，不更换宿主机驱动：

```bash
sudo docker pull pytorch/pytorch:2.11.0-cuda12.8-cudnn9-devel
sudo docker image inspect pytorch/pytorch:2.11.0-cuda12.8-cudnn9-devel \
  --format '{{json .RepoDigests}}'
sudo docker run --rm --runtime=nvidia --gpus all \
  --entrypoint nvcc pytorch/pytorch:2.11.0-cuda12.8-cudnn9-devel --version
sudo docker run --rm --entrypoint nvcc \
  pytorch/pytorch:2.11.0-cuda12.8-cudnn9-devel --list-gpu-code
```

核对目标包含 `sm_120`。编译自己的 PyTorch CUDA 扩展时，根据该项目构建方式设置 `TORCH_CUDA_ARCH_LIST=12.0`；CMake 项目若支持，使用 `CMAKE_CUDA_ARCHITECTURES=120`。这些配置只影响后续编译，不能给已经编译好的旧 wheel 补出 SM120 内核。

开发镜像也应记录实际 digest。`nvcc --version` 只验收工具存在，具体扩展仍需实际编译、导入和运行。

## 9. 可选：准备 vLLM 推理环境

若目标是模型服务，可以使用独立的官方 vLLM 镜像，由它提供配套 CUDA、PyTorch、NCCL 和推理内核。无需把 vLLM 安装进第 7 节的测试容器，也不要再任意升级镜像内部的 torch 或 CUDA 库。

本文以有正式发行记录的 `v0.32.0` 作为候选；这是环境预检入口，**尚未验证它与你准备部署的具体模型、量化格式及本机 6000D 的组合**。见 [vLLM v0.32.0 发行记录](https://github.com/vllm-project/vllm/releases/tag/v0.32.0)、[GPU 安装要求](https://docs.vllm.ai/en/latest/getting_started/installation/gpu/)。

该固定版本的 [Dockerfile](https://github.com/vllm-project/vllm/blob/v0.32.0/docker/Dockerfile) 默认使用 CUDA 13.0.3，并列有 `12.0` 架构编译目标；这支持将其选为 SM120 候选，但不能替代本机测试。它与第 7 节的 CUDA 12.8 测试环境彼此独立，实际镜像内版本以运行输出记录。

```bash
(
set -eu
VLLM_CANDIDATE='vllm/vllm-openai:v0.32.0'
sudo docker pull "$VLLM_CANDIDATE"
VLLM_IMAGE=$(sudo docker image inspect "$VLLM_CANDIDATE" --format '{{index .RepoDigests 0}}')
test -n "$VLLM_IMAGE"
printf '%s\n' "$VLLM_IMAGE" | tee "$HOME/6000d-checks/vllm-image.txt"
sudo docker run --rm -i --pull=never --runtime=nvidia --gpus all \
  --network none --shm-size=2g --entrypoint python3 "$VLLM_IMAGE" - <<'PY'
import torch
import vllm
print('vLLM:', vllm.__version__)
print('PyTorch:', torch.__version__)
print('CUDA build:', torch.version.cuda)
print('Arch list:', torch.cuda.get_arch_list())
assert torch.cuda.is_available()
for i in range(torch.cuda.device_count()):
    print(i, torch.cuda.get_device_name(i), torch.cuda.get_device_capability(i))
    assert torch.cuda.get_device_capability(i) == (12, 0)
    x = torch.ones((512, 512), dtype=torch.bfloat16, device=f'cuda:{i}')
    y = x @ x
    torch.cuda.synchronize(i)
    assert torch.all(y == 512).item()
print('VLLM ENVIRONMENT CHECK PASS; model kernels and generation not tested')
PY
)
```

完成后再根据具体模型确定 BF16 / FP16、量化内核、上下文、并发及 TP 数量。先单卡、短上下文、小并发加载生成，再逐步扩大。SM120 对 BF16 的支持不意味着所有 FP8 / FP4 量化格式、FlashAttention 或 FlashInfer 内核都可直接使用；需要在所选框架版本中验证。

本节不隐式下载模型，也不占用服务端口。完整服务验收必须包含真实权重加载、正确生成、多卡通信（如使用）和持续负载。

## 10. 可选：不使用 Docker，在宿主机 Python 虚拟环境运行 PyTorch

如果只想在宿主机跑 Python，完成第 4 节驱动验收后，也可以选这一条独立路线。它是第 7 节计算环境的替代方案，不是容器运行所必需的步骤。

```bash
mkdir -p "$HOME/6000d-checks"
sudo apt-get install --no-install-recommends python3-venv
python3 -m venv "$HOME/venvs/6000d-torch211-cu128"
source "$HOME/venvs/6000d-torch211-cu128/bin/activate"
python -m pip install --upgrade pip
python -m pip install torch==2.11.0 --index-url https://download.pytorch.org/whl/cu128
python -m pip freeze > "$HOME/6000d-checks/host-torch-packages.txt"
EXPECTED_GPUS=8 python "$HOME/6000d-checks/compute_check.py"
```

同样先把 `EXPECTED_GPUS` 改成实物卡数，并已按第 7.2 节创建检查脚本和目录。官方安装指令可参考 [PyTorch 历史版本安装表](https://pytorch.org/get-started/previous-versions/)。

CUDA 构建的 torch 安装包会解析其配套用户态依赖；用脚本确认 CUDA、cuDNN、NCCL 的实际版本。不使用 `sudo pip`，不往系统 Python 覆盖安装。普通运行仍不要求宿主机 `nvcc`；编译 CUDA 扩展才需要额外工具链。

## 11. 可选：确实需要宿主机 nvcc 时安装 CUDA Toolkit

**仅在需要直接在宿主机编译 CUDA 程序时执行。** 本节安装 CUDA Toolkit 12.8，不负责安装 torch，也不自动提供所有 cuDNN / NCCL 开发包。使用容器或上述 torch 环境运行时，无需再单独安装宿主机的 cuDNN / NCCL。

### 11.1 添加 CUDA 仓库，但避免从中替换现有 Ubuntu 驱动

CUDA 仓库也提供驱动包。为继续使用第 3 节的 Ubuntu 驱动，先限制该仓库中的 NVIDIA 驱动类包参与后续解析。下列文件名用于本教程；已有同名文件时先查看并合并，不直接覆盖已有运维策略。

```bash
sudo tee /etc/apt/preferences.d/6000d-keep-ubuntu-driver >/dev/null <<'EOF'
Package: nvidia-* libnvidia-* xserver-xorg-video-nvidia-*
Pin: origin developer.download.nvidia.com
Pin-Priority: -1
EOF
```

此规则只限制这个下载域名提供的匹配包；第 6 节 `nvidia.github.io` 的 Container Toolkit 仓库不受此域名规则影响。将来若主动改用 NVIDIA 官方驱动打包方案，应先重新设计来源和 pin 策略。

下载并注册官方 CUDA 仓库：

```bash
(
set -eu
task_cuda_dir=$(mktemp -d /tmp/6000d-cuda-repo.XXXXXX)
trap 'rm -rf -- "$task_cuda_dir"' EXIT
curl -fL https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2404/x86_64/cuda-keyring_1.1-1_all.deb \
  -o "$task_cuda_dir/cuda-keyring.deb"
sudo dpkg -i "$task_cuda_dir/cuda-keyring.deb"
sudo apt-get -o APT::Update::Error-Mode=any update
)
```

### 11.2 仅安装版本化的 Toolkit 包

```bash
apt-cache policy cuda-toolkit-12-8 nvidia-utils-595-server
sudo apt-get -s install --no-install-recommends cuda-toolkit-12-8
```

确认没有替换 NVIDIA 驱动或移除现有组件后：

```bash
sudo apt-get install --no-install-recommends cuda-toolkit-12-8
/usr/local/cuda-12.8/bin/nvcc --version
/usr/local/cuda-12.8/bin/nvcc --list-gpu-code
```

如需在当前 shell 使用：

```bash
export CUDA_HOME=/usr/local/cuda-12.8
export PATH="$CUDA_HOME/bin:$PATH"
```

按具体项目配置运行库搜索路径，不把多套 CUDA / cuDNN 路径全局追加到 `LD_LIBRARY_PATH`。PyTorch、vLLM 运行环境中的库版本仍以其实际查询为准。

**不要把 `cuda-toolkit-12-8` 换成 `cuda`、`cuda-12-8` 或 `cuda-runtime-12-8`：这些元包的驱动依赖不同。** Ubuntu 的 `nvidia-cuda-toolkit` 也是另一个打包来源，不能因为名字相近就替换使用。仓库注册及元包区别见 [NVIDIA CUDA 12.8 Linux 安装文档](https://docs.nvidia.com/cuda/archive/12.8.1/cuda-installation-guide-linux/index.html#ubuntu)。

### 11.3 编译并运行一个最小 CUDA 程序

```bash
mkdir -p "$HOME/6000d-checks"
cat > "$HOME/6000d-checks/cuda_smoke.cu" <<'CU'
#include <cuda_runtime.h>
#include <cstdio>
#define CHECK(call) do { cudaError_t e = (call); if (e != cudaSuccess) { \
    std::fprintf(stderr, "%s\n", cudaGetErrorString(e)); return 1; } } while (0)
__global__ void write_value(float* x) { x[0] = 42.0f; }
int main() {
    float* d = nullptr;
    float h = 0;
    CHECK(cudaMalloc(&d, sizeof(float)));
    write_value<<<1, 1>>>(d);
    CHECK(cudaGetLastError());
    CHECK(cudaDeviceSynchronize());
    CHECK(cudaMemcpy(&h, d, sizeof(float), cudaMemcpyDeviceToHost));
    CHECK(cudaFree(d));
    std::printf("CUDA kernel result: %.0f\n", h);
    return h == 42.0f ? 0 : 2;
}
CU
/usr/local/cuda-12.8/bin/nvcc -arch=sm_120 \
  "$HOME/6000d-checks/cuda_smoke.cu" -o "$HOME/6000d-checks/cuda_smoke"
"$HOME/6000d-checks/cuda_smoke"
```

期望输出 `CUDA kernel result: 42` 且退出码为 0。该程序仅测试默认 GPU 上的最小 CUDA 编译运行路径，不替代第 7 节的逐卡测试。

## 12. 常见问题与定位顺序

| 现象 | 优先检查 |
|---|---|
| APT 下载 404 | 刷新索引是否成功、镜像同步、suite 和候选版本；不要按旧链接手工拼包 |
| `nvidia-smi` 不存在 | `nvidia-utils` 是否装成功，不要拿“已下载”当“已安装” |
| 无法与 NVIDIA 驱动通信 | 当前内核对应的模块、Open 类型、Secure Boot / MOK、是否已经重启 |
| `Driver/library version mismatch` | 磁盘包版本和已加载模块是否一致；升级后是否尚未重启 |
| `No devices were found` | `lspci` 是否有卡、设备绑定、驱动是否覆盖 PCI ID、NVRM 初始化日志 |
| `Key was rejected by service` | 模块签名与 MOK 注册，不先重装 CUDA |
| `nouveau` 仍绑定 GPU | 驱动包配置、blacklist / initramfs、实际启动内核；不在线强行卸载 |
| 宿主机正常但容器没有 GPU | Container Toolkit、Docker runtime 注册、Docker 重启及 `--gpus` 参数 |
| `could not select device driver ... [[gpu]]` | `nvidia` runtime 是否注册，是否正在连接另一套 Docker daemon |
| `no kernel image is available` / `sm_120 is not compatible` | 实际 torch / CUDA 构建、第三方扩展目标架构，不只看驱动版本 |
| `nvcc: command not found` | runtime 环境可能没有编译器；需要编译时使用 devel 镜像或第 11 节 |
| CUDA compiler 不认识 `sm_120` | `which nvcc`、`nvcc --version`；确认未误用旧 Toolkit |
| NCCL 超时或 AllReduce 失败 | 实际卡数、进程数、GPU 错误、拓扑、共享内存和 NCCL 完整日志 |
| GPU 少卡、Xid、掉卡 | PCIe 枚举、供电、散热、插槽 / 转接板和内核日志；先隔离硬件与驱动层问题 |
| `nvidia-smi` 的 CUDA 版本高于 torch | 可以是正常组合；前者为驱动能力，后者为 torch 构建，实际计算通过才算验证 |
| 拉镜像超时 | registry、认证、DNS、出口 / 代理，和驱动安装分开定位 |

## 13. 验收记录

以下按本次回传更新，未实际执行的项目继续保留待确认：

| 项目 | 本机结果 |
|---|---|
| Ubuntu 版本 / 架构 / 运行内核 | 待采集 |
| GPU 完整名称、PCI / subsystem ID | 工具名称 NVIDIA RTX 6000D；完整 PCI / subsystem ID 待补 |
| 实物卡数 / PCIe GPU 数 / nvidia-smi 数量 | nvidia-smi 八卡；实物及 PCIe 清单待完整核对 |
| 每卡 UUID、显存、温度 | 八个独立 UUID；每卡 85651 MiB；30–33°C，见第 4.1 节 |
| Secure Boot / MOK | 待采集 |
| 驱动版本、Open 模块、安装来源 | 595.91.07 Open 模块已加载；本次未附完整包来源审计 |
| 预编译模块跟踪包 / DKMS 状态 | 未确认；不追加执行备用 DKMS 安装 |
| Docker / Container Toolkit 版本 | 最新回传 Docker 已运行，具体版本待补；Toolkit 未验收 |
| Docker / containerd 存储 | 目前在根分区；镜像、容器、卷、构建缓存均为 0；迁移 /data 待执行 |
| 计算镜像 digest、torch / CUDA / cuDNN / NCCL | 待采集 |
| 逐卡 FP16 / BF16 计算 | 待验收 |
| NCCL AllReduce | 八卡首次测试卡在容器主机名解析；已修正 static / IPv4 启动命令，重测待回传 |
| nvcc 编译运行 | 需要开发工具时验收；否则不适用 |
| vLLM 环境 / 实际模型生成 | 按部署需求验收 |
| 持续负载、显存、散热、GPU 错误日志 | 待验收 |

建议的执行顺序：**第 2 节检查 → 第 3–4 节驱动与重启 → 第 5–6 节容器接入 → 第 7 节计算验证 → 按需执行开发工具、vLLM 或宿主机安装章节。** 原 T4 的 IP、八卡数量、SM75 和安装结果不迁移到本机记录。
