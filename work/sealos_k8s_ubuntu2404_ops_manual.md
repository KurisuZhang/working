# Ubuntu 24.04 + Sealos 生产级 K8s 集群部署与离线扩充操作手册（通用精简版）

本手册面向 **Ubuntu 24.04（amd64）多网卡服务器**，采用 **「公网阶段仅搭建单台种子主节点（Master 1）跑通全栈并缓存离线物料 → 断网隔离 → 其余 Worker / Master 节点全部纯离线扩充」** 的交付模式。全程使用普通运维账号 **`k8sadmin` + SSH 密码登录**（无需配置 SSH 免密密钥），所有代码块均已控制单次粘贴长度并支持幂等重跑。

> **核心避坑提要**：
> 1. **前置清理幂等无损**：曾装过 K8s 或中途部署失败的机器，先跑一遍 **第 0 章** 即可彻底清除半成品状态、僵尸挂载与残留防火墙链（保留 `/data/offline-bundle` 缓存与 `/opt/host-docker` 独立容器）。
> 2. **全篇零主机名硬编码**：主机名全程通过 `$(hostnamectl --static)` 动态获取，仅需在第 2.3 节修改一次 `MASTER_IP` 与 `CLUSTER_CIDR` 即可全局生效。
> 3. **双层运行时预检避坑**：Sealos 不仅在 `Check` 阶段检查 `which containerd`，还会在 `Bootstrap` 阶段检查系统默认 `PATH` 中的 `which docker`。不保留旧 Docker 的节点直接清理系统包；需保留宿主机 Docker 的节点按 **第 9 章** 将包括客户端 `docker` 在内的全套文件隔离至 `/opt/host-docker/bin`（使用 `host-docker.service`），彻底绕开两道拦截。

---

## 0. 前置清理：彻底清除旧 K8s / Sealos 残留（全新机器跳过，失败重跑必做）

若机器此前装过 K8s 未卸载干净，或上一次 `sealos apply` 中途报错退出，按顺序执行以下两小段命令恢复纯净状态（**不会删除 `/data/offline-bundle` 缓存，也不会影响已按第 9 章隔离在 `/opt/host-docker` 下的独立 Docker 容器**）：

```bash
# 0.1 重置 Sealos / kubeadm 状态并停止残留系统服务与进程
sudo sealos reset --force 2>/dev/null || true
sudo kubeadm reset -f --cri-socket unix:///run/containerd/containerd.sock 2>/dev/null || true
sudo systemctl disable --now kubelet registry image-cri-shim 2>/dev/null || true
sudo pkill -9 -f 'kube-apiserver|kube-controller-manager|kube-scheduler|kube-proxy|--data-dir=/var/lib/etcd|lvscare|image-cri-shim|calico-node' 2>/dev/null || true

# 若未运行系统级 apt 版 Docker，一并清理系统路径下的 docker / containerd（保留 /opt/host-docker）
if ! systemctl is-active --quiet docker; then
  sudo systemctl disable --now docker.socket docker containerd 2>/dev/null || true
  sudo apt-get remove -y docker-ce docker-ce-cli containerd.io docker.io containerd runc \
    docker-buildx-plugin docker-compose-plugin podman-docker 2>/dev/null || true
  sudo rm -f /etc/systemd/system/containerd.service /usr/local/bin/docker /usr/local/bin/docker-* /usr/local/bin/dockerd
fi
sudo rm -rf /etc/systemd/system/kubelet.service* /etc/systemd/system/registry.service /etc/systemd/system/image-cri-shim.service
sudo systemctl daemon-reload
```

```bash
# 0.2 卸载残留挂载点（防僵尸挂载与 busy 报错），清除目录、虚拟网卡与 KUBE-/cali- 防火墙链
findmnt -rn -o TARGET | grep -E '^/var/lib/kubelet(/|$)|^/run/netns/cni-|^/var/lib/containers/storage/overlay/' | sort -r | xargs -r sudo umount -l
sudo umount -l /var/lib/sealos 2>/dev/null || true
if ! systemctl is-active --quiet containerd; then sudo umount -l /var/lib/containerd 2>/dev/null || true; fi

sudo rm -rf /etc/kubernetes /var/lib/kubelet /var/lib/etcd \
            /etc/cni /opt/cni /var/lib/cni /var/lib/calico /etc/calico \
            /var/lib/registry /etc/registry /etc/image-cri-shim.yaml \
            /var/lib/sealos /data/sealos /data/sealos-home \
            /root/.sealos /root/.kube "$HOME/.kube" \
            /usr/bin/kubeadm /usr/bin/kubelet /usr/bin/kubectl /usr/bin/crictl \
            /usr/bin/image-cri-shim /usr/local/bin/lvscare
if ! systemctl is-active --quiet containerd; then
  sudo rm -rf /etc/containerd /run/containerd /var/lib/containerd /data/containerd
fi

sudo sed -i -E '/\b(apiserver\.cluster\.local|sealos\.hub)\b/d' /etc/hosts
for dev in tunl0 vxlan.calico vxlan-v6.calico wireguard.cali wg-v6.cali kube-ipvs0 cni0 flannel.1; do
  sudo ip link delete "$dev" 2>/dev/null || true
done
ip -o link show | awk -F': ' '{print $2}' | cut -d'@' -f1 | grep '^cali' | xargs -r -n1 sudo ip link delete 2>/dev/null || true
sudo ipvsadm -C 2>/dev/null || true
sudo iptables-save | grep -vE 'KUBE-|cali-' | sudo iptables-restore
sudo ip6tables-save | grep -vE 'KUBE-|cali-' | sudo ip6tables-restore 2>/dev/null || true
```

---

## 1. 架构规划与版本矩阵

### 1.1 分阶段拓扑与 `/data` 落盘规划

| 交付阶段 | 节点角色 | 示例规划 | 核心职责 | `/data` 落盘目录 |
| :--- | :--- | :--- | :--- | :--- |
| **阶段一：公网单机建种** | **Master 1（种子主节点）** | 如 `10.157.64.3` | 控制面、etcd、`sealos.hub:5000` 仓库、Chrony 主源、Prometheus / Grafana / APISIX 存储 | `/data/containerd`、`/data/sealos`、`/data/sealos-home`、`/data/local-path-provisioner`、`/data/offline-bundle` |
| **阶段二：内网离线扩充** | **Worker 1..N（工作节点）** | 如 `10.157.64.2` | K8s 业务负载、宿主机独立 Docker 容器（可选）、业务本地存储 | `/data/containerd`、`/data/local-path-provisioner` |
| **阶段二：内网离线扩充** | **Master 2 & Master 3** | 如 `10.157.64.4/.5` | 3 节点高可用控制面与 etcd 集群（容错 1 台） | `/data/containerd` |

> **控制面台数原则**：etcd 基于 Raft 法定人数（$\lfloor N/2 \rfloor + 1$），2 台 Master 容错数为 0（任坏 1 台即瘫痪，故障率高于单机）。因此起步仅搭 **1 台 Master**，后续需高可用时按第 8.2 节**一次性离线加入 2 台新 Master 直升 3 节点**。

### 1.2 实测稳定版本矩阵

