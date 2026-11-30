# Docker、NVIDIA Container Toolkit 与 CUDA 运行环境

## 当前安装清单与验收摘要

以下按第一台已有输出确认，第二台仅有安装前检查记录，未默认套用安装与计算验收结论。

| 位置 | 组件 | 已确认版本/状态 | 用途 |
|---|---|---|---|
| 宿主机（第 05 项） | NVIDIA 驱动及配套固件 | 595.91.07，Open 内核模块 | 管理 T4，提供驱动接口 |
| 宿主机 | docker.io | 29.1.3-0ubuntu3~24.04.2 | Docker 引擎及 CLI |
| 宿主机 | containerd | 2.2.1 | 容器生命周期及镜像存储后端 |
| 宿主机 | runc | 1.3.4-0ubuntu1~24.04.1 | OCI 容器底层执行 |
| 宿主机 | nvidia-container-toolkit | 1.20.1-1 | GPU 容器接入组件 |
| 宿主机 | nvidia-container-toolkit-base | 1.20.1-1 | 配套 runtime/CLI 基础组件 |
| 宿主机 | libnvidia-container-tools、libnvidia-container1 | 均 1.20.1-1 | 驱动库及设备发现、注入支持 |
| 宿主机配置 | /etc/docker/daemon.json | nvidia runtime 已注册，默认仍为 runc | 由 nvidia-ctk 配置，不是另一套驱动 |
| 容器镜像 | Ubuntu 24.04 | DaoCloud 显式地址已运行 nvidia-smi | GPU 管理访问验证 |
| 容器镜像 | PyTorch 计算镜像 | 2.6.0-cuda12.4-cudnn9-runtime | 计算测试环境 |
| 计算容器 | PyTorch | 实测 2.6.0+cu124 | 调用 GPU 运算 |
| 计算容器 | CUDA 用户态运行库 | torch.version.cuda 实测 12.4 | 该 PyTorch 构建所用 CUDA 版本；不证明完整 Toolkit 已安装 |
| 计算容器 | cuDNN | 标签指定 cuDNN9，具体运行版本未查询 | 深度学习算子库；本次矩阵乘法不构成 cuDNN 单独验收 |
| 计算容器 | NCCL | 尚未查询实际版本或执行通信测试 | 后续八卡集体通信 |

宿主机未按本流程安装完整 CUDA Toolkit、PyTorch、vLLM/SGLang、Kubernetes 或 Device Plugin；Compose/Buildx 未按本流程安装。gnupg 原已存在，本次用于验证 Toolkit 仓库密钥，不是 GPU 计算组件。

已拉取计算镜像 digest：

```text
sha256:77f17f843507062875ce8be2a6f76aa6aa3df7f9ef1e31d9d7432f4b0f563dee
```

镜像经 DaoCloud 拉取，不是配置全局 registry-mirrors，也不代表 Docker Hub 原始入口已恢复。镜像已存储在 Docker/containerd 管理的宿主机磁盘中，容器运行时可见其中的软件；PyTorch 没有因此安装进宿主机 Python。

### 本次实际计算结果

```text
PyTorch: 2.6.0+cu124
CUDA: 12.4
GPU 数量: 8
GPU 0–7: FP16 计算通过
八卡计算全部通过
```

八张卡逐一执行 2048×2048 FP16 矩阵乘法并校验结果，通过的是逐卡短时计算；不是八卡同时运算、卡间复制、NCCL 通信或持续稳定性测试。当前只收到上述计算输出，P2P/NCCL 测试脚本保留待执行状态。

宿主机 nvidia-smi 报 CUDA 13.2，而容器 PyTorch 报 CUDA 12.4，并不冲突：前者是驱动报告的支持信息，后者是 PyTorch 构建对应的运行库版本，本次成功运算也验证了这一组合的基础可用性。

存储仍未迁移：Docker Root Dir 为 /var/lib/docker，后端为 containerd snapshotter。计算镜像已下载，后续需重新检查根目录可用空间；配置 data-root 不会自动迁移独立 containerd 的镜像层。模型和缓存最终放在 /data，正式大镜像前完成数据路径规划。

## 1. 路线与当前状态

两台采用单机 Docker。宿主机驱动 595.91.07 已运行；容器内提供后续选定的 CUDA 用户态库、PyTorch、NCCL 和推理框架。不安装 Kubernetes Device Plugin，不在宿主机额外安装完整 CUDA Toolkit。

