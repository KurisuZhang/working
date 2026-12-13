# Sealos K8s 纳管 NVIDIA GPU（Tesla T4 / Ubuntu 24.04）在线与离线生产部署手册

本手册面向已按 [sealos_k8s_ubuntu2404_ops_manual.md](file:///Users/lin/Desktop/work/work/sealos_k8s_ubuntu2404_ops_manual.md) 运行的 **Ubuntu 24.04（`amd64`）+ Sealos `v5.1.2` + Kubernetes `v1.31.11`** 集群（可与 [sealos_k8s_ascend910b_openeuler_ops_manual.md](file:///Users/lin/Desktop/work/work/sealos_k8s_ascend910b_openeuler_ops_manual.md) 的昇腾 910B 异构节点同集群共存），提供将 **NVIDIA Tesla T4（亦兼容 A10 / L40S / A100 / H100 / H200 等全系 NVIDIA GPU）Ubuntu 24.04 服务器** 纳管为 K8s GPU 计算节点的完整生产级流程。

本手册同时涵盖 **「方式 A：在线纳管（已于 `10.157.64.27` / `t4-1` 实测跑通）」** 与 **「方式 B：100% 纯离线 Air-Gap 纳管（已于 `10.157.64.28` / `t4-2` 实测跑通）」**。全程采用 **「反向隔离独立 `k8s-containerd.service` + `NVIDIA Container Toolkit v1.20.2` + `nvidia/k8s-device-plugin v0.20.2`」** 方案，**对宿主机既有 Docker CE/IO 及在跑 GPU 模型容器实现 0ms 零中断、零改动、零重启**。

> **纯离线（Air-Gap）新增 NVIDIA GPU 节点极速交付路径（现有集群直接看这里）**：
> * **离线前提核对**：① `k8s-master-1:/data/offline-bundle/nvidia-t4/`、`k8s-master-1:/data/offline-bundle/debs/` 与内网仓库 `sealos.hub:5000` 均已完成归档；② 待加入的新 GPU 服务器为 Ubuntu 24.04（`amd64`），已预装宿主机 NVIDIA 驱动（`nvidia-smi` 正常看到全部 GPU），内网可通 Master 1 的 `22` / `5000` / `6443` / `123(UDP)` 端口；③ 无论新节点上**是否装有宿主机 Docker 或 `nvidia-container-toolkit`**，均可直接套用本手册。
> * **断网实操仅需 4 步（全程零公网访问）**：跳过第 2 章、第 3 章与第 5.2 节（全集群已部署过一次 `nvidia-device-plugin`），直接按 **第 4.1 节（推送离线包）→ 第 4.2～4.4 节（纯本地 APT 安装依赖 + 解包隔离 `k8s-containerd` + `kubeadm join`）→ 第 5.1 节（节点打标，设备插件自动拉起）→ 第 7.1 节（一键验收）** 即可上线！
> * **跨网段提示**：若未来新 GPU 节点位于新业务网段（非 `10.157.64.0/24`），在 Master 1 将新网段追加到 Calico `installation/default` 的 `spec.calicoNetwork.nodeAddressAutodetectionV4.cidrs` 列表即可。

> **核心避坑提要（现网双机实测总结，必读）**：
> 1. **为何不走 `sealos add` 而采用反向隔离 `k8s-containerd`**：若 GPU 服务器宿主机已装有 Docker 并正运行生产模型容器（如 `vLLM`），`sealos add` 会强制卸载系统 `docker`/`containerd` 并覆盖 `/etc/containerd/config.toml`，导致在跑模型直接中断。本方案将 K8s 专用 `containerd v1.7.28` 隔离至 `/opt/k8s-containerd/bin`、`/run/k8s-containerd/containerd.sock`、`/data/k8s-containerd`，与宿主机 `docker.service` + `containerd.service`（`/run/containerd/containerd.sock`、`/data/containerd`、`/data/docker`）彻底物理隔离——**既有 GPU 容器 0ms 零中断**，同时兼容无 Docker 的纯净 GPU 新机。
> 2. **防重名主机名冲突（实测踩坑）**：批量装机的 Ubuntu GPU 服务器常默认使用相同静态主机名（如全部叫 `nd` 或 `ubuntu`），直接入群会导致 K8s 节点对象相互覆盖。入群前务必执行 `hostnamectl set-hostname <唯一节点名>`（如 `t4-1`、`t4-2`），该操作不影响独立 UTS 命名空间中的宿主机 Docker 容器。
> 3. **严禁 APT 顺带升级宿主机 Docker**：在有在跑 Docker 容器的节点上执行 `apt-get install` 安装基础工具时，务必加 **`--no-upgrade`** 参数，防止误触发 `docker.io` / `containerd` 升级重启导致在跑容器中断；停用 `ufw` 时仅 `systemctl disable ufw`（若原已 `inactive` 切勿 flush `iptables`，以免破坏正在运行的 Docker `bridge` NAT 规则）。
> 4. **四处 CRI 端点锁死与 `nvidia-ctk` 精准注入**：必须将 `10-kubeadm.conf`、`/etc/crictl.yaml`、`/etc/image-cri-shim.yaml` 与 `kubeadm join` 后生成的 `/var/lib/kubelet/config.yaml` 四处端点全部锁定为 `unix:///run/k8s-containerd/containerd.sock`；并通过 `nvidia-ctk runtime configure --runtime=containerd --config=/etc/k8s-containerd/config.toml --set-as-default` 精准仅修改隔离配置（不触碰宿主机 `/etc/containerd/config.toml` 或 `/etc/docker/daemon.json`），同时核验 `SystemdCgroup = true`（Ubuntu 24.04 cgroup v2 必配）。
> 5. **`image-cri-shim` 在线 vs 离线模式切换**：本集群基础 DaemonSet（`kube-proxy` / `calico`）由 Sealos 管理，需经 `image-cri-shim` 从内网 `sealos.hub:5000` 拉取。**在线节点**可将 `/etc/image-cri-shim.yaml` 设为 `force: false`（命中内网库走 `sealos.hub:5000`，未命中如 `nvcr.io` 直接在线回源拉取）；**纯离线节点**统一设为 `force: true`（100% 强制锁死 `sealos.hub:5000`，零公网请求）。
> 6. **多加速器集群严格隔离与物理 GPU 排他约定**：`nvidia-device-plugin` 清单显式绑定 `nodeSelector: { accelerator: nvidia-gpu }` 并容忍 `nvidia.com/gpu:NoSchedule`，绝不会误调度到普通 CPU 节点或昇腾 910B 节点。注意 K8s 无法感知宿主机 Docker 容器对物理 GPU 显存的占用，生产中如在 K8s 侧向该节点调度正式大模型推理，请先停掉宿主机 Docker 占卡容器或按卡号显式分区约定。

---

## 0. 前置清理：失败 / 半成品 GPU 节点无损清理（全新节点跳过，重跑必做）

若某台 GPU 服务器此前入群中途失败，执行以下脚本仅精准清理 K8s 侧残留，**100% 不触碰宿主机 `docker.service`、`containerd.service`、`/data/docker`、`/data/containerd` 及运行中的 GPU 容器**：

```bash
# 在待恢复的 NVIDIA GPU 节点（sudo 提权）执行
sudo bash -c '
set -euo pipefail
docker ps --format "table {{.ID}}\t{{.Names}}\t{{.Status}}" 2>/dev/null || true

systemctl stop kubelet 2>/dev/null || true
if command -v kubeadm >/dev/null 2>&1; then
  kubeadm reset -f --cri-socket unix:///run/k8s-containerd/containerd.sock 2>/dev/null || true
fi

findmnt -rn -o TARGET | grep -E "^/var/lib/kubelet(/|$)|^/run/netns/cni-" | sort -r | xargs -r umount -l
rm -rf /etc/kubernetes /var/lib/kubelet /etc/cni/net.d/*

for dev in tunl0 vxlan.calico vxlan-v6.calico wireguard.cali wg-v6.cali kube-ipvs0 cni0; do
  ip link delete "$dev" 2>/dev/null || true
done
ip -o link show | awk -F": " "{print \$2}" | cut -d"@" -f1 | grep "^cali" | xargs -r -n1 ip link delete 2>/dev/null || true
ipvsadm -C 2>/dev/null || true

echo "OK: K8s 残留已无损清理，宿主机 Docker/GPU 容器未受任何影响"
'
```

---

## 1. 集群架构拓扑与实测版本矩阵

### 1.1 多加速器统一集群与双运行时隔离拓扑

```mermaid
flowchart TB
  subgraph Master["控制面与离线中心 (k8s-master-1 / Ubuntu 24.04 / amd64)"]
    API["kube-apiserver :6443\n(apiserver.cluster.local)"]
    REG["sealos.hub:5000\n(K8s/Calico + Ascend + NVIDIA 私有镜像库)"]
    BUNDLE["/data/offline-bundle/\n(debs/ + nvidia-t4/ + arm64/)"]
    CHR_M["Chrony 内网主时间源"]
  end

  subgraph X86["CPU 通用计算层 (Ubuntu 24.04 / amd64)"]
    W1["k8s-worker-1 / k8s-worker-2\n(普通微服务 / 网关 / 监控)"]
  end

  subgraph NPU["昇腾算力池 (openEuler 24.03 / arm64)"]
    A910["910b-1 .. 910b-4\n(32x Ascend 910B4 / taint: huawei.com/Ascend910)"]
  end

  subgraph GPU["NVIDIA GPU 算力池 (Ubuntu 24.04 / amd64 / Tesla T4)"]
    subgraph HostDocker["宿主机既有 Docker（100% 零改动 / 0ms 中断）"]
      DOCK["docker.service (29.1.3) + /data/docker"]
      CTD_SYS["containerd.service (2.2.1)\n/run/containerd/containerd.sock + /data/containerd"]
      MODEL["既有 Docker GPU 容器 (如 qwen38-fp8-dp2)"]
      DOCK --> CTD_SYS --> MODEL
    end

    subgraph K8sStack["独立隔离 K8s + NVIDIA 运行时栈"]
      KLT["kubelet v1.31.11\n(taint: nvidia.com/gpu=present:NoSchedule)"]
      SHIM["image-cri-shim\n(/var/run/image-cri-shim.sock)"]
      KCTD["k8s-containerd.service (v1.7.28)\n/opt/k8s-containerd/bin\n/run/k8s-containerd/containerd.sock\n/data/k8s-containerd"]
      NVRT["nvidia-container-runtime (v1.20.2)\n(default_runtime + RuntimeClass: nvidia)"]
      NVDP["nvidia-device-plugin (v0.20.2)\n(nodeSelector: accelerator=nvidia-gpu)"]
      KLT --> SHIM --> KCTD --> NVRT
      KLT --> NVDP
    end
  end

  API <--> KLT
  REG --> SHIM
  BUNDLE -.->|SCP 纯内网分发| KCTD
  CHR_M -.->|NTP 123/UDP| KLT
  W1 <-->|Calico Pod 网络| KLT
  A910 <-->|Calico IPIP 跨架构互通| KLT
```

### 1.2 实测稳定版本矩阵

| 组件 / 层级 | 实测稳定版本 | 说明 |
| :--- | :--- | :--- |
| **操作系统与内核** | `Ubuntu 24.04.5 LTS` / `6.8.0-139-generic` (`amd64`, **cgroup v2**) | 与 `k8s-master-1` 完全同源 |
| **GPU 硬件与驱动** | `8× NVIDIA Tesla T4 (16GB)` / Driver `595.91.07` / CUDA `13.2` | 宿主机预装驱动并启用 `nvidia-persistenced` |
| **宿主机 Docker（零触碰）** | `docker.io 29.1.3` + `containerd 2.2.1` | 独占 `/run/containerd/containerd.sock`、`/data/containerd`、`/data/docker` |
| **K8s 隔离容器运行时** | `containerd v1.7.28` + `runc v1.3.0` + `crictl v1.31.1` | 独占 `/opt/k8s-containerd/bin`、`/run/k8s-containerd/containerd.sock`、`/data/k8s-containerd` |
| **Kubernetes 节点组件** | `kubelet / kubeadm / kubectl v1.31.11` | 与集群控制面版本严格一致 |
| **NVIDIA 容器工具包** | `nvidia-container-toolkit 1.20.2-1` | 通过 `--config=/etc/k8s-containerd/config.toml` 独立注入隔离运行时 |
| **NVIDIA K8s 设备插件** | `nvidia/k8s-device-plugin:v0.20.2` | 在线源 `nvcr.io/nvidia/k8s-device-plugin:v0.20.2`；离线源 `sealos.hub:5000/nvidia/k8s-device-plugin:v0.20.2` |
| **离线 GPU 验证镜像** | `sealos.hub:5000/nvidia/cuda:12.6.3-base-ubuntu24.04` | 约 `92MB`，用于纯断网环境一键验收单卡 `nvidia-smi` 与跨节点互通 |

### 1.3 宿主机端口避让清单

K8s 节点侧会监听 `10250`（kubelet）、`10256`（kube-proxy）、`9100`（node-exporter）、`9099` / `179`（Calico）与 `30000-32767`（NodePort）。宿主机既有 Docker 模型容器（如 `8000` 端口）避开上述端口即可完全无冲突共存。

---

## 2. 方式 A：在线纳管 NVIDIA GPU 节点（有公网环境，实测于 `10.157.64.27` / `t4-1`）

本章节适用于**新 GPU 节点可直接访问互联网**的场景：所有 OS 依赖、`nvidia-container-toolkit`、隔离版 `containerd` / `runc` / `crictl` / `K8s v1.31.11` 与 `nvcr.io/nvidia/k8s-device-plugin:v0.20.2` 均直接在线获取，仅需从 Master 1 拷贝一个 `17MB` 的 Sealos `image-cri-shim` 二进制用于代理集群既有系统镜像。

### 2.1 在 Master 1 生成加入令牌并拷贝 `image-cri-shim`

```bash
# 在 k8s-master-1 执行（将 GPU_NODE_IP 与 SSH_USER 替换为目标节点实际 IP 和管理员账号，如 nd）
export GPU_NODE_IP="10.157.64.27"
export SSH_USER="nd"

TOKEN=$(sudo kubeadm token create --ttl 2h)
CA_HASH=$(openssl x509 -pubkey -in /etc/kubernetes/pki/ca.crt \
  | openssl rsa -pubin -outform der 2>/dev/null \
  | openssl dgst -sha256 -hex | sed 's/^.* //')
echo "JOIN_TOKEN=${TOKEN}"
echo "JOIN_CA_HASH=sha256:${CA_HASH}"

# 仅拷贝 Sealos 配套的 image-cri-shim 二进制（用于兼容集群内网镜像拉取）
sudo cp -f /var/lib/sealos/data/default/rootfs/cri/image-cri-shim /tmp/image-cri-shim-amd64
sudo chmod 755 /tmp/image-cri-shim-amd64
scp /tmp/image-cri-shim-amd64 "${SSH_USER}@${GPU_NODE_IP}:/tmp/image-cri-shim"
sudo rm -f /tmp/image-cri-shim-amd64
```

### 2.2 在目标 GPU 节点执行在线初始化、安装依赖与隔离运行时（宿主机 Docker 零中断）

登录目标 GPU 节点（使用 `sudo -i` 切至 `root` 或通过 `sudo bash` 执行）：

```bash
# Step 1：按实际环境设置 MASTER_IP 与全集群唯一主机名 TARGET_HOST（如 t4-1）
export MASTER_IP="10.157.64.14"
export TARGET_HOST="t4-1"
export NODE_IP="$(ip -4 route get "${MASTER_IP}" | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')"
echo "MASTER_IP=${MASTER_IP}  NODE_IP=${NODE_IP}  TARGET_HOST=${TARGET_HOST}"
[ -n "${NODE_IP}" ] || { echo "[错误] 无法探测通往 Master 的本机 IP" >&2; exit 1; }

# 留存操作前宿主机 Docker 容器与服务时间戳（无 Docker 纯净新机自动跳过）
if command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  for c in $(docker ps -q); do
    docker inspect -f 'PRE: {{.Name}} Status={{.State.Status}} StartedAt={{.State.StartedAt}} Pid={{.State.Pid}}' "$c"
  done
  systemctl show -p ActiveState -p ActiveEnterTimestamp docker containerd
fi

# 确认宿主机 NVIDIA 驱动与 GPU 设备就绪
nvidia-smi -L
ls -la /dev/nvidia0 /dev/nvidiactl /dev/nvidia-uvm

# 设置唯一主机名并写入 /etc/hosts（不触碰宿主机 Docker 容器）
hostnamectl set-hostname "${TARGET_HOST}"
export NODE_HOST="$(hostnamectl --static)"
sed -i -E "/[[:space:]]${NODE_HOST}([[:space:]]|$)/d; /\b(apiserver\.cluster\.local|sealos\.hub)\b/d" /etc/hosts
echo "${NODE_IP} ${NODE_HOST}" >> /etc/hosts
echo "${MASTER_IP} apiserver.cluster.local sealos.hub" >> /etc/hosts

# 关闭 Swap、停用 ufw 自启与自动更新（不 flush iptables）、放行 DOCKER-USER（绝不重启 Docker！）
[ -f /etc/fstab.bak.k8s ] || cp -a /etc/fstab /etc/fstab.bak.k8s
swapoff -a
sed -i -E '/[[:space:]]swap[[:space:]]/s/^#*/#/' /etc/fstab
systemctl mask swap.target >/dev/null 2>&1 || true
systemctl disable ufw unattended-upgrades apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true

if iptables -S DOCKER-USER >/dev/null 2>&1; then
  iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT
  iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT
fi
if systemctl list-unit-files docker.service 2>/dev/null | grep -q '^docker\.service'; then
  mkdir -p /etc/systemd/system/docker.service.d
  cat << 'EOF' > /etc/systemd/system/docker.service.d/10-k8s-pod-cidr.conf
[Service]
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT)'
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT)'
EOF
fi

# 加载内核模块（含 ipip 以兼容与昇腾 910B 跨架构节点互通）并生效 sysctl
cat << 'EOF' > /etc/modules-load.d/k8s.conf
overlay
br_netfilter
ip_vs
ip_vs_rr
ip_vs_wrr
ip_vs_sh
nf_conntrack
ipip
EOF
for m in overlay br_netfilter ip_vs ip_vs_rr ip_vs_wrr ip_vs_sh nf_conntrack ipip; do modprobe "$m"; done

cat << 'EOF' > /etc/sysctl.d/99-k8s.conf
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
net.ipv4.conf.all.rp_filter         = 2
net.ipv4.conf.default.rp_filter     = 2
fs.inotify.max_user_instances       = 8192
fs.inotify.max_user_watches         = 524888
vm.max_map_count                    = 262144
EOF
sysctl --system >/dev/null
```

```bash
# Step 2：【在线安装】基础依赖、NVIDIA Container Toolkit、Chrony 对时与上游 K8s/containerd 二进制
(
  set -euo pipefail
  export MASTER_IP="10.157.64.14"
  export DEBIAN_FRONTEND=noninteractive

  # 1. 在线安装 K8s 必选基础包（--no-upgrade 绝不升级宿主机已有 docker.io / containerd）
  apt-get update -qq
  apt-get install -y --no-upgrade chrony socat conntrack ipset ipvsadm curl jq ethtool ca-certificates

  # 2. 若尚未安装 nvidia-container-toolkit，配置 NVIDIA 官方 APT 源并在线安装（已安装自动跳过）
  if ! command -v nvidia-ctk >/dev/null 2>&1; then
    curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
      | gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
    curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
      | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
      > /etc/apt/sources.list.d/nvidia-container-toolkit.list
    apt-get update -qq
    apt-get install -y --no-upgrade nvidia-container-toolkit
  fi
  nvidia-ctk --version

  # 3. 统一指向 Master 1 Chrony 内网主时间源
  cat << EOF > /etc/chrony/chrony.conf
server ${MASTER_IP} iburst
driftfile /var/lib/chrony/chrony.drift
makestep 1.0 3
rtcsync
EOF
  systemctl enable --now chrony && systemctl restart chrony

  # 4. 在线下载隔离版 containerd v1.7.28 + runc v1.3.0 + crictl v1.31.1 + K8s v1.31.11
  rm -rf /tmp/k8s-online-dl
  mkdir -p /tmp/k8s-online-dl /opt/k8s-containerd/bin /data/k8s-containerd /data/local-path-provisioner \
           /opt/cni/bin /etc/cni/net.d /etc/k8s-containerd/certs.d/sealos.hub:5000
  cd /tmp/k8s-online-dl

  curl -fL --retry 3 -o containerd.tgz \
    "https://github.com/containerd/containerd/releases/download/v1.7.28/containerd-1.7.28-linux-amd64.tar.gz"
  tar -xzf containerd.tgz
  for b in containerd ctr containerd-shim-runc-v2; do
    install -m 755 -o root -g root "bin/${b}" "/opt/k8s-containerd/bin/${b}"
  done

  curl -fL --retry 3 -o runc \
    "https://github.com/opencontainers/runc/releases/download/v1.3.0/runc.amd64"
  install -m 755 -o root -g root runc /opt/k8s-containerd/bin/runc

  curl -fL --retry 3 -o crictl.tgz \
    "https://github.com/kubernetes-sigs/cri-tools/releases/download/v1.31.1/crictl-v1.31.1-linux-amd64.tar.gz"
  tar -xzf crictl.tgz
  install -m 755 -o root -g root crictl /usr/bin/crictl

  for b in kubelet kubeadm kubectl; do
    curl -fL --retry 3 -o "$b" "https://dl.k8s.io/release/v1.31.11/bin/linux/amd64/${b}"
    install -m 755 -o root -g root "$b" "/usr/bin/${b}"
  done

  install -m 755 -o root -g root /tmp/image-cri-shim /usr/bin/image-cri-shim
  rm -rf /tmp/image-cri-shim /tmp/k8s-online-dl
)
```

### 2.3 配置隔离 `k8s-containerd` + NVIDIA 运行时并在线入群

> **在线模式提示**：本节在 `/etc/image-cri-shim.yaml` 中设置 `force: false`，使得集群已缓存的系统镜像（`kube-proxy`/`calico`/`node-exporter`）优先命中内网 `sealos.hub:5000`，而尚未入库的外部镜像（如首次在线拉取 `nvcr.io/nvidia/k8s-device-plugin:v0.20.2`）可直接在线回源拉取。

```bash
# Step 3：写入隔离 k8s-containerd 配置、用 nvidia-ctk 精准注入 nvidia 运行时并启动服务
(
  set -euo pipefail

  cat << 'EOF' > /etc/k8s-containerd/certs.d/sealos.hub:5000/hosts.toml
server = "http://sealos.hub:5000"

[host."http://sealos.hub:5000"]
  capabilities = ["pull", "resolve", "push"]
  skip_verify = true
EOF

  cat << 'EOF' > /etc/k8s-containerd/config.toml
version = 2
root = "/data/k8s-containerd"
state = "/run/k8s-containerd"
oom_score = 0

[grpc]
  address = "/run/k8s-containerd/containerd.sock"
  uid = 0
  gid = 0
  max_recv_message_size = 16777216
  max_send_message_size = 16777216

[debug]
  address = "/run/k8s-containerd/containerd-debug.sock"
  uid = 0
  gid = 0
  level = "warn"

[timeouts]
  "io.containerd.timeout.shim.cleanup" = "5s"
  "io.containerd.timeout.shim.load" = "5s"
  "io.containerd.timeout.shim.shutdown" = "3s"
  "io.containerd.timeout.task.state" = "2s"

[plugins]
  [plugins."io.containerd.grpc.v1.cri"]
    sandbox_image = "sealos.hub:5000/pause:3.10"
    max_container_log_line_size = 16384
    max_concurrent_downloads = 20
    disable_apparmor = false
    [plugins."io.containerd.grpc.v1.cri".containerd]
      snapshotter = "overlayfs"
      default_runtime_name = "runc"
      [plugins."io.containerd.grpc.v1.cri".containerd.runtimes]
        [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]
          runtime_type = "io.containerd.runc.v2"
          [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]
            SystemdCgroup = true
    [plugins."io.containerd.grpc.v1.cri".registry]
      config_path = "/etc/k8s-containerd/certs.d"
      [plugins."io.containerd.grpc.v1.cri".registry.configs]
        [plugins."io.containerd.grpc.v1.cri".registry.configs."sealos.hub:5000".auth]
          username = "admin"
          password = "passw0rd"
EOF

  # 仅修改隔离的 /etc/k8s-containerd/config.toml（生成 drop-in 并继承 SystemdCgroup=true，绝不碰宿主机 Docker）
  nvidia-ctk runtime configure --runtime=containerd \
    --config=/etc/k8s-containerd/config.toml \
    --set-as-default

  cat << 'EOF' > /etc/systemd/system/k8s-containerd.service
[Unit]
Description=Dedicated K8s containerd runtime (isolated from host Docker)
After=network-online.target local-fs.target docker.service
Wants=network-online.target
RequiresMountsFor=/data

[Service]
Environment=PATH=/opt/k8s-containerd/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStartPre=-/sbin/modprobe overlay
ExecStart=/opt/k8s-containerd/bin/containerd --config /etc/k8s-containerd/config.toml
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT)'
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT)'
Type=notify
Delegate=yes
KillMode=process
Restart=always
RestartSec=5
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
OOMScoreAdjust=-999

[Install]
WantedBy=multi-user.target
EOF

  # 在线节点设 force: false（内网库命中则走内网，未命中自动在线回源拉取如 nvcr.io）
  cat << 'EOF' > /etc/image-cri-shim.yaml
shim: /var/run/image-cri-shim.sock
cri: /run/k8s-containerd/containerd.sock
address: http://sealos.hub:5000
force: false
debug: false
timeout: 15m
auth: admin:passw0rd
EOF

  cat << 'EOF' > /etc/systemd/system/image-cri-shim.service
[Unit]
Description=Sealos image-cri-shim (bound to isolated k8s-containerd)
After=k8s-containerd.service
Requires=k8s-containerd.service

[Service]
ExecStart=/usr/bin/image-cri-shim -f /etc/image-cri-shim.yaml
Restart=always
StartLimitInterval=0
RestartSec=10
LimitNOFILE=1048576
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity

[Install]
WantedBy=multi-user.target
EOF

  cat << 'EOF' > /etc/crictl.yaml
runtime-endpoint: unix:///run/k8s-containerd/containerd.sock
image-endpoint: unix:///var/run/image-cri-shim.sock
timeout: 10
debug: false
EOF

  cat << 'EOF' > /etc/systemd/system/kubelet.service
[Unit]
Description=kubelet: The Kubernetes Node Agent
Documentation=https://kubernetes.io/docs/
Wants=network-online.target k8s-containerd.service image-cri-shim.service
After=network-online.target k8s-containerd.service image-cri-shim.service

[Service]
ExecStart=/usr/bin/kubelet
Restart=always
StartLimitInterval=0
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

  mkdir -p /etc/systemd/system/kubelet.service.d
  cat << 'EOF' > /etc/systemd/system/kubelet.service.d/10-kubeadm.conf
[Service]
Environment="KUBELET_KUBECONFIG_ARGS=--bootstrap-kubeconfig=/etc/kubernetes/bootstrap-kubelet.conf --kubeconfig=/etc/kubernetes/kubelet.conf"
Environment="KUBELET_CONFIG_ARGS=--config=/var/lib/kubelet/config.yaml"
EnvironmentFile=-/var/lib/kubelet/kubeadm-flags.env
Environment="KUBELET_EXTRA_ARGS=--runtime-request-timeout=15m --container-runtime-endpoint=unix:///run/k8s-containerd/containerd.sock --image-service-endpoint=unix:///var/run/image-cri-shim.sock"
ExecStart=
ExecStart=/usr/bin/kubelet $KUBELET_KUBECONFIG_ARGS $KUBELET_CONFIG_ARGS $KUBELET_KUBEADM_ARGS $KUBELET_EXTRA_ARGS
EOF

  systemctl daemon-reload
  systemctl enable --now k8s-containerd.service image-cri-shim.service
  systemctl enable kubelet.service
  sleep 2

  # 核验隔离 CRI 默认运行时为 nvidia 且 SystemdCgroup = true
  crictl version
  crictl info | grep -E '"defaultRuntimeName"|"BinaryName"|"SystemdCgroup"'
)
```

```bash
# Step 4：执行 kubeadm join 并修正 kubelet 端点指向隔离 socket
(
  set -euo pipefail
  export MASTER_IP="10.157.64.14"
  export JOIN_TOKEN="<替换为第2.1节生成的TOKEN>"
  export JOIN_CA_HASH="<替换为第2.1节生成的sha256:...>"
  export NODE_HOST="$(hostnamectl --static)"
  export NODE_IP="$(ip -4 route get "${MASTER_IP}" | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')"

  mkdir -p /etc/kubernetes
  cat << EOF > /etc/kubernetes/kubeadm-join.yaml
apiVersion: kubeadm.k8s.io/v1beta4
kind: JoinConfiguration
discovery:
  bootstrapToken:
    apiServerEndpoint: "apiserver.cluster.local:6443"
    token: "${JOIN_TOKEN}"
    caCertHashes:
      - "${JOIN_CA_HASH}"
nodeRegistration:
  name: "${NODE_HOST}"
  criSocket: "unix:///run/k8s-containerd/containerd.sock"
  kubeletExtraArgs:
    - name: "node-ip"
      value: "${NODE_IP}"
  taints:
    - key: "nvidia.com/gpu"
      value: "present"
      effect: "NoSchedule"
EOF

  kubeadm join --config /etc/kubernetes/kubeadm-join.yaml
  sed -i 's|unix:///run/containerd/containerd.sock|unix:///run/k8s-containerd/containerd.sock|g' /var/lib/kubelet/config.yaml
  [ -f /run/systemd/resolve/resolv.conf ] || sed -i 's|resolvConf: /run/systemd/resolve/resolv.conf|resolvConf: /etc/resolv.conf|g' /var/lib/kubelet/config.yaml

  systemctl restart kubelet
  sleep 5
  systemctl is-active k8s-containerd image-cri-shim kubelet chrony
  systemctl is-active docker containerd 2>/dev/null || true
)
```

随后按 **第 5.1 节** 为 `t4-1` 打标并按 **第 5.2 节（在线镜像版 `nvcr.io/nvidia/k8s-device-plugin:v0.20.2`）** 部署插件，约 20～30 秒内 `t4-1` 即可 `Ready` 并上报 `nvidia.com/gpu: 8`。

---

## 3. 制作 NVIDIA GPU 全套离线物料（只需执行一次，供后续断网节点复用）

> **说明**：当前集群已在 `k8s-master-1:/data/offline-bundle/nvidia-t4/`、`k8s-master-1:/data/offline-bundle/debs/` 与 `sealos.hub:5000` 完成全量归档。**后续离线新增 GPU 节点可直接跳至第 4 章执行！** 本章完整保留制作命令，供未来重建或升级版本使用。

### 3.1 离线物料目录结构总览

```text
/data/offline-bundle/
├── debs/                                                  # 43MB：Ubuntu 24.04 amd64 基础离线 APT 源（125 个 .deb + Packages.gz，含 chrony/socat/conntrack/ipset/ipvsadm/jq/ethtool/curl）
└── nvidia-t4/                                             # 117MB：NVIDIA GPU 专项离线物料
    ├── amd64-k8s-bundle.tar.gz                            # 108MB：与 Master 1 完全同源的 containerd v1.7.28/runc/ctr/shim + kubelet/kubeadm/kubectl v1.31.11/crictl/image-cri-shim
    ├── nvidia-debs/                                       # 8.5MB：nvidia-container-toolkit 1.20.2-1 全套 4 个 .deb + Packages.gz + SHA256SUMS
    │   ├── libnvidia-container1_1.20.2-1_amd64.deb
    │   ├── libnvidia-container-tools_1.20.2-1_amd64.deb
    │   ├── nvidia-container-toolkit-base_1.20.2-1_amd64.deb
    │   ├── nvidia-container-toolkit_1.20.2-1_amd64.deb
    │   ├── Packages.gz
    │   └── SHA256SUMS
    └── manifests/
        ├── runtimeclass-nvidia.yaml                       # RuntimeClass: nvidia
        └── nvidia-device-plugin-v0.20.2-sealos.yaml       # 内网私有库版 DaemonSet 清单
```

### 3.2 导出 `nvidia-container-toolkit` 离线 `.deb`（在任意一台有网的 Ubuntu 24.04 GPU 机执行一次）

```bash
# 在已配置 NVIDIA APT 源的有网 Ubuntu 24.04 节点执行
mkdir -p /tmp/nvidia-debs-export && cd /tmp/nvidia-debs-export
for pkg in libnvidia-container1 libnvidia-container-tools nvidia-container-toolkit-base nvidia-container-toolkit; do
  if ls /var/cache/apt/archives/${pkg}_*.deb >/dev/null 2>&1; then
    cp -f /var/cache/apt/archives/${pkg}_*.deb .
  else
    apt-get download "$pkg"
  fi
done
apt-get download ethtool >/dev/null 2>&1 || true
sha256sum *.deb > SHA256SUMS
ls -lh /tmp/nvidia-debs-export
# 随后拷回 Master 1：scp /tmp/nvidia-debs-export/* k8sadmin@<MASTER_IP>:/tmp/nv-debs-in/
```

### 3.3 在 Master 1 打包 `amd64-k8s-bundle.tar.gz`、生成离线索引并同步镜像到 `sealos.hub:5000`

```bash
# 在 k8s-master-1 执行
sudo bash -c '
set -euo pipefail
BASE=/data/offline-bundle/nvidia-t4
mkdir -p "$BASE"/{nvidia-debs,manifests,configs}

# 1. 归档 nvidia-container-toolkit .deb 并重建离线 APT 索引
cp -f /tmp/nv-debs-in/*nvidia*.deb /tmp/nv-debs-in/SHA256SUMS "$BASE/nvidia-debs/"
ls /tmp/nv-debs-in/ethtool_*.deb >/dev/null 2>&1 && cp -f /tmp/nv-debs-in/ethtool_*.deb /data/offline-bundle/debs/
(cd "$BASE/nvidia-debs" && dpkg-scanpackages . /dev/null 2>/dev/null | gzip -9c > Packages.gz)
(cd /data/offline-bundle/debs && dpkg-scanpackages . /dev/null 2>/dev/null | gzip -9c > Packages.gz)

# 2. 直接从 Master 1 Sealos rootfs 打包同源 amd64-k8s-bundle.tar.gz
rm -rf /tmp/amd64-k8s-pack /tmp/cri-extract
mkdir -p /tmp/amd64-k8s-pack/{stage-cri,stage-bin} /tmp/cri-extract
tar -xzf /var/lib/sealos/data/default/rootfs/cri/cri-containerd.tar.gz -C /tmp/cri-extract
for b in containerd ctr runc containerd-shim-runc-v2; do
  cp -a "/tmp/cri-extract/usr/bin/${b}" "/tmp/amd64-k8s-pack/stage-cri/${b}"
done
for b in crictl kubectl kubelet kubeadm; do
  cp -a "/var/lib/sealos/data/default/rootfs/bin/${b}" "/tmp/amd64-k8s-pack/stage-bin/${b}"
done
cp -a /var/lib/sealos/data/default/rootfs/cri/image-cri-shim /tmp/amd64-k8s-pack/stage-bin/image-cri-shim
tar -czf "$BASE/amd64-k8s-bundle.tar.gz" -C /tmp/amd64-k8s-pack stage-cri stage-bin
rm -rf /tmp/amd64-k8s-pack /tmp/cri-extract

# 3. 同步 NVIDIA Device Plugin 与轻量 CUDA 验证镜像至内网私有库 sealos.hub:5000
skopeo copy --override-os linux --override-arch amd64 --src-no-creds \
  --dest-creds=admin:passw0rd --dest-tls-verify=false \
  docker://nvcr.io/nvidia/k8s-device-plugin:v0.20.2 \
  docker://sealos.hub:5000/nvidia/k8s-device-plugin:v0.20.2

skopeo copy --override-os linux --override-arch amd64 --src-no-creds \
  --dest-creds=admin:passw0rd --dest-tls-verify=false \
  docker://nvcr.io/nvidia/cuda:12.6.3-base-ubuntu24.04 \
  docker://sealos.hub:5000/nvidia/cuda:12.6.3-base-ubuntu24.04

chown -R k8sadmin:k8sadmin "$BASE" /data/offline-bundle/debs
du -sh "$BASE"/* /data/offline-bundle/debs
'
```

完成同步后，按 **第 5.2 节（内网私有库版）** 更新集群 `nvidia-device-plugin-daemonset` 使用 `sealos.hub:5000/nvidia/k8s-device-plugin:v0.20.2`，此后全集群所有纯断网 GPU 节点均可 100% 离线拉取。

---

## 4. 方式 B：100% 纯离线（Air-Gap）纳管 NVIDIA GPU 节点（实测于 `10.157.64.28` / `t4-2`）

本章节全程 **零公网请求**（强制屏蔽 `/etc/apt/sources.list*`，`image-cri-shim` 锁死 `force: true` 仅从 `sealos.hub:5000` 拉取镜像），同时保证宿主机 Docker 容器 **0ms 零中断**。

### 4.1 从 Master 1 推送离线物料并生成加入令牌

```bash
# 在 k8s-master-1 执行（替换为目标纯离线 GPU 节点 IP 与管理员账号）
export GPU_NODE_IP="10.157.64.28"
export SSH_USER="nd"

TOKEN=$(sudo kubeadm token create --ttl 2h)
CA_HASH=$(openssl x509 -pubkey -in /etc/kubernetes/pki/ca.crt \
  | openssl rsa -pubin -outform der 2>/dev/null \
  | openssl dgst -sha256 -hex | sed 's/^.* //')
echo "JOIN_TOKEN=${TOKEN}"
echo "JOIN_CA_HASH=sha256:${CA_HASH}"

ssh "${SSH_USER}@${GPU_NODE_IP}" "rm -rf /tmp/t4-offline && mkdir -p /tmp/t4-offline/{debs,nvidia-debs}"
scp /data/offline-bundle/nvidia-t4/amd64-k8s-bundle.tar.gz "${SSH_USER}@${GPU_NODE_IP}:/tmp/t4-offline/"
scp /data/offline-bundle/nvidia-t4/nvidia-debs/* "${SSH_USER}@${GPU_NODE_IP}:/tmp/t4-offline/nvidia-debs/"
scp /data/offline-bundle/debs/* "${SSH_USER}@${GPU_NODE_IP}:/tmp/t4-offline/debs/"
```

### 4.2 在离线 GPU 节点执行系统初始化与纯本地 APT 安装（零外网、宿主机 Docker 零中断）

登录目标离线 GPU 节点（切至 `root` 执行）：

```bash
# Step 1：按实际环境设置 MASTER_IP 与全集群唯一主机名 TARGET_HOST（如 t4-2）
export MASTER_IP="10.157.64.14"
export TARGET_HOST="t4-2"
export NODE_IP="$(ip -4 route get "${MASTER_IP}" | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')"
echo "MASTER_IP=${MASTER_IP}  NODE_IP=${NODE_IP}  TARGET_HOST=${TARGET_HOST}"
[ -n "${NODE_IP}" ] || { echo "[错误] 无法探测通往 Master 的本机 IP" >&2; exit 1; }

# 留存操作前宿主机 Docker 快照（无 Docker 纯净节点自动跳过）
if command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  for c in $(docker ps -q); do
    docker inspect -f 'PRE: {{.Name}} Status={{.State.Status}} StartedAt={{.State.StartedAt}} Pid={{.State.Pid}}' "$c"
  done
  systemctl show -p ActiveState -p ActiveEnterTimestamp docker containerd
fi

# 确认宿主机 NVIDIA 驱动与设备节点就绪
nvidia-smi -L
ls -la /dev/nvidia0 /dev/nvidiactl /dev/nvidia-uvm

# 设置唯一主机名与 /etc/hosts、关闭 Swap、停用 ufw 自启、放行 DOCKER-USER（绝不重启 Docker！）
hostnamectl set-hostname "${TARGET_HOST}"
export NODE_HOST="$(hostnamectl --static)"
sed -i -E "/[[:space:]]${NODE_HOST}([[:space:]]|$)/d; /\b(apiserver\.cluster\.local|sealos\.hub)\b/d" /etc/hosts
echo "${NODE_IP} ${NODE_HOST}" >> /etc/hosts
echo "${MASTER_IP} apiserver.cluster.local sealos.hub" >> /etc/hosts

[ -f /etc/fstab.bak.k8s ] || cp -a /etc/fstab /etc/fstab.bak.k8s
swapoff -a
sed -i -E '/[[:space:]]swap[[:space:]]/s/^#*/#/' /etc/fstab
systemctl mask swap.target >/dev/null 2>&1 || true
systemctl disable ufw unattended-upgrades apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true

if iptables -S DOCKER-USER >/dev/null 2>&1; then
  iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT
  iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT
fi
if systemctl list-unit-files docker.service 2>/dev/null | grep -q '^docker\.service'; then
  mkdir -p /etc/systemd/system/docker.service.d
  cat << 'EOF' > /etc/systemd/system/docker.service.d/10-k8s-pod-cidr.conf
[Service]
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT)'
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT)'
EOF
fi

cat << 'EOF' > /etc/modules-load.d/k8s.conf
overlay
br_netfilter
ip_vs
ip_vs_rr
ip_vs_wrr
ip_vs_sh
nf_conntrack
ipip
EOF
for m in overlay br_netfilter ip_vs ip_vs_rr ip_vs_wrr ip_vs_sh nf_conntrack ipip; do modprobe "$m"; done

cat << 'EOF' > /etc/sysctl.d/99-k8s.conf
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
net.ipv4.conf.all.rp_filter         = 2
net.ipv4.conf.default.rp_filter     = 2
fs.inotify.max_user_instances       = 8192
fs.inotify.max_user_watches         = 524888
vm.max_map_count                    = 262144
EOF
sysctl --system >/dev/null

# 【纯离线安装】强制屏蔽系统外网 APT 源，仅从本地 /tmp/t4-offline 安装基础包与 nvidia-container-toolkit
chmod -R a+rX /tmp/t4-offline
cat << 'EOF' > /tmp/offline-apt.list
deb [trusted=yes] file:/tmp/t4-offline/debs ./
deb [trusted=yes] file:/tmp/t4-offline/nvidia-debs ./
EOF
export DEBIAN_FRONTEND=noninteractive
apt-get -o Dir::Etc::sourcelist=/tmp/offline-apt.list -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 update
apt-get -o Dir::Etc::sourcelist=/tmp/offline-apt.list -o Dir::Etc::sourceparts=- \
  install -y --no-upgrade --allow-unauthenticated \
  chrony socat conntrack ipset ipvsadm jq ethtool nvidia-container-toolkit
rm -f /tmp/offline-apt.list
nvidia-ctk --version

# 指向 Master 1 内网 Chrony 主时间源
cat << EOF > /etc/chrony/chrony.conf
server ${MASTER_IP} iburst
driftfile /var/lib/chrony/chrony.drift
makestep 1.0 3
rtcsync
EOF
systemctl enable --now chrony && systemctl restart chrony
```

### 4.3 离线解包隔离 `k8s-containerd` + 注入 NVIDIA 运行时并启动服务

```bash
# Step 2：解包 amd64-k8s-bundle.tar.gz、注入 nvidia 运行时并锁死内网 image-cri-shim (force: true)
(
  set -euo pipefail

  rm -rf /tmp/t4-unpack
  mkdir -p /tmp/t4-unpack /opt/k8s-containerd/bin /data/k8s-containerd /data/local-path-provisioner \
           /opt/cni/bin /etc/cni/net.d /etc/k8s-containerd/certs.d/sealos.hub:5000
  tar -xzf /tmp/t4-offline/amd64-k8s-bundle.tar.gz -C /tmp/t4-unpack

  for b in containerd ctr runc containerd-shim-runc-v2; do
    install -m 755 -o root -g root "/tmp/t4-unpack/stage-cri/${b}" "/opt/k8s-containerd/bin/${b}"
  done
  for b in crictl kubectl kubelet kubeadm image-cri-shim; do
    install -m 755 -o root -g root "/tmp/t4-unpack/stage-bin/${b}" "/usr/bin/${b}"
  done

  cat << 'EOF' > /etc/k8s-containerd/certs.d/sealos.hub:5000/hosts.toml
server = "http://sealos.hub:5000"

[host."http://sealos.hub:5000"]
  capabilities = ["pull", "resolve", "push"]
  skip_verify = true
EOF

  cat << 'EOF' > /etc/k8s-containerd/config.toml
version = 2
root = "/data/k8s-containerd"
state = "/run/k8s-containerd"
oom_score = 0

[grpc]
  address = "/run/k8s-containerd/containerd.sock"
  uid = 0
  gid = 0
  max_recv_message_size = 16777216
  max_send_message_size = 16777216

[debug]
  address = "/run/k8s-containerd/containerd-debug.sock"
  uid = 0
  gid = 0
  level = "warn"

[timeouts]
  "io.containerd.timeout.shim.cleanup" = "5s"
  "io.containerd.timeout.shim.load" = "5s"
  "io.containerd.timeout.shim.shutdown" = "3s"
  "io.containerd.timeout.task.state" = "2s"

[plugins]
  [plugins."io.containerd.grpc.v1.cri"]
    sandbox_image = "sealos.hub:5000/pause:3.10"
    max_container_log_line_size = 16384
    max_concurrent_downloads = 20
    disable_apparmor = false
    [plugins."io.containerd.grpc.v1.cri".containerd]
      snapshotter = "overlayfs"
      default_runtime_name = "runc"
      [plugins."io.containerd.grpc.v1.cri".containerd.runtimes]
        [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]
          runtime_type = "io.containerd.runc.v2"
          [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]
            SystemdCgroup = true
    [plugins."io.containerd.grpc.v1.cri".registry]
      config_path = "/etc/k8s-containerd/certs.d"
      [plugins."io.containerd.grpc.v1.cri".registry.configs]
        [plugins."io.containerd.grpc.v1.cri".registry.configs."sealos.hub:5000".auth]
          username = "admin"
          password = "passw0rd"
EOF

  # 仅修改隔离配置，零触碰宿主机 Docker
  nvidia-ctk runtime configure --runtime=containerd \
    --config=/etc/k8s-containerd/config.toml \
    --set-as-default

  cat << 'EOF' > /etc/systemd/system/k8s-containerd.service
[Unit]
Description=Dedicated K8s containerd runtime (isolated from host Docker)
After=network-online.target local-fs.target docker.service
Wants=network-online.target
RequiresMountsFor=/data

[Service]
Environment=PATH=/opt/k8s-containerd/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStartPre=-/sbin/modprobe overlay
ExecStart=/opt/k8s-containerd/bin/containerd --config /etc/k8s-containerd/config.toml
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT)'
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT)'
Type=notify
Delegate=yes
KillMode=process
Restart=always
RestartSec=5
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
OOMScoreAdjust=-999

[Install]
WantedBy=multi-user.target
EOF

  # 纯离线节点强制 force: true，确保 100% 镜像拉取全部走内网 sealos.hub:5000
  cat << 'EOF' > /etc/image-cri-shim.yaml
shim: /var/run/image-cri-shim.sock
cri: /run/k8s-containerd/containerd.sock
address: http://sealos.hub:5000
force: true
debug: false
timeout: 15m
auth: admin:passw0rd
EOF

  cat << 'EOF' > /etc/systemd/system/image-cri-shim.service
[Unit]
Description=Sealos image-cri-shim (bound to isolated k8s-containerd)
After=k8s-containerd.service
Requires=k8s-containerd.service

[Service]
ExecStart=/usr/bin/image-cri-shim -f /etc/image-cri-shim.yaml
Restart=always
StartLimitInterval=0
RestartSec=10
LimitNOFILE=1048576
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity

[Install]
WantedBy=multi-user.target
EOF

  cat << 'EOF' > /etc/crictl.yaml
runtime-endpoint: unix:///run/k8s-containerd/containerd.sock
image-endpoint: unix:///var/run/image-cri-shim.sock
timeout: 10
debug: false
EOF

  cat << 'EOF' > /etc/systemd/system/kubelet.service
[Unit]
Description=kubelet: The Kubernetes Node Agent
Documentation=https://kubernetes.io/docs/
Wants=network-online.target k8s-containerd.service image-cri-shim.service
After=network-online.target k8s-containerd.service image-cri-shim.service

[Service]
ExecStart=/usr/bin/kubelet
Restart=always
StartLimitInterval=0
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

  mkdir -p /etc/systemd/system/kubelet.service.d
  cat << 'EOF' > /etc/systemd/system/kubelet.service.d/10-kubeadm.conf
[Service]
Environment="KUBELET_KUBECONFIG_ARGS=--bootstrap-kubeconfig=/etc/kubernetes/bootstrap-kubelet.conf --kubeconfig=/etc/kubernetes/kubelet.conf"
Environment="KUBELET_CONFIG_ARGS=--config=/var/lib/kubelet/config.yaml"
EnvironmentFile=-/var/lib/kubelet/kubeadm-flags.env
Environment="KUBELET_EXTRA_ARGS=--runtime-request-timeout=15m --container-runtime-endpoint=unix:///run/k8s-containerd/containerd.sock --image-service-endpoint=unix:///var/run/image-cri-shim.sock"
ExecStart=
ExecStart=/usr/bin/kubelet $KUBELET_KUBECONFIG_ARGS $KUBELET_CONFIG_ARGS $KUBELET_KUBEADM_ARGS $KUBELET_EXTRA_ARGS
EOF

  systemctl daemon-reload
  systemctl enable --now k8s-containerd.service image-cri-shim.service
  systemctl enable kubelet.service
  sleep 2

  crictl version
  crictl info | grep -E '"defaultRuntimeName"|"BinaryName"|"SystemdCgroup"'
)
```

### 4.4 执行纯离线 `kubeadm join` 并清理暂存包

```bash
# Step 3：执行离线入群、修正 kubelet 运行时端点并清理 /tmp 暂存包
(
  set -euo pipefail
  export MASTER_IP="10.157.64.14"
  export JOIN_TOKEN="<替换为第4.1节生成的TOKEN>"
  export JOIN_CA_HASH="<替换为第4.1节生成的sha256:...>"
  export NODE_HOST="$(hostnamectl --static)"
  export NODE_IP="$(ip -4 route get "${MASTER_IP}" | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')"

  mkdir -p /etc/kubernetes
  cat << EOF > /etc/kubernetes/kubeadm-join.yaml
apiVersion: kubeadm.k8s.io/v1beta4
kind: JoinConfiguration
discovery:
  bootstrapToken:
    apiServerEndpoint: "apiserver.cluster.local:6443"
    token: "${JOIN_TOKEN}"
    caCertHashes:
      - "${JOIN_CA_HASH}"
nodeRegistration:
  name: "${NODE_HOST}"
  criSocket: "unix:///run/k8s-containerd/containerd.sock"
  kubeletExtraArgs:
    - name: "node-ip"
      value: "${NODE_IP}"
  taints:
    - key: "nvidia.com/gpu"
      value: "present"
      effect: "NoSchedule"
EOF

  kubeadm join --config /etc/kubernetes/kubeadm-join.yaml
  sed -i 's|unix:///run/containerd/containerd.sock|unix:///run/k8s-containerd/containerd.sock|g' /var/lib/kubelet/config.yaml
  [ -f /run/systemd/resolve/resolv.conf ] || sed -i 's|resolvConf: /run/systemd/resolve/resolv.conf|resolvConf: /etc/resolv.conf|g' /var/lib/kubelet/config.yaml

  systemctl restart kubelet
  sleep 5
  rm -rf /tmp/t4-offline /tmp/t4-unpack
  systemctl is-active k8s-containerd image-cri-shim kubelet chrony
  systemctl is-active docker containerd 2>/dev/null || true
  ls -la /var/lib/kubelet/pki/kubelet-client-current.pem
)
```

---

## 5. 节点打标、`RuntimeClass: nvidia` 与 `nvidia-device-plugin` 部署（在 Master 1 执行）

### 5.1 为新加入的 NVIDIA GPU 节点打标（每新增一台执行一次）

```bash
# 在 k8s-master-1 执行（将 GPU_NODE_NAME 与 GPU_MODEL 按实际节点修改，如 t4-1 / t4-2 / a100-1）
export GPU_NODE_NAME="t4-2"
export GPU_MODEL="t4"

kubectl label node "${GPU_NODE_NAME}" \
  accelerator=nvidia-gpu \
  gpu-model="${GPU_MODEL}" \
  nvidia.com/gpu.present=true \
  --overwrite

# 等待节点 Ready 并确认上报 8 张 nvidia.com/gpu
kubectl get nodes -l accelerator=nvidia-gpu \
  -o custom-columns="NAME:.metadata.name,READY:.status.conditions[?(@.type==\"Ready\")].status,IP:.status.addresses[?(@.type==\"InternalIP\")].address,GPU_CAP:.status.capacity.nvidia\.com/gpu,GPU_ALLOC:.status.allocatable.nvidia\.com/gpu"
```

### 5.2 部署 `RuntimeClass: nvidia` 与 `nvidia-device-plugin v0.20.2`（全集群只需部署一次）

> **说明**：当前集群已应用内网仓库版清单并归档至 `/data/offline-bundle/nvidia-t4/manifests/`，后续新增 GPU 节点无需重复执行本节。若为**全新集群首次在线部署**，将下方 `image` 临时改为 `nvcr.io/nvidia/k8s-device-plugin:v0.20.2` 即可在线拉取；待第 3.3 节将镜像同步入内网库后，再切换回 `sealos.hub:5000/nvidia/k8s-device-plugin:v0.20.2`。

```bash
# 在 k8s-master-1 执行（直接套用归档清单，或按下方 YAML 应用）
kubectl apply -f /data/offline-bundle/nvidia-t4/manifests/runtimeclass-nvidia.yaml
kubectl apply -f /data/offline-bundle/nvidia-t4/manifests/nvidia-device-plugin-v0.20.2-sealos.yaml
kubectl -n kube-system rollout status ds/nvidia-device-plugin-daemonset --timeout=90s
```

正式归档清单全文备查：

```yaml
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: nvidia
handler: nvidia
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: nvidia-device-plugin-daemonset
  namespace: kube-system
spec:
  selector:
    matchLabels:
      name: nvidia-device-plugin-ds
  updateStrategy:
    type: RollingUpdate
  template:
    metadata:
      labels:
        name: nvidia-device-plugin-ds
    spec:
      runtimeClassName: nvidia
      nodeSelector:
        accelerator: nvidia-gpu
      tolerations:
      - key: nvidia.com/gpu
        operator: Exists
        effect: NoSchedule
      - key: CriticalAddonsOnly
        operator: Exists
      priorityClassName: system-node-critical
      containers:
      - image: sealos.hub:5000/nvidia/k8s-device-plugin:v0.20.2
        imagePullPolicy: IfNotPresent
        name: nvidia-device-plugin-ctr
        env:
        - name: FAIL_ON_INIT_ERROR
          value: "false"
        securityContext:
          allowPrivilegeEscalation: false
          capabilities:
            drop: ["ALL"]
        volumeMounts:
        - name: device-plugin
          mountPath: /var/lib/kubelet/device-plugins
      volumes:
      - name: device-plugin
        hostPath:
          path: /var/lib/kubelet/device-plugins
```

---

## 6. 离线大模型镜像本地直跑与 NVIDIA GPU 生产部署模板

### 6.1 将大镜像（15GB～40GB+）导入隔离 `k8s-containerd` 的正确命令

> **隔离必看**：由于 K8s 运行时位于独立 socket `/run/k8s-containerd/containerd.sock`，导入大模型镜像时**必须显式指定 `--address /run/k8s-containerd/containerd.sock -n k8s.io`**，且严禁导入宿主机默认 Docker/containerd！

```bash
# 在目标 NVIDIA GPU 节点执行（假设大镜像已传至 /data/tmp/vllm-openai-v0.8.tar）
export K8S_CTR="/opt/k8s-containerd/bin/ctr --address /run/k8s-containerd/containerd.sock -n k8s.io"

# 方式 A：从 .tar 导入（若为 .tar.gz，改用 gzip -dc xxx.tar.gz | $K8S_CTR images import -）
sudo $K8S_CTR images import /data/tmp/vllm-openai-v0.8.tar

# 方式 B：若镜像已在宿主机 Docker 中存在，免磁盘中转直接管道导入隔离 k8s-containerd
# sudo docker save vllm/vllm-openai:v0.8.5 | sudo $K8S_CTR images import -

# 打上规范本地标签与防 Kubelet GC 锁定（0 额外磁盘占用）
ORIG_IMG="docker.io/vllm/vllm-openai:v0.8.5"
LOCAL_IMG="local.gpu/ai/vllm-openai:v0.8.5"
SHIM_IMG="sealos.hub:5000/ai/vllm-openai:v0.8.5"
sudo $K8S_CTR images tag "$ORIG_IMG" "$LOCAL_IMG" 2>/dev/null || true
sudo $K8S_CTR images tag "$ORIG_IMG" "$SHIM_IMG" 2>/dev/null || true
sudo $K8S_CTR images label "$LOCAL_IMG" io.cri-containerd.pinned=pinned
sudo $K8S_CTR images label "$SHIM_IMG" io.cri-containerd.pinned=pinned
```

### 6.2 NVIDIA Tesla T4 大模型推理 Deployment 生产模板（以 vLLM 为例）

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: vllm-t4-service
  namespace: default
spec:
  replicas: 1
  selector:
    matchLabels:
      app: vllm-t4-service
  template:
    metadata:
      labels:
        app: vllm-t4-service
    spec:
      runtimeClassName: nvidia
      nodeSelector:
        accelerator: nvidia-gpu
        gpu-model: t4
      tolerations:
      - key: "nvidia.com/gpu"
        operator: "Equal"
        value: "present"
        effect: "NoSchedule"
      containers:
      - name: vllm
        image: local.gpu/ai/vllm-openai:v0.8.5
        imagePullPolicy: Never
        command: ["python3", "-m", "vllm.entrypoints.openai.api_server"]
        args:
        - "--model=/models/Qwen2.5-7B-Instruct"
        - "--tensor-parallel-size=2"
        - "--dtype=half"
        - "--port=8000"
        ports:
        - containerPort: 8000
        resources:
          limits:
            nvidia.com/gpu: "2"
            memory: "32Gi"
          requests:
            nvidia.com/gpu: "2"
            memory: "16Gi"
        volumeMounts:
        - name: model-weights
          mountPath: /models
          readOnly: true
        - name: dshm
          mountPath: /dev/shm
      volumes:
      - name: model-weights
        hostPath:
          path: /data/models
          type: Directory
      - name: dshm
        emptyDir:
          medium: Memory
          sizeLimit: 16Gi
```

---

## 7. 全链路验收脚本、排障速查与安全退群

### 7.1 三步一键全链路验收（含 Docker 零中断、单卡隔离、跨节点互通与纯离线审计）

1. **宿主机 Docker 零中断 + 离线镜像审计（在目标 GPU 节点执行）**：

```bash
# 确认 K8s 侧 4 大核心服务 active；若存在宿主机 Docker，复核 StartedAt/Pid 与操作前分秒一致
sudo systemctl is-active k8s-containerd image-cri-shim kubelet chrony
if command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  sudo systemctl is-active docker containerd
  for c in $(sudo docker ps -q); do
    sudo docker inspect -f 'POST: {{.Name}} Status={{.State.Status}} StartedAt={{.State.StartedAt}} Pid={{.State.Pid}}' "$c"
  done
  sudo systemctl show -p ActiveState -p ActiveEnterTimestamp docker containerd
fi

# 离线节点审计：确认 100% 镜像均拉自 sealos.hub:5000
sudo crictl images
NON_LOCAL=$(sudo crictl images -o json | jq -r '.images[].repoTags[]?' | grep -v '^sealos\.hub:5000/' || true)
[ -z "$NON_LOCAL" ] && echo "PASS: 100% 纯内网 sealos.hub:5000 镜像拉取" || echo "INFO: 包含外部镜像: $NON_LOCAL"
chronyc sources -v
```

2. **非特权单卡 GPU 隔离 + 跨节点网络一键验收（在 Master 1 执行，测完自动清理零残留）**：

```bash
# 将 TARGET_GPU_NODE 替换为待验收的节点名（如 t4-1 或 t4-2）
(
  set -euo pipefail
  TARGET_GPU_NODE="t4-2"
  NS="nvidia-verify-tmp"
  trap 'kubectl delete ns "$NS" --ignore-not-found --wait=true >/dev/null 2>&1 || true' EXIT

  kubectl delete ns "$NS" --ignore-not-found --wait=true >/dev/null 2>&1 || true
  kubectl create ns "$NS"

  cat << EOF | kubectl -n "$NS" apply -f -
apiVersion: v1
kind: Pod
metadata:
  name: echo-cpu
  labels: { app: echo-cpu }
spec:
  nodeSelector: { kubernetes.io/hostname: k8s-worker-1 }
  containers:
  - name: server
    image: sealos.hub:5000/library/busybox:1.36
    imagePullPolicy: IfNotPresent
    command: ["sh", "-c", "mkdir -p /www && echo CROSS_NODE_GPU_OK > /www/index.html && httpd -f -p 8080 -h /www"]
---
apiVersion: v1
kind: Service
metadata: { name: echo-svc }
spec:
  selector: { app: echo-cpu }
  ports: [{ port: 8080, targetPort: 8080 }]
---
apiVersion: v1
kind: Pod
metadata:
  name: gpu-verify
spec:
  restartPolicy: Never
  runtimeClassName: nvidia
  nodeSelector: { kubernetes.io/hostname: "${TARGET_GPU_NODE}" }
  tolerations:
  - key: "nvidia.com/gpu"
    operator: "Equal"
    value: "present"
    effect: "NoSchedule"
  containers:
  - name: tester
    image: sealos.hub:5000/nvidia/cuda:12.6.3-base-ubuntu24.04
    imagePullPolicy: IfNotPresent
    command: ["/bin/bash", "-c", "sleep 300"]
    resources:
      limits:
        nvidia.com/gpu: "1"
EOF

  kubectl -n "$NS" wait --for=condition=Ready pod/echo-cpu pod/gpu-verify --timeout=120s
  kubectl -n "$NS" exec gpu-verify -- bash -c '
    set -euo pipefail
    ls -la /dev/nvidia[0-9]* /dev/nvidiactl /dev/nvidia-uvm
    [ "$(ls -1 /dev/nvidia[0-9]* | wc -l)" -eq 1 ]
    [ "$(nvidia-smi -L | wc -l)" -eq 1 ]
    nvidia-smi -L
    exec 3<>/dev/tcp/echo-svc.nvidia-verify-tmp.svc.cluster.local/8080
    printf "GET /index.html HTTP/1.0\r\nHost: echo-svc\r\n\r\n" >&3
    RESP=$(cat <&3 | tr -d "\r" | tail -n 1)
    echo "CROSS_NODE_HTTP_RESPONSE=${RESP}"
    [ "$RESP" = "CROSS_NODE_GPU_OK" ]
  '

  kubectl delete ns "$NS" --wait=true
  trap - EXIT
  echo "PASS: ${TARGET_GPU_NODE} NVIDIA GPU 端到端全链路验收通过！"
)
```

### 7.2 高频故障根因速查表

| 故障现象 | 确切根因 | 标准处置方法 |
| :--- | :--- | :--- |
| 两台新机入群后第二台覆盖第一台节点 | 批量装机导致默认静态主机名重复（如均为 `nd`） | 按第 2.2 / 4.2 节先执行 `hostnamectl set-hostname <唯一名>` 再入群 |
| `nvidia-device-plugin` 启动报 `Failed to initialize NVML` | Pod 未走 `nvidia` 运行时（未配置 `nvidia-ctk` 或缺少 `RuntimeClass: nvidia`） | 执行 `crictl info \| grep -E 'defaultRuntimeName\|BinaryName'` 确认 `nvidia` 已注入隔离 `/etc/k8s-containerd/config.toml` 并重启 `k8s-containerd` |
| Pod 卡在 `CreateContainerConfigError` 或 cgroup 启动失败 | Ubuntu 24.04（cgroup v2）下 `nvidia` 运行时未开启 `SystemdCgroup = true` | 核验 `crictl info \| grep SystemdCgroup` 均返回 `true`（`nvidia-ctk 1.20.2` 会自动继承 `runc` 的 `SystemdCgroup = true`） |
| 离线节点 `apt-get` 报 `Permission denied` 或尝试连接 `archive.ubuntu.com` | `/tmp/t4-offline` 权限不足（`_apt` 不可读）或未加 `-o Dir::Etc::sourceparts=-` | 执行 `chmod -R a+rX /tmp/t4-offline` 并严格带上 `-o Dir::Etc::sourcelist=... -o Dir::Etc::sourceparts=-` |
| 在线节点拉取 `nvcr.io` 镜像报 `404 Not Found` from `sealos.hub:5000` | `/etc/image-cri-shim.yaml` 中 `force: true` 拦截了未入库的外部镜像 | 在线拉取外网镜像时设 `force: false` 并重启 `image-cri-shim`；或先用 `skopeo copy` 同步至 `sealos.hub:5000` |
| GPU 节点 Pod 访问其他节点 Service 超时 | 未加载 `ipip` 模块或 `DOCKER-USER` 未放行 `100.64.0.0/10` | 检查 `lsmod \| grep ipip` 与 `sudo iptables -S DOCKER-USER` |

### 7.3 NVIDIA GPU 节点安全下线退群（零影响宿主机 Docker）

```bash
# 1. 在 Master 1 驱逐业务 Pod 并移除节点
kubectl drain <节点名> --ignore-daemonsets --delete-emptydir-data
kubectl delete node <节点名>

# 2. 登录该 GPU 节点执行第 0 章无损清理，再按需停用 K8s 侧隔离服务
sudo systemctl disable --now kubelet image-cri-shim k8s-containerd
# 宿主机 docker.service、containerd.service 及运行中 GPU 模型容器全程不受任何影响
```