| 组件 | 版本 | 镜像源 / 说明 |
| :--- | :--- | :--- |
| **Sealos CLI** | `v5.1.2` | [labring/sealos Releases](https://github.com/labring/sealos/releases) |
| **Kubernetes 集群镜像** | `v1.31.11` | `registry.cn-shanghai.aliyuncs.com/labring/kubernetes:v1.31.11`（阿里云上海官方直连源；备用：`docker.1ms.run/labring/`） |
| **Helm 集群镜像** | `v3.19.2` | `registry.cn-shanghai.aliyuncs.com/labring/helm:v3.19.2`（须排在 Calico 之前） |
| **CNI 网络插件** | `v3.28.1` | `registry.cn-shanghai.aliyuncs.com/labring/calico:v3.28.1`（多网卡锁定业务网段 `$CLUSTER_CIDR`） |
| **本地存储制备器** | `v0.0.37` | `rancher/local-path-provisioner:v0.0.37`（修复 [CVE-2025-62878](https://orca.security/resources/blog/cve-2025-62878-rancher-local-path-provisioner/)） |
| **Prometheus 监控栈** | `93.4.1` | `kube-prometheus-stack` Chart `93.4.1`（含 Prometheus / Grafana / Alertmanager / Exporter） |
| **Apache APISIX 网关** | `2.18.x` | `apisix/apisix` Helm Chart（内置 Admin UI，配套修正 `bitnamilegacy/etcd` 镜像源） |

---

## 2. 种子主节点（Master 1）初始化（仅在 Master 1 执行）

### 2.1 创建 `k8sadmin` 账号并开启 SSH 密码登录（以初始 `root` 或管理员执行）

```bash
# 1. 创建 k8sadmin 账号并配置免密 sudo（已存在则自动跳过创建）
if ! id -u k8sadmin >/dev/null 2>&1; then
  sudo useradd -m -s /bin/bash -G sudo k8sadmin
else
  sudo usermod -s /bin/bash -aG sudo k8sadmin
fi
sudo passwd k8sadmin
echo 'k8sadmin ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/k8sadmin
sudo chmod 440 /etc/sudoers.d/k8sadmin && sudo visudo -cf /etc/sudoers.d/k8sadmin

# 2. 解除可能存在的 SSH 仅密钥限制（AuthenticationMethods publickey）并启用密码登录
for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; do
  if [ -f "$f" ]; then
    sudo sed -i 's/^[[:space:]]*AuthenticationMethods/#&/' "$f"
    sudo sed -i 's/^[[:space:]]*PasswordAuthentication[[:space:]]\+no/PasswordAuthentication yes/I' "$f"
  fi
done
sudo sshd -t && (sudo systemctl restart ssh || sudo systemctl restart sshd)
sudo sshd -T | grep -Ei '^(passwordauthentication|authenticationmethods|allowusers)\b'

# 3. 切换至 k8sadmin 执行后续所有步骤
su - k8sadmin
```

### 2.2 挂载数据盘到 `/data`（无独立数据盘或 `/data` 已挂载请看下方说明）

> **场景分支说明（无额外物理盘的机器）**：
> * 若本机**没有额外物理数据盘**，直接将数据存放在系统盘根分区的 `/data` 目录即可，**请跳过下方格式化与挂载代码块**（Ubuntu 24.04 系统盘默认的 `ext4` 原生支持 `overlayfs` 所需的 `d_type`，无需 XFS）。
> * **无数据盘机器必查（LVM 根分区扩容）**：Ubuntu 24.04 Server 默认开启 LVM 安装时，往往只给根分区 `/` 分了 `100G`，剩余空间闲置在卷组中。为避免后续镜像与监控数据触发 Kubelet `85%` 磁盘驱逐阈值，请先执行以下命令检查并在线吃满整块系统盘（若非 LVM 或 `VFree` 为 `0` 则无需扩容）：
>   ```bash
>   df -h / && sudo vgs
>   # 若上方 vgs 显示存在空闲 VFree，执行下一行一键无损扩容根分区：
>   sudo lvextend -l +100%FREE -r /dev/mapper/ubuntu--vg-ubuntu--lv
>   sudo mkdir -p /data
>   ```
>   *(若系统盘总容量本身较小如 `<200G`，建议在第 5.1 节生成 `kps-values.yaml` 时将 Prometheus 的 `retentionSize: "80GB"` 调小至 `"20GB"`。)*

有独立物理数据盘的机器执行以下挂载步骤：

```bash
# 1. 查看磁盘列表，将 DATA_DISK 替换为实际数据盘设备名；若已有文件系统则跳过 mkfs.xfs
lsblk -f
export DATA_DISK=/dev/sdb
sudo blkid "$DATA_DISK"
sudo apt-get update && sudo apt-get install -y xfsprogs
sudo mkfs.xfs "$DATA_DISK"

# 2. 挂载至 /data 并按 UUID 写入 /etc/fstab（确认输出 ftype=1）
sudo mkdir -p /data && sudo mount "$DATA_DISK" /data
xfs_info /data | grep -o 'ftype=[01]'
UUID=$(sudo blkid -s UUID -o value "$DATA_DISK")
FSTYPE=$(sudo blkid -s TYPE -o value "$DATA_DISK")
grep -q "$UUID" /etc/fstab || echo "UUID=$UUID /data $FSTYPE defaults,nofail 0 0" | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount -a
```

### 2.3 配置全局环境变量、内核参数、运行时清理与挂载目录

> **提示**：① 将下方第 1 段中的 `MASTER_IP` 与 `CLUSTER_CIDR` 改为本机实际业务网卡 IP 与网段（全篇仅改这一处）；② 若本机跑有**必须保留的旧 Docker 容器**，请先按 **第 9.2 节** 完成无损隔离，再执行下方步骤。

```bash
# Step 1：持久化全局环境变量（请按实际环境修改这两项！）并写入 /etc/hosts、关闭 Swap 与防火墙
cat << 'EOF' | sudo tee /etc/profile.d/k8s-cluster-vars.sh
export MASTER_IP="10.157.64.3"
export CLUSTER_CIDR="10.157.64.0/24"
EOF
source /etc/profile.d/k8s-cluster-vars.sh

MY_HOST=$(hostnamectl --static)
sudo sed -i -E "s/^(127\.0\.1\.1[[:space:]]+.*\b${MY_HOST}\b)/#\1/" /etc/hosts
grep -qE "^[[:space:]]*${MASTER_IP}[[:space:]]+${MY_HOST}([[:space:]]|$)" /etc/hosts || \
  echo "${MASTER_IP} ${MY_HOST}" | sudo tee -a /etc/hosts

sudo swapoff -a && sudo sed -i '/\sswap\s/s/^#*/#/' /etc/fstab && sudo systemctl mask swap.target
sudo systemctl disable --now ufw unattended-upgrades apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true
```

```bash
# Step 2：加载内核模块、配置多网卡 sysctl 参数并安装基础工具包
cat << 'EOF' | sudo tee /etc/modules-load.d/k8s.conf
overlay
br_netfilter
ip_vs
ip_vs_rr
ip_vs_wrr
ip_vs_sh
nf_conntrack
EOF
for m in overlay br_netfilter ip_vs ip_vs_rr ip_vs_wrr ip_vs_sh nf_conntrack; do sudo modprobe "$m"; done

cat << 'EOF' | sudo tee /etc/sysctl.d/99-k8s.conf
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
net.ipv4.conf.all.rp_filter         = 2
net.ipv4.conf.default.rp_filter     = 2
fs.inotify.max_user_instances       = 8192
fs.inotify.max_user_watches         = 524888
vm.max_map_count                    = 262144
EOF
sudo sysctl --system

sudo apt-get update
sudo apt-get install -y chrony socat conntrack ipset ipvsadm curl wget jq rsync ca-certificates skopeo dpkg-dev
```

```bash
# Step 3：清理系统默认 PATH 下的 docker / containerd 冲突包，挂载 /data 目录并启动 Chrony 主时间源
source /etc/profile.d/k8s-cluster-vars.sh
sudo mkdir -p /data/offline-bundle/{bin,images,charts,debs}
sudo chown -R k8sadmin:k8sadmin /data/offline-bundle

sudo systemctl disable --now docker.socket docker containerd 2>/dev/null || true
sudo apt-get remove -y docker-ce docker-ce-cli containerd.io docker.io containerd runc \
  docker-buildx-plugin docker-compose-plugin podman-docker 2>/dev/null || true
sudo rm -rf /etc/containerd /run/containerd /usr/local/bin/docker /usr/local/bin/docker-* /usr/local/bin/dockerd
# 确认 sudo 默认 PATH 中无 docker 与 containerd（必须输出 "OK: 运行时预检通过"）
sudo env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin sh -c '! command -v docker && ! command -v containerd' \
  && echo "OK: 运行时预检通过"

sudo umount -l /var/lib/containerd /var/lib/sealos 2>/dev/null || true
sudo rm -rf /var/lib/containerd /var/lib/sealos
sudo mkdir -p /data/containerd /var/lib/containerd /data/sealos/data /var/lib/sealos
# 注意：此处必须用 x-systemd.requires-mounts-for=/data（而非 x-systemd.requires=/data），
# 以同时兼容「有独立 /data 数据盘」和「无独立盘直接用系统盘 /data 目录」两种机器，防止无数据盘机器重启后因缺少 data.mount 掉挂载
grep -q '/data/containerd' /etc/fstab || \
  echo '/data/containerd  /var/lib/containerd  none  bind,nofail,x-systemd.requires-mounts-for=/data  0 0' | sudo tee -a /etc/fstab
grep -q '/data/sealos' /etc/fstab || \
  echo '/data/sealos      /var/lib/sealos      none  bind,nofail,x-systemd.requires-mounts-for=/data  0 0' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount -a
ls -ld /var/lib/sealos/data && findmnt /var/lib/containerd /var/lib/sealos

cat << EOF | sudo tee /etc/chrony/chrony.conf
pool ntp.aliyun.com iburst
pool cn.pool.ntp.org iburst
driftfile /var/lib/chrony/chrony.drift
makestep 1.0 3
rtcsync
allow ${CLUSTER_CIDR}
local stratum 10
EOF
sudo systemctl enable --now chrony && sudo systemctl restart chrony
```

---

## 3. 部署单 Master K8s 种子集群

### 3.1 安装 Sealos CLI 并生成单 Master `Clusterfile`

```bash
(
  set -euo pipefail
  source /etc/profile.d/k8s-cluster-vars.sh
  mkdir -p /data/offline-bundle/bin && cd /data/offline-bundle/bin

  if [ ! -x /usr/local/bin/sealos ]; then
    wget -O sealos_5.1.2_linux_amd64.tar.gz \
      https://github.com/labring/sealos/releases/download/v5.1.2/sealos_5.1.2_linux_amd64.tar.gz
    tar -zxvf sealos_5.1.2_linux_amd64.tar.gz sealos
    sudo install -m 755 sealos /usr/local/bin/sealos
  fi

  sudo mkdir -p /data/sealos-home /var/lib/sealos/data
  sudo test -L /root/.sealos || { sudo rm -rf /root/.sealos && sudo ln -s /data/sealos-home /root/.sealos; }

  read -rsp "请输入 k8sadmin 的 SSH 密码: " SSH_PASS < /dev/tty && echo
  sudo sealos gen \
    registry.cn-shanghai.aliyuncs.com/labring/kubernetes:v1.31.11 \
    registry.cn-shanghai.aliyuncs.com/labring/helm:v3.19.2 \
    registry.cn-shanghai.aliyuncs.com/labring/calico:v3.28.1 \
    --masters "${MASTER_IP}" \
    -u k8sadmin \
    -p "${SSH_PASS}" \
    --output /data/offline-bundle/Clusterfile
  unset SSH_PASS
  sudo chown k8sadmin:k8sadmin /data/offline-bundle/Clusterfile
  chmod 600 /data/offline-bundle/Clusterfile
  head -n 5 /data/offline-bundle/Clusterfile
)
```

### 3.2 启动集群并配置 `kubectl` 与多网卡 Calico 网段

```bash
(
  set -euo pipefail
  source /etc/profile.d/k8s-cluster-vars.sh

  # 若存在前次未跑完的半成品状态，自动清理并恢复 /var/lib/sealos 挂载点后再 apply
  if [ ! -f /etc/kubernetes/admin.conf ] && [ -d /data/sealos-home/default ]; then
    sudo sealos reset --force 2>/dev/null || true
    sudo mkdir -p /data/sealos/data /var/lib/sealos
    sudo mount -a && sudo mkdir -p /var/lib/sealos/data
  fi

  sudo sealos apply -f /data/offline-bundle/Clusterfile

  if [ -d /run/containers ]; then
    sudo chmod 755 /run/containers
    sudo chown -R "$(id -u):$(id -g)" "/run/containers/$(id -u)" 2>/dev/null || true
  fi
  mkdir -p ~/.kube
  sudo cp -f /etc/kubernetes/admin.conf ~/.kube/config
  sudo chown "$(id -u):$(id -g)" ~/.kube/config && chmod 600 ~/.kube/config

  kubectl taint nodes "$(hostnamectl --static)" node-role.kubernetes.io/control-plane=:NoSchedule --overwrite
  kubectl patch installation default --type=merge \
    -p "{\"spec\":{\"calicoNetwork\":{\"nodeAddressAutodetectionV4\":{\"firstFound\":null,\"interface\":null,\"canReach\":null,\"kubernetes\":null,\"cidrs\":[\"${CLUSTER_CIDR}\"]}}}}"

  kubectl get nodes -o wide
  kubectl get pods -A
)
```

---

## 4. 部署本地存储（`local-path-provisioner` + 防误删保护）

以下两小段配置让存储制备器与临时建目录的 `helperPod` 容忍控制面污点（在单节点 Master 1 上直接可用，后续扩入的 Worker 节点也自动生效），并创建 `local-path-retain`（`Retain` 策略）保护监控数据：

```bash
# 4.1 同步镜像至内置私有仓库 sealos.hub:5000（优先走高带宽国内加速源）并部署基础清单
(
  set -euo pipefail
  [ -d /run/containers ] && sudo chmod 755 /run/containers && sudo chown -R "$(id -u):$(id -g)" "/run/containers/$(id -u)" 2>/dev/null || true
  sudo mkdir -p /data/local-path-provisioner

  for img in rancher/local-path-provisioner:v0.0.37 library/busybox:1.36; do
    if skopeo inspect --creds=admin:passw0rd --tls-verify=false "docker://sealos.hub:5000/${img}" >/dev/null 2>&1; then
      echo "Already synced: sealos.hub:5000/${img}"; continue
    fi
    ok=0
    for reg in swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io docker.1ms.run docker.xuanyuan.me m.daocloud.io/docker.io; do
      rc=0; echo "Syncing ${reg}/${img} -> sealos.hub:5000/${img}"
      skopeo --command-timeout 180s copy --src-no-creds --dest-creds=admin:passw0rd --dest-tls-verify=false \
        "docker://${reg}/${img}" "docker://sealos.hub:5000/${img}" < /dev/null || rc=$?
      if [ "$rc" -eq 0 ]; then ok=1; break; fi
      if [ "$rc" -eq 130 ] || [ "$rc" -eq 143 ]; then exit "$rc"; fi
    done
    [ "$ok" -eq 1 ] || { echo "ERROR: 镜像同步失败 ${img}" >&2; exit 1; }
  done

  curl -fsSL https://fastly.jsdelivr.net/gh/rancher/local-path-provisioner@v0.0.37/deploy/local-path-storage.yaml \
    -o /data/offline-bundle/charts/local-path-storage.yaml
  sed -i 's|image: .*local-path-provisioner.*|image: sealos.hub:5000/rancher/local-path-provisioner:v0.0.37|g' \
    /data/offline-bundle/charts/local-path-storage.yaml
  kubectl apply -f /data/offline-bundle/charts/local-path-storage.yaml
)
```

```bash
# 4.2 配置 /data 存储路径、helperPod 控制面污点容忍及防误删 local-path-retain StorageClass
cat << 'EOF' | tee /data/offline-bundle/charts/local-path-custom.yaml | kubectl apply -f -
apiVersion: v1
kind: ConfigMap
metadata:
  name: local-path-config
  namespace: local-path-storage
data:
  config.json: |-
    {"nodePathMap":[{"node":"DEFAULT_PATH_FOR_NON_LISTED_NODES","paths":["/data/local-path-provisioner"]}]}
  setup: |-
    #!/bin/sh
    set -eu
    mkdir -m 0777 -p "$VOL_DIR"
  teardown: |-
    #!/bin/sh
    set -eu
    rm -rf "$VOL_DIR"
  helperPod.yaml: |-
    apiVersion: v1
    kind: Pod
    metadata:
      name: helper-pod
    spec:
      priorityClassName: system-node-critical
      tolerations:
        - key: node.kubernetes.io/disk-pressure
          operator: Exists
          effect: NoSchedule
        - key: node-role.kubernetes.io/control-plane
          operator: Exists
          effect: NoSchedule
      containers:
        - name: helper-pod
          image: sealos.hub:5000/library/busybox:1.36
          imagePullPolicy: IfNotPresent
---
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: local-path-retain
provisioner: rancher.io/local-path
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Retain
EOF

kubectl patch storageclass local-path \
  -p '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}'
kubectl -n local-path-storage patch deploy local-path-provisioner \
  -p '{"spec":{"template":{"spec":{"tolerations":[{"key":"node-role.kubernetes.io/control-plane","operator":"Exists","effect":"NoSchedule"}]}}}}'
kubectl -n local-path-storage rollout status deploy/local-path-provisioner
kubectl get sc
```

---

## 7. 断网隔离前（Air-Gap Cutover）离线归档与全量镜像核验

> **镜像存储说明**：
> * **日常断网扩容新节点（第 8 章）**：第 4～6 章的 `skopeo copy` **已经将 `local-path` 等所有组件镜像直接存入了本机运行的私有镜像库 `sealos.hub:5000`**（K8s 与 Calico 镜像也在其中），新节点入群时直接通过内网从 `sealos.hub:5000` 拉取。

```bash
# 1. 导出 Sealos 集群引导镜像包与本地离线 APT 依赖库（供第 8 章新节点免外网初始化）
cd /data/offline-bundle/images
for item in "kubernetes:v1.31.11:kubernetes-v1.31.11.tar" \
            "helm:v3.19.2:helm-v3.19.2.tar" \
            "calico:v3.28.1:calico-v3.28.1.tar"; do
  name="${item%%:*}"; rest="${item#*:}"; tag="${rest%%:*}"; out="${rest#*:}"
  ref=$(sudo sealos images | awk -v p="labring/${name}" -v t="${tag}" '$1 ~ p && $2 == t {print $1":"$2; exit}')
  sudo sealos save -o "${out}" "${ref}"
done

cd /data/offline-bundle/debs
LC_ALL=C apt-cache depends --recurse --no-recommends --no-suggests \
  --no-conflicts --no-breaks --no-replaces --no-enhances \
  xfsprogs chrony socat conntrack ipset ipvsadm curl wget jq rsync ca-certificates \
  | grep -E '^[a-zA-Z0-9]' | sed 's/:any$//' | sort -u \
  | while read -r pkg; do
      cand=$(LC_ALL=C apt-cache policy "$pkg" | awk '/Candidate:/ {print $2}')
      if [ -n "$cand" ] && [ "$cand" != "(none)" ]; then apt-get download "$pkg"; fi
    done
dpkg-scanpackages . /dev/null | gzip -9c > Packages.gz
```

```bash
# 2. 核验 sealos.hub:5000 内已包含全部组件镜像，并将整座私有镜像库归档落盘为 sealos-hub-registry.tar.gz
(
  set -euo pipefail
  PROTO="http"
  curl -fsS -u admin:passw0rd http://sealos.hub:5000/v2/ >/dev/null 2>&1 || PROTO="https"
  REPOS=$(curl -fsSk -u admin:passw0rd "${PROTO}://sealos.hub:5000/v2/_catalog?n=1000" | jq -r '.repositories[]' | sort)
  echo "=== sealos.hub:5000 当前已保存的全量镜像仓库 ($(echo "$REPOS" | wc -l) 个) ==="
  echo "$REPOS"

  for must in rancher/local-path-provisioner prometheus/prometheus grafana/grafana apache/apisix bitnamilegacy/etcd; do
    echo "$REPOS" | grep -qx "$must" || { echo "[错误] 镜像库缺少 $must，请先完成对应章节同步！" >&2; exit 1; }
  done

  REG_DIR=$(sudo awk '/rootdirectory:/ {print $2}' /etc/registry/registry_config.yml 2>/dev/null | tr -d '"'\''' || true)
  sudo test -d "${REG_DIR:-}" || REG_DIR="/var/lib/sealos/data/default/rootfs/registry"
  sudo test -d "$REG_DIR" || REG_DIR="/var/lib/registry"
  sudo tar -czf /data/offline-bundle/images/sealos-hub-registry.tar.gz -C "$REG_DIR" .
  sudo chown "$(id -u):$(id -g)" /data/offline-bundle/images/sealos-hub-registry.tar.gz
  ls -lh /data/offline-bundle/images/
)
```

```bash
# 3. 验收全集群容器实际拉取镜像均来自 sealos.hub:5000、网关与 Grafana 正常且无异常采集目标
source /etc/profile.d/k8s-cluster-vars.sh
kubectl get pods -A -o jsonpath='{.items[*].status.initContainerStatuses[*].image}{" "}{.items[*].status.containerStatuses[*].image}' \
  | tr ' ' '\n' | grep -v '^$' | sort -u
curl -sI "http://${MASTER_IP}:30300/login" | head -n 5
curl -sI "http://${MASTER_IP}:30080" | head -n 5

PROM_IP=$(kubectl -n monitoring get svc kube-prometheus-stack-prometheus -o jsonpath='{.spec.clusterIP}')
curl -fsS "http://${PROM_IP}:9090/api/v1/targets" \
  | jq -r '.data.activeTargets[] | select(.health != "up") | "\(.labels.job) \(.labels.instance): \(.lastError)"'
```

> **纯离线灾备重装恢复备查**：若未来在新机房无网建群，先 `sudo sealos load -i /data/offline-bundle/images/*.tar`（不含 `sealos-hub-registry.tar.gz`）完成集群启动，再执行 `sudo tar -xzf /data/offline-bundle/images/sealos-hub-registry.tar.gz -C "$REG_DIR" && sudo systemctl restart registry`，即可离线直接 `kubectl apply` / `helm install` 恢复存储、Prometheus 与 APISIX。

确认以上检查全部正常（最后一条输出为空）后，即可切断外网进入纯内网环境。

---

## 8. 断网隔离后：纯离线扩充新 Worker 与新 Master

除种子主节点外的所有其他节点均无需联网，统一按以下 **2 个阶段** 扩充入群（若新节点曾装过旧 K8s，先跑一遍 **第 0 章**）。

### 8.1 阶段 1：登录「待扩充新节点」执行纯离线初始化

先在 Master 1 将离线 APT 包拷至新节点：`scp -r /data/offline-bundle/debs root@<新节点IP>:/tmp/`，随后登录新节点分段执行：

```bash
# Step 1：使用本地离线 APT 源安装基础包，创建同名同密码 k8sadmin 并放开 SSH 密码登录
echo "deb [trusted=yes] file:/tmp/debs ./" | sudo tee /etc/apt/sources.list.d/offline-local.list
sudo apt-get -o Dir::Etc::sourcelist="sources.list.d/offline-local.list" \
  -o Dir::Etc::sourceparts="-" -o APT::Get::List-Cleanup="0" update
sudo apt-get -o Dir::Etc::sourcelist="sources.list.d/offline-local.list" \
  -o Dir::Etc::sourceparts="-" install -y --no-install-recommends \
  xfsprogs chrony socat conntrack ipset ipvsadm curl wget jq rsync ca-certificates

if ! id -u k8sadmin >/dev/null 2>&1; then
  sudo useradd -m -s /bin/bash -G sudo k8sadmin
else
  sudo usermod -s /bin/bash -aG sudo k8sadmin
fi
sudo passwd k8sadmin
echo 'k8sadmin ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/k8sadmin
sudo chmod 440 /etc/sudoers.d/k8sadmin && sudo visudo -cf /etc/sudoers.d/k8sadmin

for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; do
  if [ -f "$f" ]; then
    sudo sed -i 's/^[[:space:]]*AuthenticationMethods/#&/' "$f"
    sudo sed -i 's/^[[:space:]]*PasswordAuthentication[[:space:]]\+no/PasswordAuthentication yes/I' "$f"
  fi
done
sudo sshd -t && (sudo systemctl restart ssh || sudo systemctl restart sshd)
```

> **场景分支（无额外物理数据盘的新节点）**：若该节点没有额外物理盘、直接使用系统盘 `/data`，**请跳过下方 Step 2 挂载代码块**；如系统盘使用了默认 LVM 且根分区 `/` 未分配满（`df -h / && sudo vgs` 看到有空闲 `VFree`），先执行一行 `sudo lvextend -l +100%FREE -r /dev/mapper/ubuntu--vg-ubuntu--lv` 在线扩容根分区即可（`/data` 与 `/data/local-path-provisioner` 目录会在 Step 4 自动创建）。

```bash
# Step 2（有独立物理数据盘时执行）：挂载数据盘至 /data（按 lsblk -f 替换 DATA_DISK；已有文件系统或已挂载则按需跳过）
lsblk -f
export DATA_DISK=/dev/sdb
sudo blkid "$DATA_DISK"
sudo mkfs.xfs "$DATA_DISK"

sudo mkdir -p /data && sudo mount "$DATA_DISK" /data
sudo mkdir -p /data/local-path-provisioner
UUID=$(sudo blkid -s UUID -o value "$DATA_DISK")
FSTYPE=$(sudo blkid -s TYPE -o value "$DATA_DISK")
grep -q "$UUID" /etc/fstab || echo "UUID=$UUID /data $FSTYPE defaults,nofail 0 0" | sudo tee -a /etc/fstab
```

> **重要分支**：若该新节点上跑有**需要保留的宿主机 Docker 容器**，请先跳到 **第 9.2 节** 完成无损解耦，再回来执行下方 Step 3！

```bash
# Step 3：配置内核参数、清理系统级运行时冲突、挂载 /data/containerd 并指向 Master 1 时间源
export MASTER_IP="10.157.64.3"   # <-- 替换为 Master 1 实际 IP

sudo sed -i -E "s/^(127\.0\.1\.1[[:space:]]+.*\b$(hostnamectl --static)\b)/#\1/" /etc/hosts
sudo swapoff -a && sudo sed -i '/\sswap\s/s/^#*/#/' /etc/fstab && sudo systemctl mask swap.target
sudo systemctl disable --now ufw unattended-upgrades apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true

cat << 'EOF' | sudo tee /etc/modules-load.d/k8s.conf
overlay
br_netfilter
ip_vs
ip_vs_rr
ip_vs_wrr
ip_vs_sh
nf_conntrack
EOF
for m in overlay br_netfilter ip_vs ip_vs_rr ip_vs_wrr ip_vs_sh nf_conntrack; do sudo modprobe "$m"; done

cat << 'EOF' | sudo tee /etc/sysctl.d/99-k8s.conf
net.bridge.bridge-nf-call-iptables  = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward                 = 1
net.ipv4.conf.all.rp_filter         = 2
net.ipv4.conf.default.rp_filter     = 2
fs.inotify.max_user_instances       = 8192
fs.inotify.max_user_watches         = 524888
vm.max_map_count                    = 262144
EOF
sudo sysctl --system
```

```bash
# Step 4：清理系统默认 PATH 下的运行时冲突包、挂载 /data/containerd 并启动 Chrony
export MASTER_IP="10.157.64.3"   # <-- 替换为 Master 1 实际 IP

sudo systemctl disable --now docker.socket docker containerd 2>/dev/null || true
sudo apt-get remove -y docker-ce docker-ce-cli containerd.io docker.io containerd runc \
  docker-buildx-plugin docker-compose-plugin podman-docker 2>/dev/null || true
sudo rm -rf /etc/containerd /run/containerd /usr/local/bin/docker /usr/local/bin/docker-* /usr/local/bin/dockerd
sudo env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin sh -c '! command -v docker && ! command -v containerd' \
  && echo "OK: 运行时预检通过"

sudo umount -l /var/lib/containerd 2>/dev/null || true
sudo rm -rf /var/lib/containerd
sudo mkdir -p /data/containerd /var/lib/containerd /data/local-path-provisioner
# 使用 x-systemd.requires-mounts-for=/data 同时兼容「有独立数据盘」与「无数据盘走系统盘 /data」两种节点，防重启掉挂载
grep -q '/data/containerd' /etc/fstab || \
  echo '/data/containerd  /var/lib/containerd  none  bind,nofail,x-systemd.requires-mounts-for=/data  0 0' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount -a

cat << EOF | sudo tee /etc/chrony/chrony.conf
server ${MASTER_IP} iburst
driftfile /var/lib/chrony/chrony.drift
makestep 1.0 3
rtcsync
EOF
sudo systemctl enable --now chrony && sudo systemctl restart chrony
chronyc sources -v
```

### 8.2 阶段 2：回到种子主节点（Master 1）执行 `sealos add` 离线扩充

```bash
# === A. 离线加入新 Worker（将 NEW_WORKER_IP 替换为新节点实际 IP）===
source /etc/profile.d/k8s-cluster-vars.sh
export NEW_WORKER_IP="10.157.64.2"
sudo sealos add --nodes "${NEW_WORKER_IP}"

kubectl get nodes -o wide
ssh -t "k8sadmin@${NEW_WORKER_IP}" "systemctl is-active containerd kubelet"
```

```bash
# === B. 离线加入新 Master 控制面节点（单次加入 1 台写单个 IP；推荐凑齐奇数台 1 台或 3 台以保障 etcd 容错）===
source /etc/profile.d/k8s-cluster-vars.sh
export NEW_MASTER_IP="10.157.64.4"   # 如一次加入两台可写 "10.157.64.4,10.157.64.5"
sudo sealos add --masters "${NEW_MASTER_IP}"

ETCD_POD="etcd-$(hostnamectl --static)"
kubectl -n kube-system exec -it "${ETCD_POD}" -- etcdctl \
  --endpoints="https://${MASTER_IP}:2379,https://${NEW_MASTER_IP}:2379" \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint health -w table

# 将新增 Master IP 追加到 kps-values.yaml 的 kubeEtcd.endpoints 后离线升级监控
helm upgrade kube-prometheus-stack \
  /data/offline-bundle/charts/kube-prometheus-stack-93.4.1.tgz \
  -n monitoring \
  -f /data/offline-bundle/charts/kps-values.yaml
```

> **节点安全下线（备查）**：先 `kubectl drain <节点名> --ignore-daemonsets --delete-emptydir-data`，再执行 `sudo sealos delete --nodes <节点IP>`（或 `--masters <节点IP>`）。

---

## 9. 宿主机 Docker 与 K8s 独立解耦共存指南（双向全场景）

### 9.1 双运行时隔离原理

Sealos 部署 K8s 时有两道拦截：① `Check` 阶段检查 `which containerd`；② `Bootstrap`（`init.sh`）阶段检查 `which docker`。同时 Docker 启动会将 `iptables FORWARD` 设为 `DROP`。统一隔离标准如下：

* **K8s 运行时**：独占 `/usr/bin/containerd`、`/run/containerd/containerd.sock` 与 `/data/containerd`。
* **宿主机独立 Docker**：将**包含客户端 `docker` CLI 在内的全套二进制**放入 **`/opt/host-docker/bin`**（不在 `sudo` 默认 `secure_path` 中，使 Sealos 两道检查均看不到 `docker` 与 `containerd`），服务命名为 **`host-docker.service`**（自动拉起私有 `/var/run/docker/containerd/containerd.sock` 并放行 `DOCKER-USER` `100.64.0.0/10` 网段），仅通过 `/etc/profile.d/host-docker.sh` 对交互登录终端暴露 `docker` 命令。

---

### 9.2 场景一：先安装了 Docker（含运行中容器），后安装 / 加入 K8s

**执行时机**：在目标节点执行 `sealos apply` 或 `sealos add` **之前**按顺序运行以下两小段命令（原有 `/var/lib/docker` 容器与数据卷原封不动保留，恢复运行后装 K8s 全程零停机）：

```bash
# 9.2-A：备份运行中容器清单与本地镜像，将全套二进制拷入 /opt/host-docker/bin 并卸载冲突包
(
  set -euo pipefail
  sudo mkdir -p /data/host-docker-backup /opt/host-docker/bin /usr/local/libexec/docker/cli-plugins

  sudo docker ps --format '{{.Names}}' | sudo tee /data/host-docker-backup/running-containers.txt
  RUNNING_IMGS=$(sudo docker ps --format '{{.Image}}' | sort -u)
  if [ -n "$RUNNING_IMGS" ]; then
    # shellcheck disable=SC2086
    sudo docker save -o /data/host-docker-backup/running-images.tar $RUNNING_IMGS
  fi
  if [ -s /data/host-docker-backup/running-containers.txt ]; then
    xargs -r sudo docker update --restart=unless-stopped < /data/host-docker-backup/running-containers.txt
  fi

  for bin in docker dockerd docker-proxy docker-init containerd containerd-shim-runc-v2 containerd-shim runc ctr; do
    src=$(PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/opt/host-docker/bin command -v "$bin" 2>/dev/null || true)
    if [ -n "$src" ] && [ "$src" != "/opt/host-docker/bin/$bin" ]; then
      sudo cp -a "$src" /opt/host-docker/bin/
    fi
  done
  for pdir in /usr/libexec/docker/cli-plugins /usr/lib/docker/cli-plugins; do
    if [ -d "$pdir" ]; then sudo cp -a "$pdir"/* /usr/local/libexec/docker/cli-plugins/ 2>/dev/null || true; fi
  done

  for req in docker dockerd containerd containerd-shim-runc-v2 runc; do
    if [ ! -x "/opt/host-docker/bin/$req" ]; then
      echo "[错误] 缺少核心组件 /opt/host-docker/bin/$req，已中止卸载！" >&2
      exit 1
    fi
  done

  sudo systemctl disable --now docker.socket docker containerd 2>/dev/null || true
  sudo apt-get remove -y docker-ce docker-ce-cli containerd.io docker.io containerd runc \
    docker-buildx-plugin docker-compose-plugin podman-docker 2>/dev/null || true
  sudo rm -f /etc/systemd/system/docker.service /usr/local/bin/docker /usr/local/bin/dockerd \
             /usr/local/bin/docker-proxy /usr/local/bin/docker-init
)
```

```bash
# 9.2-B：同步原快照并清理系统级 containerd 残留，配置 /etc/docker/daemon.json
(
  set -euo pipefail
  if [ -d /var/lib/containerd ] && [ -n "$(sudo ls -A /var/lib/containerd 2>/dev/null)" ]; then
    sudo mkdir -p /var/lib/docker/containerd/daemon
    sudo rsync -aHAX /var/lib/containerd/ /var/lib/docker/containerd/daemon/
  fi
  sudo rm -rf /etc/containerd /run/containerd
  sudo find /var/lib/containerd -mindepth 1 -delete 2>/dev/null || true

  sudo mkdir -p /etc/docker
  if [ ! -f /etc/docker/daemon.json ]; then
    echo '{"registry-mirrors":["https://docker.1ms.run","https://docker.xuanyuan.me","https://docker.1panel.live"],"log-driver":"json-file","log-opts":{"max-size":"100m","max-file":"3"}}' | sudo tee /etc/docker/daemon.json
  elif grep -q '"fd://"' /etc/docker/daemon.json; then
    sudo cp -a /etc/docker/daemon.json /etc/docker/daemon.json.bak
    sudo jq 'del(.hosts)' /etc/docker/daemon.json.bak | sudo tee /etc/docker/daemon.json
  fi
  sudo groupadd -f docker
  id -u k8sadmin >/dev/null 2>&1 && sudo usermod -aG docker k8sadmin
  echo 'export PATH="$PATH:/opt/host-docker/bin"' | sudo tee /etc/profile.d/host-docker.sh
)
```

```bash
# 9.2-C：注册并启动独立 host-docker.service，恢复原有全部运行中容器
cat << 'UNIT' | sudo tee /etc/systemd/system/host-docker.service
[Unit]
Description=Isolated Host Docker Engine (Decoupled from Sealos K8s)
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
Environment=PATH=/opt/host-docker/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/opt/host-docker/bin/dockerd
ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT'
ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT'
ExecReload=/bin/kill -s HUP $MAINPID
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
Delegate=yes
KillMode=process
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload && sudo systemctl enable --now host-docker
if [ -s /data/host-docker-backup/running-containers.txt ]; then
  xargs -r sudo /opt/host-docker/bin/docker start < /data/host-docker-backup/running-containers.txt || true
fi
source /etc/profile.d/host-docker.sh
sudo /opt/host-docker/bin/docker ps
```

> **提示**：若您之前跑过旧版脚本在节点上创建过 `docker.service` 且 `/usr/local/bin/docker` 仍在，重新按上方 **9.2-A → 9.2-B** 跑一遍即可无缝切换为 `host-docker.service`（彻底消除 `docker already exist` 拦截）。

---

### 9.3 场景二：先安装了 K8s，后在节点上加装宿主机 Docker

> **严禁操作**：在已运行 Sealos K8s 的节点上，**严禁直接执行 `apt-get install docker-ce / docker.io`**！否则 `apt` 会覆盖 `/usr/bin/containerd` 与 `/etc/containerd/config.toml`（禁用 CRI 插件），导致 K8s 节点立即变为 `NotReady`。

#### 步骤 1：提取全套二进制至 `/opt/host-docker/bin`（以下两种取包方式任选其一）

```bash
# === 方式 A（推荐，支持提前缓存至 /data/offline-bundle/bin 供断网节点离线复用）：官方静态二进制包 ===
DOCKER_VER="29.2.1"
wget -O "/tmp/docker-${DOCKER_VER}.tgz" \
  "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_VER}.tgz"

sudo mkdir -p /opt/host-docker/bin /usr/local/libexec/docker/cli-plugins /tmp/docker-unpack
tar -xzf "/tmp/docker-${DOCKER_VER}.tgz" -C /tmp/docker-unpack
sudo install -m 755 /tmp/docker-unpack/docker/* /opt/host-docker/bin/
rm -rf /tmp/docker-unpack "/tmp/docker-${DOCKER_VER}.tgz"

# 可选：加装 docker compose 插件
sudo curl -fsSL https://github.com/docker/compose/releases/latest/download/docker-compose-linux-x86_64 \
  -o /usr/local/libexec/docker/cli-plugins/docker-compose && \
  sudo chmod +x /usr/local/libexec/docker/cli-plugins/docker-compose
```

```bash
# === 方式 B（国内源免海外下载备选）：仅用 apt-get download 下载 .deb 后解包提取（绝不执行 apt install！）===
mkdir -p /tmp/docker-debs /tmp/deb-unpack && cd /tmp/docker-debs
apt-get download docker.io containerd runc docker-compose-v2
for deb in ./*.deb; do dpkg-deb -x "$deb" /tmp/deb-unpack; done

sudo mkdir -p /opt/host-docker/bin /usr/local/libexec/docker/cli-plugins
for bin in docker dockerd docker-proxy docker-init containerd containerd-shim-runc-v2 ctr runc; do
  for dir in /tmp/deb-unpack/usr/bin /tmp/deb-unpack/usr/sbin; do
    if [ -f "$dir/$bin" ]; then sudo install -m 755 "$dir/$bin" /opt/host-docker/bin/; fi
  done
done
if [ -f /tmp/deb-unpack/usr/libexec/docker/cli-plugins/docker-compose ]; then
  sudo install -m 755 /tmp/deb-unpack/usr/libexec/docker/cli-plugins/docker-compose \
    /usr/local/libexec/docker/cli-plugins/
fi
cd ~ && rm -rf /tmp/docker-debs /tmp/deb-unpack
```

#### 步骤 2：配置数据落盘 `/data/docker`、注册 `host-docker.service` 并无损启动

```bash
sudo mkdir -p /data/docker /etc/docker
cat << 'JSON' | sudo tee /etc/docker/daemon.json
{
  "data-root": "/data/docker",
  "registry-mirrors": [
    "https://docker.1ms.run",
    "https://docker.xuanyuan.me",
    "https://docker.1panel.live"
  ],
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "100m",
    "max-file": "3"
  }
}
JSON

sudo groupadd -f docker
id -u k8sadmin >/dev/null 2>&1 && sudo usermod -aG docker k8sadmin
echo 'export PATH="$PATH:/opt/host-docker/bin"' | sudo tee /etc/profile.d/host-docker.sh

cat << 'UNIT' | sudo tee /etc/systemd/system/host-docker.service
[Unit]
Description=Isolated Host Docker Engine (Decoupled from Sealos K8s)
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
Environment=PATH=/opt/host-docker/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/opt/host-docker/bin/dockerd
ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT'
ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT'
ExecReload=/bin/kill -s HUP $MAINPID
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
Delegate=yes
KillMode=process
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT

sudo systemctl daemon-reload && sudo systemctl enable --now host-docker
source /etc/profile.d/host-docker.sh
sudo /opt/host-docker/bin/docker version
```

---

### 9.4 双运行时共存健康验证与注意事项

```bash
# 1. 确认宿主机 host-docker、K8s containerd 与 kubelet 三者各自处于 active 状态
systemctl is-active host-docker containerd kubelet

# 2. 确认 sudo 默认 PATH 下看不到 docker/containerd（确保后续任何 Sealos 扩容/升级均不冲突）
sudo env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin sh -c '! command -v docker && ! command -v containerd' \
  && echo "OK: 与 Sealos 零冲突"

# 3. 确认 DOCKER-USER 链已放行 K8s Pod 网段 100.64.0.0/10
sudo iptables -S DOCKER-USER
```

* **日常命令**：交互终端已通过 `/etc/profile.d/host-docker.sh` 自动加载 `PATH`（且 `k8sadmin` 已加入 `docker` 组，重登终端后直接敲 `docker ps`、`docker compose` 即可，无需加 `sudo`；若使用 `sudo` 请写全路径 `sudo /opt/host-docker/bin/docker`）。
* **端口避让**：宿主机 Docker 容器映射的端口请避开 K8s 端口（`10250`、`9100`、`30000-32767`；控制面避开 `2379-2381`、`5000`、`6443`、`10257`、`10259`；启用 Ingress 的节点空出 `80/443`）。

---

## 10. 离线镜像管理指南：全集群私有库分发 vs. 单节点/GPU 本地镜像直跑

### 10.1 内置离线镜像库（`sealos.hub:5000`）工作原理与选型对照

Sealos 部署 K8s 时已在集群内建好一套完整的离线镜像分发链路，其核心架构如下：

* **仓库服务端位置**：作为 `registry.service` 仅运行在 **Master 1（种子主节点）** 的 `:5000` 端口（默认基础认证 `admin:passw0rd`），底层数据存放在 `/var/lib/sealos/data/default/rootfs/registry`（已通过第 2.3 节 `bind mount` 落盘至 `/data/sealos` 数据盘）。
* **全集群免密、免证书拉取链路**：
  `Kubelet` → `image-cri-shim`（自动鉴权与域名代理）→ `containerd`（`k8s.io` 命名空间）→ `sealos.hub:5000`
  1. **内网域名自动解析**：无论是初始建群（`sealos apply`）还是后续离线扩容（`sealos add`），Sealos 都会自动在每台节点的 `/etc/hosts` 中写入 `<Master1_IP> sealos.hub`。
  2. **零 `imagePullSecrets` 开箱即用**：所有节点的 `image-cri-shim` 与 `containerd` 均已预置 `sealos.hub:5000` 信任配置及 `admin:passw0rd` 凭据。全集群任意 Namespace 下的 Pod 直接填写 `sealos.hub:5000/<项目>/<镜像>:<标签>` 即可拉取，**无需创建或挂载任何 K8s Secret**。

日常运维中可根据镜像体积与调度范围选择以下两种模式：

| 对比维度 | 模式一：推入 `sealos.hub:5000` 全集群共享（10.2 节） | 模式二：不推离线库，仅在指定节点/GPU 机本地直跑（10.3 节） |
| :--- | :--- | :--- |
| **典型适用场景** | 常规业务微服务、中间件、DaemonSet、需跨多节点自由漂移与扩缩容的负载 | 动辄 `15GB～40GB+` 的 AI/GPU 大镜像（vLLM / PyTorch / CUDA），或绑定特定硬件机器的专用负载 |
| **Master 1 磁盘与内网流量** | 占用 Master 1 `/data` 存储；各节点首次运行该镜像时通过内网拉取 | **0 占用** Master 1 磁盘、**0 内网仓库分发流量** |
| **K8s YAML 核心要求** | `image: sealos.hub:5000/<目录>/<镜像>:<标签>` + `imagePullPolicy: IfNotPresent` | **`imagePullPolicy: Never`**（强制仅用本地）+ **`nodeSelector` 锁定目标节点/GPU 池** |

---

### 10.2 场景一：上传 Docker 镜像 → 加入 `sealos.hub:5000` 离线库 → 全集群使用

#### 步骤 1：上传镜像包并在 Master 1 推入 `sealos.hub:5000`

在外部有网/构建机执行 `docker save -o myapp-v1.0.0.tar myorg/myapp:v1.0.0` 导出后，通过 `scp` 上传至 **Master 1** 的 `/data/tmp/` 目录（大文件务必放 `/data` 下，防止写满系统根分区），按镜像来源二选一入库：

```bash
# === 方式 A（推荐，Master 1 无需装 Docker）：用 skopeo 直接将 .tar 归档包推入离线库 ===
mkdir -p /data/tmp
# 若上传的是 .tar.gz / .tgz 压缩包，先解压为 .tar（gunzip myapp-v1.0.0.tar.gz）
# 通过 TMPDIR=/data/tmp 确保解包临时层落在大容量数据盘，不占根分区 /var/tmp
TMPDIR=/data/tmp skopeo copy \
  --dest-creds=admin:passw0rd \
  --dest-tls-verify=false \
  docker-archive:/data/tmp/myapp-v1.0.0.tar \
  docker://sealos.hub:5000/biz/myapp:v1.0.0

# 核验入库结果（列出离线库中该镜像的所有 Tag）并清理临时包
skopeo list-tags --creds=admin:passw0rd --tls-verify=false docker://sealos.hub:5000/biz/myapp
rm -f /data/tmp/myapp-v1.0.0.tar
```

> **多镜像合并包提示**：若单个 `.tar` 包由 `docker save -o bundle.tar imgA:v1 imgB:v2` 合并导出，可先用 `tar -xf /data/tmp/bundle.tar manifest.json -O | jq -r '.[].RepoTags[]'` 查看包内镜像名，再在源路径末尾指定具体镜像：`docker-archive:/data/tmp/bundle.tar:imgA:v1`。

```bash
# === 方式 B（若镜像已存在于 Master 1 第 9 章隔离的 host-docker 中）：免导出 .tar 直接同步入库 ===
mkdir -p /data/tmp
sudo TMPDIR=/data/tmp skopeo copy \
  --src-daemon-host=unix:///var/run/docker.sock \
  --dest-creds=admin:passw0rd \
  --dest-tls-verify=false \
  docker-daemon:myorg/myapp:v1.0.0 \
  docker://sealos.hub:5000/biz/myapp:v1.0.0

# 查看当前 sealos.hub:5000 已存储的全量镜像仓库目录
curl -fsSk -u admin:passw0rd http://sealos.hub:5000/v2/_catalog?n=1000 | jq .
```

*(注：若习惯在其他装有 Docker 的内网机器直接 `docker push`，只需在该机器 `/etc/hosts` 写入 `<Master1_IP> sealos.hub`，并在 `/etc/docker/daemon.json` 增加 `"insecure-registries": ["sealos.hub:5000"]` 重启 Docker，执行 `docker login sealos.hub:5000 -u admin -p passw0rd` 后即可常规 `docker tag` + `docker push`。)*

#### 步骤 2：全集群任意节点直接部署使用（YAML 模板）

入库完成后，全集群所有存量及未来新扩容的 Worker 节点均可直接拉取运行（**无需 `imagePullSecrets`**）：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: myapp
  namespace: default
spec:
  replicas: 2
  selector:
    matchLabels:
      app: myapp
  template:
    metadata:
      labels:
        app: myapp
    spec:
      containers:
        - name: myapp
          # 直接填写 sealos.hub:5000/<目录>/<镜像>:<版本>，全集群免密拉取
          image: sealos.hub:5000/biz/myapp:v1.0.0
          # 生产建议使用明确版本号配合 IfNotPresent；若复用同一 Tag（如 :latest/:dev）覆盖更新则改为 Always
          imagePullPolicy: IfNotPresent
          ports:
            - containerPort: 8080
```

---

### 10.3 场景二：不推送离线库，仅在指定机器（如新扩 GPU 节点）本地导入并使用

对于几十 GB 的大模型推理/训练镜像（如 `vLLM`、`SGLang`、`PyTorch`），直接拷入目标 GPU 机器本地运行可彻底省去 Master 1 仓库中转空间与双倍解压耗时。

> **本地直跑三大避坑铁律（缺一不可）**：
> 1. **必须导入 `containerd` 的 `k8s.io` 命名空间**：Kubelet 只认 `/run/containerd/containerd.sock` 下 `k8s.io` 空间内的镜像。在宿主机执行 `docker load`（进的是 `host-docker`）或不带 `-n k8s.io` 的 `ctr images import`（进的是 `default` 空间），**K8s 完全看不见**！
> 2. **打齐双兼容标签 + 防 GC 锁定**：Sealos 节点的 Kubelet 经由 `image-cri-shim` 检索镜像，导入后同时打上 `local.gpu/...` 与 `sealos.hub:5000/...` 两个引用标签（纯元数据指针、**0 额外磁盘占用**），可 100% 兼容所有版本的 Shim 地址改写规则；同时加上 `io.cri-containerd.pinned=pinned` 标签，防止节点磁盘超过 `85%` 且业务缩容为 `0` 时被 Kubelet 垃圾回收（ImageGC）自动清理。
> 3. **YAML 必须设 `imagePullPolicy: Never` 并用 `nodeSelector` 锁死节点**：既杜绝断网环境下回源拉取报错（尤其是 `:latest` 标签默认触发 `Always` 强拉的陷阱），又防止 Pod 被调度到未导入该镜像的普通 CPU 节点。

#### 步骤 1：为新扩容的 GPU 节点打上标签与专用污点（在 Master 1 执行）

按第 8 章将 GPU 服务器离线加入集群后，先为其标记硬件属性与专用污点（防止普通 CPU 业务 Pod 误调度上去争抢 GPU 机的内存与算力）：

```bash
# 在 Master 1 查看新 GPU 节点的实际主机名（NAME 列）
kubectl get nodes -o wide
export GPU_NODE="gpu-worker-01"   # <-- 替换为目标 GPU 节点实际名称

# 1. 打上 GPU 角色与型号标签（供 YAML nodeSelector 精准匹配）
kubectl label nodes "${GPU_NODE}" accelerator=nvidia-gpu gpu-model=h200 --overwrite

# 2. 可选推荐：打上专用 NoSchedule 污点，仅允许声明了对应 tolerations 的 GPU 任务上机
kubectl taint nodes "${GPU_NODE}" nvidia.com/gpu=present:NoSchedule --overwrite
```

> **GPU 容器运行时前置提示**：若需在 Pod 中通过 `nvidia.com/gpu` 申请显卡，请确保该 GPU 节点已安装宿主机 NVIDIA 驱动与离线版 `nvidia-container-toolkit`，执行过 `sudo nvidia-ctk runtime configure --runtime=containerd && sudo systemctl restart containerd`，且集群已部署 `nvidia-device-plugin` DaemonSet。

#### 步骤 2：登录目标 GPU 机器，将镜像导入 K8s `containerd` 并锁定

将大镜像 `.tar` 包上传至**目标 GPU 节点**的 `/data/tmp/`（若准备让多台 GPU 节点共享调度同一 Deployment，则在每台目标 GPU 节点上各执行一次本步骤）：

```bash
# === 1. 登录目标 GPU 节点，将镜像导入 K8s 专属的 k8s.io 命名空间 ===
# 方式 A：从 .tar 归档导入（若为 .tar.gz 压缩包，改用: gzip -dc /data/tmp/xxx.tar.gz | sudo ctr -n k8s.io images import -）
sudo ctr -n k8s.io images import /data/tmp/vllm-openai-v0.6.6.tar

# 方式 B（备选）：若该镜像刚在本机第 9 章隔离的 host-docker 中 build 出来，免中间 .tar 落盘直接管道导入：
# sudo /opt/host-docker/bin/docker save vllm/vllm-openai:v0.6.6 | sudo ctr -n k8s.io images import -

# 查看导入后的原始镜像名（Docker 导出包导入后通常会自动补全 docker.io/ 前缀）
sudo ctr -n k8s.io images ls | grep -i vllm
```

```bash
# === 2. 规范化打上本地标识标签 + Shim 兼容标签 + 防 Kubelet GC 误删锁（纯指针操作，0 额外磁盘空间）===
ORIG_IMG="docker.io/vllm/vllm-openai:v0.6.6"       # <-- 替换为上一条命令查到的实际导入名
LOCAL_IMG="local.gpu/ai/vllm-openai:v0.6.6"        # <-- YAML 中直观使用的本地镜像名
SHIM_IMG="sealos.hub:5000/ai/vllm-openai:v0.6.6"   # <-- 兼容 image-cri-shim 映射的同源指针（无需真推仓库）

sudo ctr -n k8s.io images tag "${ORIG_IMG}" "${LOCAL_IMG}" 2>/dev/null || true
sudo ctr -n k8s.io images tag "${ORIG_IMG}" "${SHIM_IMG}" 2>/dev/null || true
sudo ctr -n k8s.io images label "${LOCAL_IMG}" io.cri-containerd.pinned=pinned
sudo ctr -n k8s.io images label "${SHIM_IMG}" io.cri-containerd.pinned=pinned

# 通过 crictl（复刻 Kubelet 经过 image-cri-shim 的真实查询链路）核验，输出 sha256 ID 即 100% 就绪
sudo crictl inspecti "${LOCAL_IMG}" | jq -r '.status.id, .status.repoTags'

# 核验成功后删除临时 .tar 包释放磁盘空间
rm -f /data/tmp/vllm-openai-v0.6.6.tar
```

#### 步骤 3：编写仅在目标机器/GPU 节点运行的 K8s YAML

> **调度器避坑提示（`nodeSelector` vs `nodeName`）**：即使只锁死 **单台机器**，也强烈建议用 `nodeSelector` 匹配 `kubernetes.io/hostname: "<节点名>"`，**不要直接写 `spec.nodeName`**！因为 `nodeName` 会绕过 K8s 默认调度器，一旦 Pod 同时挂载了本手册第 4 章 `WaitForFirstConsumer` 延迟绑定模式的 `local-path` PVC，绕过调度器会导致 PVC 永远卡在 `Pending` 无法完成绑定。

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: vllm-infer
  namespace: default
spec:
  replicas: 1
  selector:
    matchLabels:
      app: vllm-infer
  template:
    metadata:
      labels:
        app: vllm-infer
    spec:
      # 1. 节点定向调度（二选一）：
      nodeSelector:
        # [写法 A - 仅在某 1 台指定机器运行]：填该机器的 hostname（仅在该台机器导入了镜像时必选此项）
        kubernetes.io/hostname: "gpu-worker-01"
        # [写法 B - 在多台 GPU 节点池中调度]：若每台 GPU 机器都导入了该镜像，可改用硬件标签池化调度：
        # accelerator: "nvidia-gpu"

      # 2. 容忍步骤 1 为 GPU 节点设置的专用防挤占污点
      tolerations:
        - key: "nvidia.com/gpu"
          operator: "Equal"
          value: "present"
          effect: "NoSchedule"

      # 3. 挂载大号内存共享卷 /dev/shm（PyTorch 多卡 NCCL 通信与 vLLM 推理必备，默认 64MB 会报错）
      volumes:
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 16Gi
        - name: model-weights
          hostPath:
            path: /data/models
            type: DirectoryOrCreate

      containers:
        - name: vllm
          # 填写步骤 2 打好的本地标识镜像名
          image: local.gpu/ai/vllm-openai:v0.6.6
          # 核心关键：设为 Never 强制只用本机已导入镜像，绝不向离线库或公网发起拉取！
          # （若误调度到未导入镜像的机器，会立即清晰报错 ErrImageNeverPull 便于秒级定位）
          imagePullPolicy: Never
          ports:
            - containerPort: 8000
          resources:
            limits:
              nvidia.com/gpu: "1"
          volumeMounts:
            - name: dshm
              mountPath: /dev/shm
            - name: model-weights
              mountPath: /models
              readOnly: true
```

#### 步骤 4：本地大镜像的后续清理与空间释放（备查）

当旧版本 GPU 本地镜像退役、且使用它的 Pod 已删除后，登录对应 GPU 节点将关联的所有 Tag 一并移除，`containerd` 即会自动回收底层磁盘空间：

```bash
sudo ctr -n k8s.io images rm \
  "local.gpu/ai/vllm-openai:v0.6.6" \
  "sealos.hub:5000/ai/vllm-openai:v0.6.6" \
  "docker.io/vllm/vllm-openai:v0.6.6"
```

---

## 附录 B：恢复 SSH 仅密钥登录限制（可选安全加固）

集群部署与近期扩容完成后，如需对称恢复第 2.1 节注释掉的 `AuthenticationMethods` 限制，在目标节点执行：

```bash
for f in /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; do
  if [ -f "$f" ]; then
    sudo sed -i 's/^#\([[:space:]]*AuthenticationMethods\b\)/\1/' "$f"
  fi
done
sudo sshd -t && (sudo systemctl restart ssh || sudo systemctl restart sshd)
sudo sshd -T | grep -Ei '^(passwordauthentication|authenticationmethods)\b'
```

---

## 参考来源

1. [Sealos Releases (v5.1.2) — GitHub](https://github.com/labring/sealos/releases)
2. [Sealos Clusterfile 自定义配置官方文档](https://sealos.run/docs/advanced/k8s/cluster-run/config-customize-app_images-config-rootfs_mage)
3. [Sealos Issue #4505：非 root 账号部署与 SSH 权限说明](https://github.com/labring/sealos/issues/4505)
4. [Sealos Issue #582：既有 Docker / containerd 冲突与 XFS ftype 说明](https://github.com/labring/sealos/issues/582)
5. [DaoCloud 公共镜像站 labring 同步记录](https://github.com/DaoCloud/public-image-mirror/issues/46171)
6. [Kubernetes Ingress NGINX 退役公告](https://kubernetes.io/blog/2025/11/11/ingress-nginx-retirement/) 与 [Releases (v1.15.1 / Chart 4.15.1)](https://github.com/kubernetes/ingress-nginx/releases)
7. [prometheus-community/helm-charts Releases (kube-prometheus-stack 93.4.1)](https://github.com/prometheus-community/helm-charts/releases)
8. [rancher/local-path-provisioner Releases](https://github.com/rancher/local-path-provisioner/releases) 与 [CVE-2025-62878 安全通告](https://orca.security/resources/blog/cve-2025-62878-rancher-local-path-provisioner/)
9. [Apache APISIX Helm Chart 官方仓库与配置文档](https://github.com/apache/apisix-helm-chart)