本项先验证 Docker 能向容器提供八张 GPU；nvidia-smi 容器检查不等于 CUDA 计算或卡间通信测试。P2P 能力查询全 OK 已记录于第 06 项，实际 P2P/NCCL 测试待计算镜像准备后进行。

两台安装前检查已回传，未发现所查询的容器相关软件包。先在第一台 10.157.64.9 安装并验证，完成后在第二台复用。

## 2. 安装前检查（两台已完成）

```bash
hostname -I
nvidia-smi -L
findmnt --mountpoint /data
df -h / /data
dpkg-query -W -f='${binary:Package} ${Version} ${db:Status-Abbrev}\n' docker.io docker-ce docker-ce-cli containerd containerd.io runc podman-docker nvidia-container-toolkit
command -v docker
systemctl is-active docker containerd
```

已有 Docker 时补充 `sudo docker version`、`sudo docker info`、`sudo docker ps -a`、`sudo docker images`。出现既有容器或 containerd 被其他服务使用时，先核对用途，不能按新机器步骤直接替换软件包。

本次不自动卸载冲突包，不清除现有镜像或容器。dpkg 未找到包、command 无输出或服务不存在时保留结果。

### 本次输出摘录与结论

| 项目 | 第一台 | 第二台 |
|---|---|---|
| IP | 10.157.64.9、10.157.127.9 | 10.157.64.10、10.157.127.10 |
| 八卡识别 | 八张 T4，UUID 与前次一致 | 八张 T4，UUID 与前次一致 |
| /data 来源 | /dev/nvme0n1p1，ext4、rw | /dev/mapper/LocalVolumeGroup-data，ext4、rw |
| 根目录空间 | 98G 总量、12G 已用、82G 可用，13% | 98G 总量、12G 已用、82G 可用，13% |
| /data 空间 | 1.8T 总量、40K 已用、1.8T 可用 | 1.8T 总量、40K 已用、1.8T 可用 |
| 包查询 | 所列八个包均未找到 | 所列八个包均未找到 |
| command -v docker | 无输出 | 无输出 |
| docker / containerd 服务 | inactive / inactive | inactive / inactive |

解释：未发现本节所查询的 Docker、containerd、runc、podman-docker 或 NVIDIA Container Toolkit 包，且 PATH 中没有 docker 命令，可按首次安装路径继续；本次无需卸载这些包。不将包查询扩展为对所有手工安装路径的完整审计。这是安装前状态；第一台随后已安装并通过容器识别和逐卡计算，见文首摘要。

## 3. Docker 安装：改用 Ubuntu 仓库

### 3.1 第一台实测阻塞

```text
curl: (35) Recv failure: Connection reset by peer
Could not handshake: Error in the pull function. [IP: 18.65.14.67 443]
docker-ce: Candidate: (none)
docker-ce-cli: Candidate: (none)
Unable to locate package containerd.io
```

解释：Docker 官方源已解析到 IP，但 HTTPS 握手/连接被重置，未成功取得包索引，因此没有 Docker CE 安装候选。本次模拟没有安装 Docker。重新设置 DNS 后问题仍在，当前不能简单归因于 DNS，也不关闭 TLS 或签名检查。

首次密钥下载没有打印错误，后续重试失败；当前文件是否仍完整需验证，不能仅凭 chmod 成功认定密钥有效。本方案改用已能访问的 Ubuntu 签名仓库，不依赖此密钥。

### 3.2 暂停故障源并检查 Ubuntu 包

采用 Ubuntu 提供的 docker.io，不与 Docker CE/containerd.io 混装。Ubuntu 仓库路径可用于单机 Docker 与后续 NVIDIA Container Toolkit。先在第一台执行：

```bash
if [ -f /etc/apt/sources.list.d/docker.sources ]; then
    sudo mv /etc/apt/sources.list.d/docker.sources "/etc/apt/sources.list.d/docker.sources.disabled.$(date +%Y%m%d-%H%M%S)"
fi
sudo apt-get -o APT::Update::Error-Mode=any update
apt-cache policy docker.io containerd runc docker-compose-v2
sudo apt-get -s install --no-install-recommends docker.io
```

故障源仅改名保留，不删除；备份文件不再以 .sources 结尾。若还有其他 Docker CE 源，先查清再处理。源刷新失败、无候选或模拟出现意外移除/驱动变更时停止回传。

### 3.3 安装与小镜像验证

模拟正常后：

```bash
sudo apt-get install --no-install-recommends docker.io
sudo systemctl enable --now docker
sudo docker version
sudo docker info
sudo docker run --rm hello-world
```

先只安装引擎及其必要依赖，Compose 与 Buildx 按后续需求准备；不套用 Docker CE 的插件包名。记录实际 docker.io/containerd/runc 版本，第二台使用相同包来源。

hello-world 仍需访问镜像仓库；Docker 包安装成功不等于镜像拉取成功。若拉取失败，保留具体 registry/认证/网络错误，不重复安装 Docker，也不添加未知镜像代理。

初次仅拉小测试镜像，暂不下载大型推理镜像。根据 `docker info` 的版本与存储后端，在大镜像下载前安排 /data 上的 Docker/containerd 数据目录；不能只设置 data-root 就假定所有后端数据均已迁移。保持 sudo/root 使用，不自动将 nd 加入 docker 组，不发布服务端口。

### 3.4 第一台实际安装与拉取结果

| 项目 | 输出摘录 |
|---|---|
| Ubuntu 包 | docker.io 29.1.3-0ubuntu3~24.04.2 |
| Client / Server | 均为 29.1.3，API 1.52 |
| containerd / runc | 2.2.1 / 1.3.4-0ubuntu1~24.04.1 |
| 存储后端 | overlayfs；io.containerd.snapshotter.v1 |
| Docker Root Dir | /var/lib/docker |
| cgroup | systemd，v2 |
| 运行状态 | 0 个容器、0 个镜像；默认 runtime 为 runc |

hello-world 拉取失败摘录：

```text
Head "https://registry-1.docker.io/v2/library/hello-world/manifests/latest":
dial tcp 162.125.2.6:443: i/o timeout
```

结论：Docker 服务与本地 API 已正常工作，失败发生在外部 registry 的 TCP 连接阶段，并非容器启动后的错误。当前无法判定是 DNS 响应、出口还是目标路径问题；不通过重装 Docker 处理。第二台安装结果尚未回传。

### 3.5 下一步网络只读定位

```bash
resolvectl status bond0
resolvectl query registry-1.docker.io
getent ahostsv4 registry-1.docker.io
getent ahostsv4 auth.docker.io
curl -4 -I --connect-timeout 10 --max-time 20 https://registry-1.docker.io/v2/
curl -4 -I --connect-timeout 10 --max-time 20 https://nvidia.github.io/libnvidia-container/gpgkey
```

若 dig 已存在，分别查询两个已配置 DNS 并对比，不因工具缺失先更改配置：

```bash
dig +time=3 +tries=1 @211.138.151.161 registry-1.docker.io A
dig +time=3 +tries=1 @211.138.156.66 registry-1.docker.io A
```

解释：对 registry 的未认证请求可能返回 HTTP 401，这可表明 TLS/HTTP 已到达 registry 认证入口，不是此探测的失败。超时则保留实际 IP 与错误。DNS 返回地址不等于已确认响应正确，需比较查询结果，不能只凭 IP 直接断言污染。即使 registry 入口恢复，后续认证与镜像层下载仍需验证。

不把固定 CDN IP 写入 hosts，不关闭证书校验，不将 Docker daemon 的容器 DNS 选项当作宿主机镜像拉取 DNS 的通用修复。若必须经代理或企业镜像仓库，使用实际提供的地址与信任配置，不填未知公共代理。

最新查询与后续路径见第 3.6 节。这是当时的排障状态；后续第一台 runtime 和计算验收进展见文首摘要。

### 3.6 本次连通性结果

两组回传均显示 bond0 使用 DNS 211.138.151.161、211.138.156.66 和路由域 ~.。本轮未附 IP/序列号，不单独据此确认设备身份。

| 查询/请求 | 实测结果 |
|---|---|
| registry-1.docker.io | IPv4 202.160.128.14；IPv6 2a03:2880:f12c:183:face:b00c:0:25de |
| auth.docker.io | 两次分别返回 173.252.105.21、157.240.8.50 |
| registry HTTPS | 两次均约 10 秒连接超时，未到 HTTP 层 |
| NVIDIA Toolkit gpgkey | 两次均 HTTP/2 200，Content-Length 3195 |

结论：外部 HTTPS 并非全部不可用。Docker 域名解析响应可疑，需与其他可信解析路径对比，当前不将 DNS 污染写成已证实结论。重复设置同一 DNS 没有解决问题。密钥地址 HEAD 成功不代表 Toolkit 仓库索引及包文件全部可达，但可以继续第 4 节实际下载与 APT 检查，无需等待 Docker Hub 修复。

如已安装 dig，分别对两个 DNS 做独立查询：

```bash
dig +time=3 +tries=1 @211.138.151.161 registry-1.docker.io A
dig +time=3 +tries=1 @211.138.156.66 registry-1.docker.io A
dig +time=3 +tries=1 @211.138.151.161 auth.docker.io A
dig +time=3 +tries=1 @211.138.156.66 auth.docker.io A
```

若无 dig，APT 源正常后可按需安装 dnsutils。以上仅区分两个已配置解析器的响应；要确认解析异常还需要可信的独立对照，不能把两个相同响应当作真实性证明。此时不修改既有 DNS、hosts 或 Docker registry 配置。若现网有可用代理或企业镜像仓库，提供实际地址后再配置 daemon；没有时也可在可信联网机器获取指定镜像并校验 digest，离线导入，避免使用未知公共镜像站。

## 4. NVIDIA Container Toolkit 安装

先安装仓库密钥工具并下载生产仓库配置。以下子 shell 遇错停止，下载失败不会继续写入仓库配置：

```bash
sudo apt-get install --no-install-recommends gnupg
(
set -eu
probe_dir=$(mktemp -d /tmp/t4-toolkit-repo.XXXXXX)
trap 'rm -rf -- "$probe_dir"' EXIT
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey -o "$probe_dir/gpgkey"
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list -o "$probe_dir/repo.list"
gpg --batch --dearmor --output "$probe_dir/keyring.gpg" "$probe_dir/gpgkey"
sudo install -m 0644 "$probe_dir/keyring.gpg" /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' "$probe_dir/repo.list" | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
)
```

若已有相同源或密钥，先核对后复用，不重复覆盖。仅启用 stable，不启用 experimental。刷新并检查安装计划：

```bash
sudo apt-get -o APT::Update::Error-Mode=any update
apt-cache policy nvidia-container-toolkit nvidia-container-toolkit-base libnvidia-container-tools libnvidia-container1
sudo apt-get -s install nvidia-container-toolkit
sudo apt-get install nvidia-container-toolkit
nvidia-ctk --version
```

每一步成功再继续；如果模拟中出现意外更换宿主机驱动或移除包，先停止回传。记录四个组件的实际版本，两台保持一致。

## 5. 配置 Docker GPU 支持

nvidia-ctk 会修改 /etc/docker/daemon.json；存在时先备份并保留原配置。确认当前没有需要保留运行的容器，再执行重启：

```bash
sudo install -d -m 0755 /etc/docker
if sudo test -f /etc/docker/daemon.json; then
    sudo cp -a /etc/docker/daemon.json "/etc/docker/daemon.json.before-nvidia.$(date +%Y%m%d-%H%M%S)"
fi
sudo nvidia-ctk runtime configure --runtime=docker
sudo dockerd --validate --config-file=/etc/docker/daemon.json
sudo systemctl restart docker
sudo docker info
```

验证失败时停止，不继续重启。只配置 Docker runtime，不运行 Kubernetes/containerd 专用配置，也不要求将 nvidia 设置为所有容器的默认 runtime。

## 6. 容器八卡识别

采用 NVIDIA 官方示例思路，以固定 Ubuntu 标签验证宿主机管理工具注入：

```bash
sudo docker run --rm --runtime=nvidia --gpus all ubuntu:24.04 nvidia-smi
sudo docker run --rm --runtime=nvidia --gpus all ubuntu:24.04 nvidia-smi -L
```

通过条件：容器退出正常、显示八张 T4，UUID 与宿主机一致，驱动版本为 595.91.07。镜像标签不是不可变版本，验收时记录：

```bash
sudo docker image inspect ubuntu:24.04 --format '{{json .RepoDigests}}'
dpkg-query -W docker.io containerd runc nvidia-container-toolkit nvidia-container-toolkit-base libnvidia-container-tools libnvidia-container1
```

此 Ubuntu 镜像没有安装 PyTorch 或完整 CUDA Toolkit；nvidia-smi 能运行只说明 GPU 管理访问正常，不代表已执行 CUDA kernel。

## 7. 下一阶段与验收记录

| 项目 | 第一台 | 第二台 |
|---|---|---|
| Docker 当前安装与冲突检查 | 已完成，查询未发现相关包 | 已完成，查询未发现相关包 |
| Docker 安装、版本及 hello-world | docker.io 29.1.3 服务正常；Hub 拉取超时 | 待执行，统一使用 Ubuntu 包路线 |
| Container Toolkit 安装及 runtime 配置 | 已安装 1.20.1-1，runtime 配置通过 | 待回传 |
| 容器八卡与 UUID | 八卡管理访问通过 | 待回传 |
| 大镜像存储位置规划 | 获取 Docker info 后确定 | 获取 Docker info 后确定 |
| CUDA 计算、P2P 传输、NCCL AllReduce | 逐卡 FP16 通过；P2P/NCCL 待执行 | 待回传 |

第一台 Docker 已安装；Registry 仍连接超时，Toolkit 密钥地址已返回 200，可先继续第 4、5 节。第 6 节容器验证需镜像可获取后执行。后续选用支持 T4 的 CUDA/PyTorch 测试镜像，执行实际卡间传输、数据校验及八卡集体通信；不能用容器 nvidia-smi 替代这些验收。

## 8. 官方参考

- [Docker Engine Ubuntu 安装](https://docs.docker.com/engine/install/ubuntu/)
- [NVIDIA Container Toolkit 安装与 Docker 配置](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
- [NVIDIA 容器样例验证](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/sample-workload.html)

- [Ubuntu Docker 管理指南](https://ubuntu.com/server/docs/how-to/containers/docker-for-system-admins/)：Ubuntu 仓库的 docker.io 安装路径。

## Toolkit 安装与 runtime 实测补充

本次日志可通过第一台 GPU UUID 确认来自第一台。四个 Toolkit 组件均成功安装为 1.20.1-1，nvidia-ctk --version 返回 1.20.1。runtime configure 成功创建 daemon.json，dockerd 校验返回 configuration OK，重启后 docker info 显示 nvidia runtime 及八卡 CDI 设备。

结论：Toolkit 安装与 Docker runtime 配置通过；默认 runtime 保持 runc 是预期状态。当时容器 GPU 尚未验证；随后经 DaoCloud 镜像完成八卡识别与逐卡计算，见文首摘要。

此次 APT 日志也显示 Docker CE 源恢复访问（Hit），不代表 Docker Hub 恢复。当前仍使用 Ubuntu docker.io，不改装 CE；相关源未持续禁用的事实需留意，不能据此断言曾经的源暂停步骤在本机已生效。

镜像获取可使用有访问权限的企业镜像库、可用代理或可信离线导入。阿里云 ACR 加速器需要使用账户控制台提供的专属地址，且存在用途和镜像范围限制；腾讯 mirror.ccs.tencentyun.com 为内网服务，不能默认用于当前机房。若添加 registry-mirrors，必须合并已有 daemon.json，保留 nvidia runtime，验证后再重启，不用简短 JSON 覆盖整份文件。

- [阿里云 ACR 镜像加速说明](https://help.aliyun.com/zh/acr/user-guide/accelerate-the-pulls-of-docker-official-images)
- [腾讯云软件源与 Docker 加速说明](https://cloud.tencent.com/document/product/213/8623)

## 国内镜像入口与 Toolkit/runtime 的关系

Toolkit 是安装到宿主机的软件包集合，提供 nvidia-ctk、runtime 和驱动库/设备注入工具；执行 `nvidia-ctk runtime configure --runtime=docker` 是把这些工具接入 Docker 配置。前者是安装组件，后者是配置 Docker 如何调用组件，不是再安装一套 GPU 驱动。当前两步已在第一台完成，第一台 Ubuntu 测试容器的八卡 nvidia-smi 已通过，随后实际逐卡 FP16 计算也已通过，见文首摘要。

用户位于中国机房，mirror.gcr.io 入口已实测连接超时，不再作为当前优先路径。可先测试 DaoCloud 公共镜像服务的显式地址，不修改 daemon.json，也不重启 Docker：

```bash
sudo docker pull m.daocloud.io/docker.io/library/ubuntu:24.04
sudo docker run --rm --runtime=nvidia --gpus all m.daocloud.io/docker.io/library/ubuntu:24.04 nvidia-smi
sudo docker image inspect m.daocloud.io/docker.io/library/ubuntu:24.04 --format '{{json .RepoDigests}}'
```

第一条成功再执行第二条，记录实际 digest。此为 DaoCloud 官方项目公开的前缀用法，首次拟定步骤时可达性未验证；后续 Ubuntu 24.04 和本节计算镜像均已拉取/运行成功；若返回拒绝、镜像缺失或超时，保留实际错误。镜像缓存并非所有标签均有保证。后续大镜像仍需先处理数据存储路径。

- [DaoCloud 公共镜像项目](https://github.com/DaoCloud/public-image-mirror)：显式前缀及 docker.m.daocloud.io 镜像加速地址。

当前优先显式拉取验证，不覆盖 daemon.json 中的 nvidia runtime。阿里云加速器有账户、产品环境与范围限制，不作为普通机房通用地址；腾讯云内网加速地址同样不默认适用。

## 计算与八卡通信测试

### 已完成的容器识别

第一台通过 DaoCloud Ubuntu 24.04 镜像在容器内运行 nvidia-smi，八卡均显示驱动 595.91.07、每卡 15360MiB。这证明 GPU 设备/管理库接入成功；随后已完成逐卡 CUDA FP16 运算，卡间通信仍待实测。

### 1. 测试镜像与空间

测试选用固定标签 `pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime`，经 DaoCloud 前缀获取。该版本用作基础验收，不代表最终推理镜像版本；实际镜像需验证 T4 运算可用。仓库或镜像代理若无此标签，保留错误，不换用 latest。

先在服务器检查：

```bash
sudo docker ps
df -h / /data
sudo du -sh /var/lib/docker /var/lib/containerd
sudo systemctl cat containerd
sudo cat /etc/containerd/config.toml
```

当前采用 containerd snapshotter，镜像可能写入 /var/lib/containerd，Docker data-root 仍为 /var/lib/docker。首次仅拉取这一个测试镜像，根目录若已不再有此前约 82G 余量，或低于 25GiB，则先停止并规划迁移。25GiB 是保守的操作余量门槛，不是镜像大小保证；拉取时仍观察空间。正式大模型镜像前必须完成数据目录规划。本项不未经检查就迁移运行中的 containerd。

```bash
TEST_IMAGE=m.daocloud.io/docker.io/pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime
sudo docker pull "$TEST_IMAGE"
sudo docker image inspect "$TEST_IMAGE" --format '{{json .RepoDigests}}'
df -h /
```

后续在同一个服务器终端保留 TEST_IMAGE 变量。首次记录 digest，第二台应核对同一 digest。此标签包括 Python/PyTorch 和 CUDA 用户态库，无需宿主机安装 CUDA Toolkit。先不要加载模型或运行外部业务端口。

### 2. 直接在服务器创建完整脚本

无需 scp。将下面整个代码块粘贴到目标服务器执行；会创建或覆盖 /home/nd/full_gpu_test.py。脚本与本次用户提供的版本一致。

```bash
cat > /home/nd/full_gpu_test.py <<'PY'
import os
import time
from datetime import timedelta

import torch
import torch.distributed as dist
import torch.multiprocessing as mp

GPUS = 8
REPEATS = 5
COPY_BYTES = 64 * 1024 * 1024


def compute_test():
    print("\n=== 1. 逐卡 FP16 计算 ===", flush=True)
    print("PyTorch:", torch.__version__, "CUDA:", torch.version.cuda)
    assert torch.cuda.is_available(), "CUDA 不可用"
    assert torch.cuda.device_count() == GPUS, "未识别八张 GPU"

    for i in range(GPUS):
        with torch.cuda.device(i):
            a = torch.ones((2048, 2048), device=f"cuda:{i}",
                           dtype=torch.float16)
            b = torch.ones_like(a)

            for _ in range(3):
                c = a @ b
            torch.cuda.synchronize(i)

            start = torch.cuda.Event(enable_timing=True)
            end = torch.cuda.Event(enable_timing=True)
            start.record()
            for _ in range(REPEATS):
                c = a @ b
            end.record()
            end.synchronize()

            assert torch.all(c == 2048).item(), f"GPU{i} 计算错误"
            ms = start.elapsed_time(end) / REPEATS
            print(f"GPU{i}: FP16 PASS，{ms:.3f} ms", flush=True)
            del a, b, c
            torch.cuda.empty_cache()


def copy_test():
    print("\n=== 2. 全部 56 个方向的卡间复制 ===", flush=True)
    print("每次 64MiB，速度为端到端速度，不保证纯直接 P2P。")
    print("源卡,目标卡,P2P能力,平均毫秒,GB/s,结果", flush=True)
    rates = {"组内": [], "跨NUMA": []}

    for src in range(GPUS):
        with torch.cuda.device(src):
            a = torch.full((COPY_BYTES,), src + 1,
                           device=f"cuda:{src}", dtype=torch.uint8)
        torch.cuda.synchronize(src)

        for dst in range(GPUS):
            if src == dst:
                continue

            peer = torch.cuda.can_device_access_peer(src, dst)
            with torch.cuda.device(dst):
                b = torch.empty((COPY_BYTES,), device=f"cuda:{dst}",
                                dtype=torch.uint8)

            b.copy_(a)
            torch.cuda.synchronize(src)
            torch.cuda.synchronize(dst)

            start = time.perf_counter()
            for _ in range(REPEATS):
                b.copy_(a)
                torch.cuda.synchronize(src)
                torch.cuda.synchronize(dst)
            seconds = (time.perf_counter() - start) / REPEATS

            assert torch.all(b == src + 1).item(), \
                f"GPU{src}->{dst} 数据错误"

            speed = COPY_BYTES / seconds / 1e9
            # 根据此前实测：GPU0–3、GPU4–7 分属两个 NUMA。
            group = "组内" if src // 4 == dst // 4 else "跨NUMA"
            rates[group].append(speed)
            print(f"{src},{dst},{peer},{seconds*1000:.3f},"
                  f"{speed:.3f},PASS", flush=True)
            del b
        del a

    for group, values in rates.items():
        print(f"{group}: 平均 {sum(values)/len(values):.3f} GB/s，"
              f"最低 {min(values):.3f}，最高 {max(values):.3f}",
              flush=True)

    for i in range(GPUS):
        with torch.cuda.device(i):
            torch.cuda.empty_cache()


def nccl_worker(rank, rendezvous):
    torch.cuda.set_device(rank)
    dist.init_process_group(
        "nccl", init_method=rendezvous,
        rank=rank, world_size=GPUS,
        timeout=timedelta(seconds=120)
    )

    try:
        expected = GPUS * (GPUS + 1) / 2  # 36
        for count in (1024, 1024 * 1024, 16 * 1024 * 1024):
            a = torch.empty(count, device=f"cuda:{rank}",
                            dtype=torch.float32)

            for _ in range(3):
                a.fill_(rank + 1)
                dist.all_reduce(a)
            torch.cuda.synchronize(rank)
            dist.barrier()

            elapsed = 0.0
            start = torch.cuda.Event(enable_timing=True)
            end = torch.cuda.Event(enable_timing=True)

            for _ in range(REPEATS):
                a.fill_(rank + 1)
                start.record()
                dist.all_reduce(a)
                end.record()
                end.synchronize()
                elapsed += start.elapsed_time(end)
                assert torch.all(a == expected).item(), \
                    f"Rank{rank} AllReduce 数据错误"

            seconds = elapsed / REPEATS / 1000
            if rank == 0:
                print(
                    f"AllReduce {count*4/1024**2:.4f} MiB: "
                    f"{seconds*1000:.3f} ms，"
                    f"payload/time={count*4/seconds/1e9:.3f} GB/s，PASS",
                    flush=True
                )
            del a
        dist.barrier()
    finally:
        dist.destroy_process_group()


def main():
    compute_test()
    copy_test()
    print("\n=== 3. 八卡同时 NCCL AllReduce ===", flush=True)
    print("NCCL:", torch.cuda.nccl.version(), flush=True)

    os.environ.setdefault("NCCL_DEBUG", "INFO")
    os.environ.setdefault("TORCH_NCCL_ASYNC_ERROR_HANDLING", "1")
    rendezvous = f"file:///tmp/t4-nccl-{os.getpid()}"

    mp.spawn(nccl_worker, args=(rendezvous,),
             nprocs=GPUS, join=True)

    print("\nALL TESTS PASS: COMPUTE + 56 COPIES + 8-GPU NCCL",
          flush=True)


if __name__ == "__main__":
    main()
PY
```

脚本覆盖逐卡 FP16、56 个方向的 64MiB 跨卡复制及八进程 NCCL AllReduce。GPU0–3 和 GPU4–7 的分组基于前文两台实测拓扑。复制速度是含同步开销的端到端测量，不保证底层采用纯直接 P2P；AllReduce 的 payload/time 不是标准 nccl-tests busbw。该脚本为短时功能检查，不是持续压力测试。

### 3. 运行完整测试并保存日志

确认当前无其他 GPU 作业，逐台运行。以下在服务器 bash 终端执行，不需要额外安装宿主机 NCCL：

```bash
mkdir -p /home/nd/gpu-test-logs
set -o pipefail

sudo docker run --rm \
  --runtime=nvidia --gpus all \
  --network none --shm-size=2g \
  -e PYTHONUNBUFFERED=1 \
  -e NCCL_DEBUG=INFO \
  -e TORCH_NCCL_ASYNC_ERROR_HANDLING=1 \
  --mount type=bind,src=/home/nd/full_gpu_test.py,dst=/tests/full_gpu_test.py,readonly \
  m.daocloud.io/docker.io/pytorch/pytorch:2.6.0-cuda12.4-cudnn9-runtime \
  python /tests/full_gpu_test.py \
  2>&1 | tee "/home/nd/gpu-test-logs/full-test-$(date +%Y%m%d-%H%M%S).log"
```

通过条件：逐卡计算正确、56 个方向复制均 PASS、三档 NCCL AllReduce 结果正确，且最后显示：

```text
ALL TESTS PASS: COMPUTE + 56 COPIES + 8-GPU NCCL
```

当前已有输出只确认前一次逐卡 FP16 测试通过；尚未收到这个完整脚本的执行日志，不将复制和 NCCL 标为通过。出现报错或卡住时保留完整日志，先调查，不设置 NCCL_P2P_DISABLE 或其他开关绕过问题。

### 4. 测试期间与结束后检查

另开服务器终端观察，完成后 Ctrl+C 结束观察：

```bash
nvidia-smi --query-gpu=index,pstate,temperature.gpu,power.draw,utilization.gpu,pcie.link.gen.current,pcie.link.width.current --format=csv -l 1
```

结束后回传三个日志和测试前后错误状态。可复用第 06 项的 PCIe 复采命令，并执行：

```bash
nvidia-smi -q -d ECC,PAGE_RETIREMENT
sudo journalctl -k -b --no-pager | grep -Ei 'NVRM|Xid|PCIe Bus Error|AER'
```

关注负载下 PCIe 是否升速、错误位或计数是否变化；旧 LaneErrStat 不能仅凭短测通过直接关闭。本轮是短时计算/通信冒烟测试，不代表长期稳定性验收。

参考：[PyTorch 历史版本与 CUDA 组合](https://docs.pytorch.org/get-started/previous-versions/)、[Docker containerd 镜像存储](https://docs.docker.com/engine/storage/containerd/)。

## 当前推理部署目标

## 统一部署基线

- 模型：[ModelScope Qwen/Qwen3.8-27B](https://www.modelscope.cn/models/Qwen/Qwen3.8-27B)，原版BF16权重，加载时使用FP16（--dtype half）。
- 推理框架：通用vLLM v0.32.0；官方镜像vllm/vllm-openai:v0.32.0，经DaoCloud获取后按实际digest锁定。
- 模型目录：/data/models/Qwen3.8-27B；单机八卡TP8、纯文本、上下文4096、并发1、首轮eager；显存比例0.85。
- 不启用量化、MTP或量化KV缓存。架构与混合注意力内核的T4兼容性仍需实际加载与生成验收。

本文件的PyTorch 2.6.0/CUDA12.4测试镜像与已有测试结果保留原样；它是硬件验收环境，与后续vLLM推理镜像相互独立。
