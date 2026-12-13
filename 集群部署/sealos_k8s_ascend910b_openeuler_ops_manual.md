# Sealos K8s 异构纳管昇腾 910B（openEuler 24.03 / ARM64）生产部署与离线扩充手册

本手册面向已按 [sealos_k8s_ubuntu2404_ops_manual.md](file:///Users/lin/Desktop/work/work/sealos_k8s_ubuntu2404_ops_manual.md) 交付运行的 **Ubuntu 24.04（`amd64`）+ Sealos `v5.1.2` + Kubernetes `v1.31.11`** 集群，提供将 **华为 Atlas A800I A2 / 昇腾 910B（Kunpeng-920 `aarch64` / openEuler 24.03 LTS-SP1）** 服务器纳管为异构计算节点的完整生产级操作流程。

全程采用 **「反向隔离独立 `k8s-containerd.service` + `Ascend Docker Runtime v26.1.1` + `ascend-device-plugin v26.1.1`」** 方案，**对宿主机既有 Docker CE 及在跑模型容器实现 0ms 中断、零改动、零重启**，并已将全部 ARM64 二进制、多架构镜像、MindCluster `v26.1.1` 软件包与 openEuler 24.03 SP1 离线 RPM 依赖完整归档至 Master 1 的 `/data/offline-bundle/arm64/` 与内网仓库 `sealos.hub:5000`，**完全支持后续在纯断网（Air-Gap）内网环境批量纳管新 910B 服务器**。

> **纯离线（Air-Gap）新增 910B 极速交付路径（现有集群直接看这里）**：
> * **离线前提核对**：① `k8s-master-1:/data/offline-bundle/arm64/` 与 `sealos.hub:5000` 多架构镜像均已就绪；② 待加入的新 910B 服务器为 openEuler 24.03 SP1（`aarch64`），已预装宿主机昇腾驱动与固件（`npu-smi info` 正常，驱动 `26.1.x`），内网可通 Master 1 的 `22` / `5000` / `6443` / `123(UDP)` 端口；③ 无论新节点上**有没有宿主机 Docker**，均可直接套用本手册。
> * **断网实操仅需 4 步（全程零公网访问）**：跳过第 2 章与第 5.2 节（全集群已部署过一次 `ascend-device-plugin`），直接按 **第 3 章（推送离线包并初始化）→ 第 4 章（部署隔离 `k8s-containerd` + `Ascend-docker-runtime` + `kubeadm join`）→ 第 5.1 节（打标，设备插件自动拉起）→ 第 7.1 节（一键验收）** 即可上线！
> * **跨网段提示**：若未来新 910B 位于新业务网段（非 `10.157.64.0/24`），在 Master 1 将新网段追加到 Calico `installation/default` 的 `spec.calicoNetwork.nodeAddressAutodetectionV4.cidrs` 列表即可。

> **核心避坑提要（现网多机实测总结，必读）**：
> 1. **反向隔离 K8s 运行时，绝不动宿主机 Docker**：异构 `arm64` 节点不走 `sealos add`（Sealos 集群镜像为 `amd64`），而是通过 `kubeadm join` 纳管。将 K8s 专用 `containerd v1.7.28` 独立安装到 `/opt/k8s-containerd/bin`、`/run/k8s-containerd/containerd.sock`、`/data/k8s-containerd`，与宿主机 RPM 版 `docker.service` + `containerd.service (2.4.x)` 彻底物理隔离——既保证运行中模型容器 **0ms 零中断**，又防止未来 `dnf update docker-ce` 覆盖破坏 K8s 节点。
> 2. **防 `10-kubeadm.conf` 与 `/var/lib/kubelet/config.yaml` 双端点回指冲突**：`kubelet.service` 启动行中 `$KUBELET_EXTRA_ARGS` 位于 `$KUBELET_KUBEADM_ARGS` 之后，若直接沿用 Sealos 默认 `10-kubeadm.conf`，其内置的 `--container-runtime-endpoint=unix:///var/run/containerd/containerd.sock` 会覆盖 `kubeadm-flags.env` 并将 `kubelet` 导回宿主机 Docker 的无 CRI `containerd.sock`；同时 `kubeadm join` 从集群拉下的 `/var/lib/kubelet/config.yaml` 也默认写着 `/run/containerd/containerd.sock`。**本手册已将 `10-kubeadm.conf`、`/etc/crictl.yaml`、`/etc/image-cri-shim.yaml` 与 `/var/lib/kubelet/config.yaml` 四处全部锁死为 `/run/k8s-containerd/containerd.sock`**。
> 3. **Ubuntu Master → openEuler Worker 跨系统 `resolvConf` 雷区**：Ubuntu 24.04 使用 `systemd-resolved`，集群 `kubelet-config` 默认下发 `resolvConf: /run/systemd/resolve/resolv.conf`；而 openEuler 24.03 由 NetworkManager 直接管理 `/etc/resolv.conf` 并不存在该路径，不修正会导致所有 Pod 卡死在 `CreatePodSandbox`。**`kubeadm join` 后必须将 `/var/lib/kubelet/config.yaml` 中的 `resolvConf` 修正为 `/etc/resolv.conf` 并重启 `kubelet`**。
> 4. **`Ascend-docker-runtime` 安装属主校验与 EULA 应答**：华为 `ascend-docker-plugin-install-helper` 强制校验 `--config-file-path` 目标文件属主必须为 `root:root`（若解包带入非 `root` UID 如 `1001` 会报 `owner not right` 中止），且 `v26.1.1` 安装时会交互询问 EULA 协议。安装前务必 `chown -R root:root /etc/k8s-containerd && chmod 644 /etc/k8s-containerd/config.toml` 并通过 `printf 'Y\n' | ... --install-scene=containerd --config-file-path=/etc/k8s-containerd/config.toml` 静默执行。
> 5. **`/data` 分区持久化与 `/etc/hosts` 清洁校验**：部分 910B 机器的 `3.5T` XFS `/data` 数据盘已手动挂载但未写入 `/etc/fstab`（重启后将掉挂载并导致 `k8s-containerd` 数据盘丢失），本手册第 3.1 节已自动补写 UUID 挂载项并配合 `RequiresMountsFor=/data` 保护；同时自动清理 `/etc/hosts` 中可能残留的冲突网段映射。
> 6. **宿主机 Docker 与 K8s 共用物理 NPU 排他约定**：`ascend-device-plugin` 会将本机全部 8 张物理 NPU 上报给 K8s，但 K8s 无法感知宿主机独立 Docker 容器对 NPU 显存的占用。生产中如需双侧同时运行推理服务，请按卡号显式分区约定，或停止宿主机 Docker 模型后再进行 K8s 满卡调度。

---

## 0. 前置清理：半成品 / 失败 910B 节点无损清理（全新 910B 跳过，失败重跑必做）

若某台 910B 此前 `kubeadm join` 中途失败、出现 `kubelet` 无限重启（如缺少 `/var/lib/kubelet/pki/kubelet-client-current.pem` 与 `bootstrap-kubelet.conf`）或文件预检冲突，**请仅执行下方精准清理命令恢复 K8s 侧纯净状态**。

> **安全红线**：本节**严禁**执行通用的 `rm -rf /var/lib/containerd /etc/containerd` 或停止 `docker.service` / `containerd.service`！以下脚本 100% 不触碰宿主机 Docker、`/usr/bin/containerd`、`/var/lib/docker` 及运行中的模型容器。

```bash
# 在待恢复的昇腾 910B 节点（root 账号）执行
set -euo pipefail

# 0.1 留存清理前宿主机 Docker 容器时间戳（用于事后证明零中断）
docker ps --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}' 2>/dev/null || true

# 0.2 仅停止 kubelet 并对隔离的 k8s-containerd.sock 执行 kubeadm reset
systemctl stop kubelet 2>/dev/null || true
if command -v kubeadm >/dev/null 2>&1; then
  kubeadm reset -f --cri-socket unix:///run/k8s-containerd/containerd.sock 2>/dev/null || true
fi

# 0.3 仅清理 K8s 侧残留目录（绝对不动 /var/lib/docker、/var/lib/containerd、/etc/containerd、/run/containerd）
findmnt -rn -o TARGET | grep -E '^/var/lib/kubelet(/|$)|^/run/netns/cni-' | sort -r | xargs -r umount -l
rm -rf /etc/kubernetes /var/lib/kubelet /etc/cni/net.d/*

# 0.4 若曾残留半成品的 Calico 虚拟网卡，一并清理（不动 docker0）
for dev in tunl0 vxlan.calico vxlan-v6.calico wireguard.cali wg-v6.cali kube-ipvs0 cni0; do
  ip link delete "$dev" 2>/dev/null || true
done
ip -o link show | awk -F': ' '{print $2}' | cut -d'@' -f1 | grep '^cali' | xargs -r -n1 ip link delete 2>/dev/null || true
ipvsadm -C 2>/dev/null || true

echo "OK: K8s 半成品残留已精准清理，宿主机 Docker 未受任何影响"
```

---

## 1. 异构集群架构拓扑与版本矩阵

### 1.1 混合架构与双运行时隔离拓扑

```mermaid
flowchart TB
  subgraph Master["控制面与离线中心 (k8s-master-1 / Ubuntu 24.04 / amd64)"]
    API["kube-apiserver :6443\n(apiserver.cluster.local)"]
    REG["sealos.hub:5000\n(amd64+arm64 多架构镜像 + Ascend arm64 镜像)"]
    BUNDLE["/data/offline-bundle/arm64/\n(ARM64 K8s / RPMs / MindCluster v26.1.1)"]
    CHR_M["Chrony 内网主时间源"]
  end

  subgraph X86["既有 x86_64 Worker 层 (Ubuntu 24.04 / amd64)"]
    W1["k8s-worker-1 & k8s-worker-2\n(普通 CPU 业务 / 网关 / 基础设施)"]
  end

  subgraph NPU["昇腾 910B 计算层 (openEuler 24.03 SP1 / aarch64 / A800I A2)"]
    subgraph HostDocker["既有宿主机 Docker（100% 零改动 / 0ms 中断）"]
      DOCK["docker.service (27.5.1) + /usr/bin/docker"]
      CTD_SYS["containerd.service (2.4.2)\n/run/containerd/containerd.sock (disabled CRI)"]
      MODEL["既有 Docker 模型容器 (持续运行)"]
      DOCK --> CTD_SYS --> MODEL
    end

    subgraph K8sPlane["独立隔离 K8s 运行时与昇腾调度面"]
      KLT["kubelet v1.31.11 (systemd cgroup)\nresolvConf=/etc/resolv.conf"]
      SHIM["image-cri-shim\n/var/run/image-cri-shim.sock"]
      CTD_K8S["k8s-containerd.service (/opt/k8s-containerd/bin)\nroot=/data/k8s-containerd · state=/run/k8s-containerd\nsock=/run/k8s-containerd/containerd.sock"]
      ADR["Ascend Docker Runtime v26.1.1\n(default_runtime_name=ascend, SystemdCgroup=true)"]
      DP["ascend-device-plugin v26.1.1 DaemonSet\n上报 huawei.com/Ascend910: 8"]
      NET["calico-node (IPIP) + kube-proxy (IPVS) + node-exporter"]
      KLT --> SHIM --> CTD_K8S
      KLT --> CTD_K8S --> ADR
      DP -.->|注册设备插件| KLT
      DP -.->|挂载 /run/k8s-containerd| CTD_K8S
    end

    IPT["DOCKER-USER 放行 100.64.0.0/10\n(k8s-containerd ExecStartPost + docker.service.d 持久化)"]
  end

  KLT -->|HTTPS 6443| API
  SHIM -->|内网拉取 arm64 镜像| REG
  NPU -->|Chrony 对时| CHR_M
  NET <-->|Calico IPIP 跨架构容器互通| W1
```

### 1.2 实测稳定版本矩阵

| 组件 | 实测验证版本 | 架构 / 适用节点 | 来源与说明 |
| :--- | :--- | :--- | :--- |
| **控制面与 x86 节点** | Ubuntu `24.04.5 LTS` + Sealos `v5.1.2` + K8s `v1.31.11` | `amd64` | 现有集群底座 |
| **昇腾节点 OS 与内核** | openEuler `24.03 (LTS-SP1)` / Kernel `6.6.0-72.0.0.76.oe2403sp1.aarch64` | `aarch64` | 华为 A800I A2（8×Ascend 910B4 32GB HBM），`cgroup v1` |
| **昇腾宿主机驱动 / 固件** | Driver `26.1.1` / Firmware `9.0.0.9.220` | `aarch64` | 宿主机已预装，`HwHiAiUser` (UID `1000`) |
| **隔离 K8s 运行时** | `containerd v1.7.28` + `runc` + `image-cri-shim` | `aarch64` | 独立装于 `/opt/k8s-containerd/bin`，与宿主机 Docker `27.5.1` + `containerd.io 2.4.2` 零冲突 |
| **K8s 节点组件** | `kubelet` / `kubeadm` / `kubectl` `v1.31.11` + `crictl` | `aarch64` | 与控制面版本严格一致 |
| **CNI / Proxy / 监控代理** | Calico `v3.28.1` + `kube-proxy v1.31.11` + `node-exporter v1.12.1-distroless` | `amd64 + arm64` | `sealos.hub:5000` 多架构 OCI Index 统一分发 |
| **Ascend Docker Runtime** | `v26.1.1` (`Ascend-docker-runtime_26.1.1_linux-aarch64.run`) | `aarch64` | [GitCode Ascend/mind-cluster v26.1.1](https://gitcode.com/Ascend/mind-cluster/releases/tag/v26.1.1)（严格匹配驱动 `26.1.1`） |
| **Ascend Device Plugin** | `v26.1.1` (`ascend-k8sdeviceplugin:v26.1.1-openeuler24.03`) | `arm64` | 官方非 Volcano 清单适配 `sealos.hub:5000` 与 `/run/k8s-containerd` |

### 1.3 宿主机端口避让说明

以下端口由 K8s 节点组件占用，宿主机使用 `docker run --net=host` 部署大模型推理服务（如 vLLM / MindIE）时请避开这些端口：

| 端口 / 协议 | 所属组件 | 用途 |
| :--- | :--- | :--- |
| `10250/tcp`、`10248/tcp` | `kubelet` | API Server 通信与本地健康探针 |
| `10256/tcp`、`10249/tcp` | `kube-proxy` | 健康检查与指标暴露 |
| `179/tcp`、`5473/tcp`、`9099/tcp`、`IP Proto 4 (IPIP)` | `calico-node` / `calico-typha` | BGP 路由、Typha 聚合、Felix 探针与跨机隧道 |
| `9100/tcp` | `node-exporter` | Prometheus 宿主机监控指标 |
| `30000-32767/tcp` | `kube-proxy` (NodePort) | 集群 NodePort 服务端口段 |

---

## 2. 公网准备阶段：制作 ARM64 + 昇腾全套离线物料（在 Master 1 执行）

> **说明**：如果您的 `k8s-master-1:/data/offline-bundle/arm64/` 目录已按当前环境提前完成打包与校验，新增 910B 节点可直接跳至 **第 3 章** 纯离线执行。本节完整记录离线物料的从零制作方法，便于未来重建或升级版本。

### 2.1 离线物料目录结构总览

完成本章后，`k8s-master-1:/data/offline-bundle/arm64/` 应包含以下全部离线资产：

```text
/data/offline-bundle/arm64/
├── arm64-k8s-bundle.tar.gz                          # ARM64 版 containerd/runc/ctr/shim + kubelet/kubeadm/kubectl/crictl/image-cri-shim
├── ascend/
│   ├── Ascend-docker-runtime_26.1.1_linux-aarch64.run
│   ├── Ascend-docker-runtime_26.1.1_linux-aarch64.run.sha256sum
│   ├── Ascend-mindxdl-device-plugin_26.1.1_linux-aarch64.zip
│   ├── Ascend-mindxdl-device-plugin_26.1.1_linux-aarch64.zip.sha256sum
│   ├── device-plugin-v26.1.1/                       # 官方解压原件
│   ├── runtimeclass-ascend.yaml                     # RuntimeClass 清单
│   └── device-plugin-910-v26.1.1-sealos.yaml        # 适配内网仓库与 k8s-containerd 的正式清单
├── configs/                                         # 修正后的隔离 systemd 与 cri 配置模板
└── rpms/                                            # openEuler 24.03 SP1 aarch64 全量离线 RPM（26 个包 / 3.7MB，覆盖最小化系统全部依赖）
```

### 2.2 核验 / 补齐 `sealos.hub:5000` 多架构（`amd64+arm64`）与昇腾镜像

所有会在异构节点运行的系统 DaemonSet 与基础镜像，必须在 `sealos.hub:5000` 中具备 `amd64 + arm64` 多架构 OCI Index（由 `skopeo` + `regctl` 合成）；昇腾组件镜像只需包含 `arm64`。

```bash
# 在 k8s-master-1 核验 sealos.hub:5000 中所有 ARM64 所需镜像均已就绪
(
  set -euo pipefail
  echo "=== 1. 核验多架构基础/网络/监控镜像 (必须同时包含 amd64 与 arm64) ==="
  for img in \
    pause:3.10 \
    kube-proxy:v1.31.11 \
    coredns/coredns:v1.11.3 \
    calico/node:v3.28.1 \
    calico/cni:v3.28.1 \
    calico/csi:v3.28.1 \
    calico/node-driver-registrar:v3.28.1 \
    calico/pod2daemon-flexvol:v3.28.1 \
    calico/typha:v3.28.1 \
    prometheus/node-exporter:v1.12.1-distroless \
    library/busybox:1.36 \
    labring/lvscare:v5.0.1; do
    arches=$(skopeo inspect --raw --creds=admin:passw0rd --tls-verify=false "docker://sealos.hub:5000/${img}" \
      | jq -r '[.manifests[]?.platform.architecture] | unique | join(",")')
    printf "  %-46s -> [%s]\n" "$img" "$arches"
    echo "$arches" | grep -q "arm64" || { echo "[错误] ${img} 缺少 arm64 镜像！" >&2; exit 1; }
  done

  echo "=== 2. 核验昇腾 arm64 镜像 ==="
  for img in ascendhub/ascend-k8sdeviceplugin:v26.1.1-openeuler24.03; do
    arch=$(skopeo inspect --creds=admin:passw0rd --tls-verify=false "docker://sealos.hub:5000/${img}" | jq -r '.Architecture')
    printf "  %-58s -> [%s]\n" "$img" "$arch"
    [ "$arch" = "arm64" ] || { echo "[错误] ${img} 架构非 arm64！" >&2; exit 1; }
  done
  echo "OK: sealos.hub:5000 全部异构与昇腾镜像核验通过"
)
```

> **多架构镜像合成参考（如需为新镜像补齐 `arm64`）**：
> ```bash
> # 1. 使用 skopeo 将上游指定架构的镜像分别同步为 -amd64 / -arm64 子标签
> skopeo copy --override-os linux --override-arch arm64 --src-no-creds \
>   --dest-creds=admin:passw0rd --dest-tls-verify=false \
>   docker://<上游源>/<repo>:<tag> docker://sealos.hub:5000/<repo>:<tag>-arm64
> # 2. 使用 regctl 合并为多架构 OCI Index（保持原有 tag 不变，所有节点按架构自动拉取）
> regctl registry set --tls=disabled sealos.hub:5000
> regctl registry login sealos.hub:5000 -u admin -p passw0rd
> regctl index create sealos.hub:5000/<repo>:<tag> \
>   --ref sealos.hub:5000/<repo>:<tag>-amd64 \
>   --ref sealos.hub:5000/<repo>:<tag>-arm64
> ```

### 2.3 下载并校验 MindCluster `v26.1.1` 官方安装包（在 Master 1 执行）

```bash
(
  set -euo pipefail
  sudo mkdir -p /data/offline-bundle/arm64/{ascend/device-plugin-v26.1.1,rpms,configs}
  sudo chown -R "$(id -u):$(id -g)" /data/offline-bundle/arm64
  cd /data/offline-bundle/arm64/ascend

  BASE="https://gitcode.com/Ascend/mind-cluster/releases/download/v26.1.1"
  for f in \
    Ascend-docker-runtime_26.1.1_linux-aarch64.run \
    Ascend-docker-runtime_26.1.1_linux-aarch64.run.sha256sum \
    Ascend-mindxdl-device-plugin_26.1.1_linux-aarch64.zip \
    Ascend-mindxdl-device-plugin_26.1.1_linux-aarch64.zip.sha256sum; do
    [ -s "$f" ] || curl -fL --retry 3 -o "$f" "${BASE}/${f}"
  done

  # 严格校验 SHA256（防下载截断或篡改）
  sha256sum -c Ascend-docker-runtime_26.1.1_linux-aarch64.run.sha256sum
  sha256sum -c Ascend-mindxdl-device-plugin_26.1.1_linux-aarch64.zip.sha256sum
  chmod +x Ascend-docker-runtime_26.1.1_linux-aarch64.run

  # 解压官方 device-plugin 发布包（含官方参考 YAML 与 Dockerfile）
  python3 -m zipfile -e Ascend-mindxdl-device-plugin_26.1.1_linux-aarch64.zip device-plugin-v26.1.1
  ls -lh /data/offline-bundle/arm64/ascend/
)
```

### 2.4 缓存 openEuler 24.03 SP1 `aarch64` 全量离线 RPM 依赖（在任意一台有网的 openEuler 910B 执行一次）

仅需在一台有网的 openEuler 24.03 SP1 910B 机器上执行一次，将 K8s 必选包与最小化系统可能缺失的基础工具及依赖（`socat`、`conntrack-tools`、`ipvsadm`、`chrony`、`ipset`、`jq`、`ethtool`、`xfsprogs`、`iptables`、`iptables-nft` 及对应 `libnetfilter_*` / `libmnl` / `libnl3` / `oniguruma`）一次性下载并拷回 `k8s-master-1:/data/offline-bundle/arm64/rpms/` 归档，后续所有断网 910B（含最小化安装镜像）均可纯离线安装：

```bash
# 仅首次制作离线包时在一台可联网的 openEuler 24.03 SP1 910B 上执行（共生成 26 个 RPM，约 3.7MB）
mkdir -p /tmp/k8s-rpms-arm64
dnf download --resolve --arch aarch64,noarch --destdir=/tmp/k8s-rpms-arm64 \
  socat conntrack-tools ipvsadm chrony ipset ipset-libs jq ethtool xfsprogs \
  iptables iptables-nft iptables-libs iptables-help \
  libnetfilter_conntrack libnetfilter_cthelper libnetfilter_cttimeout libnetfilter_queue \
  libmnl libnfnetlink libnftnl libnl3 libpcap libedit oniguruma userspace-rcu
ls -lh /tmp/k8s-rpms-arm64
# 随后拷贝回 Master 1 归档：
# scp /tmp/k8s-rpms-arm64/*.rpm k8sadmin@<MASTER_IP>:/data/offline-bundle/arm64/rpms/
```

---

## 3. 昇腾 910B（openEuler 24.03）离线初始化——宿主机 Docker 零中断

先从 **Master 1** 将离线物料推送至待纳管 910B 服务器（支持纯内网断网环境）：

```bash
# 在 k8s-master-1 执行（将 NPU_NODE_IP 替换为目标 910B 节点实际内网 IP，如 10.157.64.20）
export NPU_NODE_IP="10.157.64.20"
ssh "root@${NPU_NODE_IP}" "mkdir -p /tmp/arm64-stage /tmp/k8s-rpms-arm64"
scp /data/offline-bundle/arm64/arm64-k8s-bundle.tar.gz \
    /data/offline-bundle/arm64/ascend/Ascend-docker-runtime_26.1.1_linux-aarch64.run \
    "root@${NPU_NODE_IP}:/tmp/arm64-stage/"
scp /data/offline-bundle/arm64/rpms/*.rpm "root@${NPU_NODE_IP}:/tmp/k8s-rpms-arm64/"
```

随后登录目标 **昇腾 910B 节点（`root`）**，按顺序执行以下 3 小段（全程**绝不重启宿主机 Docker**）：

### 3.1 操作前快照、`/data` 持久化、关闭 Swap 与 SELinux

```bash
# Step 1：按实际环境修改 MASTER_IP（自动按路由识别本机业务网卡 IP，不限 bond0 / eth0 / enp*）
export MASTER_IP="10.157.64.14"
export NODE_IP="$(ip -4 route get "${MASTER_IP}" | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')"
export NODE_HOST="$(hostnamectl --static)"
echo "MASTER_IP=${MASTER_IP}  NODE_IP=${NODE_IP}  NODE_HOST=${NODE_HOST}"
[ -n "${NODE_IP}" ] || { echo "[错误] 无法探测到通往 ${MASTER_IP} 的本机 IP，请检查路由！" >&2; exit 1; }

# 留存操作前宿主机 Docker 容器与服务时间戳（验证事后 0ms 中断；无 Docker 的纯净节点自动跳过）
if command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  docker ps --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}'
  for c in $(docker ps -q); do
    docker inspect -f 'PRE: {{.Name}} Status={{.State.Status}} StartedAt={{.State.StartedAt}} Pid={{.State.Pid}}' "$c"
  done
  systemctl show -p ActiveState -p ActiveEnterTimestamp docker containerd
fi

# 确认宿主机昇腾 NPU 驱动与设备节点就绪（离线纳管前置必检）
npu-smi info -l | head -n 10
ls -l /dev/davinci0 /dev/davinci_manager /dev/devmm_svm /dev/hisi_hdc

# 持久化 /data 挂载至 /etc/fstab（防止服务器重启后 /data 掉挂载！）并关闭 Swap
[ -f /etc/fstab.bak.k8s ] || cp -a /etc/fstab /etc/fstab.bak.k8s
DATA_DEV=$(findmnt -n -o SOURCE /data || true)
if [ -n "$DATA_DEV" ]; then
  DATA_UUID=$(blkid -s UUID -o value "$DATA_DEV")
  DATA_FSTYPE=$(blkid -s TYPE -o value "$DATA_DEV")
  [ "$DATA_FSTYPE" = "xfs" ] && xfs_info /data | grep -o 'ftype=[01]'
  grep -q "$DATA_UUID" /etc/fstab || echo "UUID=${DATA_UUID} /data ${DATA_FSTYPE} defaults,nofail 0 0" >> /etc/fstab
fi
swapoff -a
sed -i -E '/[[:space:]]swap[[:space:]]/s/^#*/#/' /etc/fstab
systemctl daemon-reload && mount -a
mkdir -p /data/k8s-containerd /data/local-path-provisioner /opt/cni/bin /etc/cni/net.d
# 确保纯离线无 DNS 环境下 /etc/resolv.conf 文件存在（防止 kubelet CreatePodSandbox 报错）
[ -f /etc/resolv.conf ] || touch /etc/resolv.conf

# 将 SELinux 设为 permissive（避免容器挂载 /dev/davinci* 与 /var/lib/kubelet 被拒）
setenforce 0 2>/dev/null || true
sed -i 's/^SELINUX=enforcing/SELINUX=permissive/' /etc/selinux/config
```

### 3.2 停用 `firewalld`、放行 `DOCKER-USER`、安装离线 RPM、内核参数与 Chrony 校时

```bash
# Step 2：停用 firewalld（仅清除 table inet firewalld，不触碰 Docker 链与在跑容器）
systemctl disable --now firewalld 2>/dev/null || true

# 若当前存在 DOCKER-USER 链，立即放行 K8s Pod 网段 100.64.0.0/10
if iptables -S DOCKER-USER >/dev/null 2>&1; then
  iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT
  iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT
fi

# 若本机装有宿主机 docker.service，写入 drop-in 保证重启机器时自动放行（仅 daemon-reload，绝不重启当前 Docker！）
if systemctl list-unit-files docker.service 2>/dev/null | grep -q '^docker\.service'; then
  mkdir -p /etc/systemd/system/docker.service.d
  cat << 'EOF' > /etc/systemd/system/docker.service.d/10-k8s-pod-cidr.conf
[Service]
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT)'
ExecStartPost=-/bin/sh -c '/sbin/iptables -S DOCKER-USER >/dev/null 2>&1 && (/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT)'
EOF
fi

# 纯离线安装 K8s 必选 RPM（--disablerepo='*' --nogpgcheck 彻底免外网、免 GPG 密钥弹窗，已装包自动跳过）
dnf localinstall -y --nogpgcheck --disablerepo='*' /tmp/k8s-rpms-arm64/*.rpm || \
  rpm -Uvh --replacepkgs --nodeps /tmp/k8s-rpms-arm64/*.rpm

# 加载并持久化内核模块（务必包含 ipip 以支持 Calico IPIP 跨架构隧道）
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

# 清理可能残留的冲突主机名映射并写入正确解析（注意需在当前终端已定义 MASTER_IP/NODE_IP/NODE_HOST）
sed -i -E "/[[:space:]]${NODE_HOST}([[:space:]]|$)/d; /\b(apiserver\.cluster\.local|sealos\.hub)\b/d" /etc/hosts
echo "${NODE_IP} ${NODE_HOST}" >> /etc/hosts
echo "${MASTER_IP} apiserver.cluster.local sealos.hub" >> /etc/hosts

# 统一指向 Master 1 Chrony 内网时间源（断网环境同样精准对时）
cat << EOF > /etc/chrony.conf
server ${MASTER_IP} iburst
driftfile /var/lib/chrony/drift
makestep 1.0 3
rtcsync
logdir /var/log/chrony
EOF
systemctl enable --now chronyd && systemctl restart chronyd
chronyc sources -v
```

---

## 4. 部署独立 `k8s-containerd` + `Ascend Docker Runtime v26.1.1` 并离线入群

### 4.1 解包隔离 `k8s-containerd` 并安装 `Ascend Docker Runtime v26.1.1`（在 910B 执行）

```bash
(
  set -euo pipefail

  # 1. 解包 ARM64 K8s 离线包（containerd 套件放入 /opt/k8s-containerd/bin，与系统 /usr/bin/containerd 完全隔离）
  rm -rf /tmp/arm64-unpack && mkdir -p /tmp/arm64-unpack /opt/k8s-containerd/bin /etc/k8s-containerd/certs.d/sealos.hub:5000
  tar -xzf /tmp/arm64-stage/arm64-k8s-bundle.tar.gz -C /tmp/arm64-unpack

  for b in containerd ctr runc containerd-shim-runc-v2; do
    install -m 755 -o root -g root "/tmp/arm64-unpack/stage-cri/${b}" "/opt/k8s-containerd/bin/${b}"
  done
  for b in crictl kubectl kubelet kubeadm image-cri-shim; do
    install -m 755 -o root -g root "/tmp/arm64-unpack/stage-bin/${b}" "/usr/bin/${b}"
  done

  # 2. 写入隔离 k8s-containerd 配置（注意 state 与 root 均独立隔离，不与 /run/containerd 冲突）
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

  # 3. 强制确保 /etc/k8s-containerd 属主为 root:root（防止 Ascend 安装器报 owner not right）
  chown -R root:root /etc/k8s-containerd
  chmod 644 /etc/k8s-containerd/config.toml

  # 4. 安装 Ascend-docker-runtime v26.1.1（--install-scene=containerd 精准只改 /etc/k8s-containerd/config.toml，零触碰宿主机 Docker）
  rm -rf /usr/local/Ascend/Ascend-Docker-Runtime /etc/ascend-docker-runtime.d
  chmod +x /tmp/arm64-stage/Ascend-docker-runtime_26.1.1_linux-aarch64.run
  printf 'Y\n' | /tmp/arm64-stage/Ascend-docker-runtime_26.1.1_linux-aarch64.run --install \
    --install-scene=containerd \
    --config-file-path=/etc/k8s-containerd/config.toml

  # 核验 default_runtime_name = "ascend" 与 SystemdCgroup = true 均已正确写入
  grep -nE 'default_runtime_name|BinaryName|SystemdCgroup' /etc/k8s-containerd/config.toml
)
```

### 4.2 注册并启动 `k8s-containerd`、`image-cri-shim`、`crictl` 与无坑版 `kubelet` 服务（在 910B 执行）

```bash
(
  set -euo pipefail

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
  # 关键避坑：--container-runtime-endpoint 必须指向隔离的 /run/k8s-containerd/containerd.sock！
  cat << 'EOF' > /etc/systemd/system/kubelet.service.d/10-kubeadm.conf
[Service]
Environment="KUBELET_KUBECONFIG_ARGS=--bootstrap-kubeconfig=/etc/kubernetes/bootstrap-kubelet.conf --kubeconfig=/etc/kubernetes/kubelet.conf"
Environment="KUBELET_CONFIG_ARGS=--config=/var/lib/kubelet/config.yaml"
EnvironmentFile=-/var/lib/kubelet/kubeadm-flags.env
Environment="KUBELET_EXTRA_ARGS=--runtime-request-timeout=15m --container-runtime-endpoint=unix:///run/k8s-containerd/containerd.sock --image-service-endpoint=unix:///var/run/image-cri-shim.sock"
ExecStart=
ExecStart=/usr/bin/kubelet $KUBELET_KUBECONFIG_ARGS $KUBELET_CONFIG_ARGS $KUBELET_KUBEADM_ARGS $KUBELET_EXTRA_ARGS
EOF

  chown root:root /etc/systemd/system/k8s-containerd.service \
    /etc/systemd/system/image-cri-shim.service \
    /etc/systemd/system/kubelet.service \
    /etc/systemd/system/kubelet.service.d/10-kubeadm.conf

  systemctl daemon-reload
  systemctl enable --now k8s-containerd.service image-cri-shim.service
  systemctl enable kubelet.service
  sleep 2

  # 核验隔离 CRI 就绪且默认运行时为 ascend
  crictl version
  crictl info | grep -E '"defaultRuntimeName"|"BinaryName"|"SystemdCgroup"'
)
```

### 4.3 在 Master 1 生成短期加入令牌并在 910B 执行 `kubeadm join`

1. **在 `k8s-master-1` 获取短期有效令牌与 CA Hash**：

```bash
# 在 k8s-master-1 执行
TOKEN=$(sudo kubeadm token create --ttl 2h)
CA_HASH=$(openssl x509 -pubkey -in /etc/kubernetes/pki/ca.crt \
  | openssl rsa -pubin -outform der 2>/dev/null \
  | openssl dgst -sha256 -hex | sed 's/^.* //')
echo "JOIN_TOKEN=${TOKEN}"
echo "JOIN_CA_HASH=sha256:${CA_HASH}"
```

2. **回到目标昇腾 910B 节点执行入群并修正 `kubelet` 本地配置（两项必做修正！）**：

```bash
# 在待纳管的 910B 节点执行（填入上方 Master 输出的 JOIN_TOKEN 与 JOIN_CA_HASH）
(
  set -euo pipefail
  export MASTER_IP="10.157.64.14"
  export JOIN_TOKEN="<替换为上方生成的TOKEN>"
  export JOIN_CA_HASH="<替换为上方生成的sha256:...>"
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
    - key: "huawei.com/Ascend910"
      value: "present"
      effect: "NoSchedule"
EOF

  # 1. 执行入群
  kubeadm join --config /etc/kubernetes/kubeadm-join.yaml

  # 2. 【核心必做双修正】防止 Ubuntu 集群下发的 kubelet-config 导致容器运行时错指及 openEuler resolv.conf 缺失
  sed -i 's|unix:///run/containerd/containerd.sock|unix:///run/k8s-containerd/containerd.sock|g' /var/lib/kubelet/config.yaml
  sed -i 's|resolvConf: /run/systemd/resolve/resolv.conf|resolvConf: /etc/resolv.conf|g' /var/lib/kubelet/config.yaml

  grep -E 'containerRuntimeEndpoint|imageServiceEndpoint|cgroupDriver|resolvConf' /var/lib/kubelet/config.yaml
  systemctl restart kubelet
  sleep 5

  # 3. 清理临时暂存包并核验全部服务（无宿主机 Docker 的纯净节点同样通过）
  rm -rf /tmp/arm64-stage /tmp/arm64-unpack /tmp/k8s-rpms-arm64
  systemctl is-active k8s-containerd image-cri-shim kubelet chronyd
  systemctl is-active docker containerd 2>/dev/null || true
  ls -la /var/lib/kubelet/pki/kubelet-client-current.pem
)
```

> **备查：未来扩展至 3-Master 高可用控制面时平滑切换 `kube-sealos-lvscare`**
> 当前单 Master 集群直接通过 `/etc/hosts` 将 `apiserver.cluster.local` 指向 `10.157.64.14`。未来恢复为 3-Master（如 `.14 / .15 / .16`）高可用控制面时，只需在每台 910B 节点执行以下 2 步即可获得与 `amd64` Worker 完全一致的本地 IPVS 高可用入口（`sealos.hub:5000/labring/lvscare:v5.0.1` 已含 `arm64` 镜像）：
> 1. 写入静态 Pod `/etc/kubernetes/manifests/kube-sealos-lvscare.yaml`（设置 `--vs 10.103.97.2:6443` 及 `--rs 10.157.64.14:6443 --rs 10.157.64.15:6443 --rs 10.157.64.16:6443`，镜像 `ghcr.io/labring/lvscare:v5.0.1`，`LVSCARE_NODE_IP` 为本机 IP）。
> 2. 确认 `ipvsadm -Ln` 出现 `10.103.97.2:6443` 规则后，将 `/etc/hosts` 中 `apiserver.cluster.local` 的 IP 改为 `10.103.97.2`（`sealos.hub` 仍保持指向 `10.157.64.14`）并重启 `kubelet`。

---

## 5. 节点打标、`RuntimeClass` 与 `ascend-device-plugin v26.1.1` 部署（在 Master 1 执行）

### 5.1 为昇腾节点打上 MindCluster 官方匹配标签

`ascend-device-plugin v26.1.1` 官方 DaemonSet 使用 **`workerselector=dls-worker-node`** 匹配计算节点；同时补打 `accelerator=huawei-Ascend910` 与型号标签方便业务 YAML 精准调度：

```bash
# 在 k8s-master-1 执行（将 NODE_NAME 替换为新加入的昇腾节点名，如 910b-2 或 910b-1）
export NODE_NAME="910b-2"
kubectl label node "${NODE_NAME}" \
  workerselector=dls-worker-node \
  accelerator=huawei-Ascend910 \
  accelerator-type=module-910b-8 \
  npu-model=910b4 \
  --overwrite
```

### 5.2 部署 `RuntimeClass: ascend` 与 `ascend-device-plugin v26.1.1`（全集群只需部署一次）

以下清单基于官方 `Ascend-mindxdl-device-plugin_26.1.1` 内的 `device-plugin-v26.1.1.yaml` 精调适配：
* 镜像锁定为内网 `sealos.hub:5000/ascendhub/ascend-k8sdeviceplugin:v26.1.1-openeuler24.03`（`imagePullPolicy: IfNotPresent`）；
* 显式挂载隔离运行时目录 `/run/k8s-containerd` → 容器内 `/run/containerd`（只读），确保设备插件仅与 K8s 运行时通信；
* 原生自带对 `huawei.com/Ascend910:NoSchedule` 污点的容忍。

```bash
# 在 k8s-master-1 执行（所有清单同步落盘到 /data/offline-bundle/arm64/ascend/）
cat << 'EOF' | tee /data/offline-bundle/arm64/ascend/runtimeclass-ascend.yaml | kubectl apply -f -
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: ascend
handler: ascend
EOF

cat << 'EOF' | tee /data/offline-bundle/arm64/ascend/device-plugin-910-v26.1.1-sealos.yaml | kubectl apply -f -
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ascend-device-plugin-sa
  namespace: kube-system
---
kind: ClusterRole
apiVersion: rbac.authorization.k8s.io/v1
metadata:
  name: pods-node-ascend-device-plugin-role
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "update", "watch", "patch"]
  - apiGroups: [""]
    resources: ["nodes"]
    verbs: ["get", "patch"]
  - apiGroups: [""]
    resources: ["nodes/proxy"]
    verbs: ["get"]
  - apiGroups: [""]
    resources: ["nodes/status"]
    verbs: ["get", "patch", "update"]
  - apiGroups: [""]
    resources: ["configmaps"]
    verbs: ["get", "create", "update", "list", "watch"]
  - apiGroups: [""]
    resources: ["events"]
    verbs: ["create"]
---
kind: ClusterRoleBinding
apiVersion: rbac.authorization.k8s.io/v1
metadata:
  name: pods-node-ascend-device-plugin-rolebinding
subjects:
  - kind: ServiceAccount
    name: ascend-device-plugin-sa
    namespace: kube-system
roleRef:
  kind: ClusterRole
  name: pods-node-ascend-device-plugin-role
  apiGroup: rbac.authorization.k8s.io
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: ascend-device-plugin-daemonset
  namespace: kube-system
spec:
  selector:
    matchLabels:
      name: ascend-device-plugin-ds
  updateStrategy:
    type: RollingUpdate
  template:
    metadata:
      labels:
        name: ascend-device-plugin-ds
    spec:
      tolerations:
        - key: CriticalAddonsOnly
          operator: Exists
        - key: huawei.com/Ascend910
          operator: Exists
          effect: NoSchedule
        - key: huawei.com/Ascend310
          operator: Exists
          effect: NoSchedule
        - key: huawei.com/Ascend310P
          operator: Exists
          effect: NoSchedule
        - key: huawei.com/npu
          operator: Exists
          effect: NoSchedule
        - key: "device-plugin"
          operator: "Equal"
          value: "v2"
          effect: NoSchedule
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: servertype
                    operator: NotIn
                    values:
                      - soc
      priorityClassName: "system-node-critical"
      nodeSelector:
        workerselector: dls-worker-node
      serviceAccountName: ascend-device-plugin-sa
      hostPID: true
      initContainers:
      - name: init-log-setup
        image: sealos.hub:5000/ascendhub/ascend-k8sdeviceplugin:v26.1.1-openeuler24.03
        imagePullPolicy: IfNotPresent
        command: ['sh', '-c', 'mkdir -p /var/log/mindx-dl && chmod 755 /var/log/mindx-dl && chown root:root /var/log/mindx-dl && mkdir -p /var/log/mindx-dl/devicePlugin && chmod 750 /var/log/mindx-dl/devicePlugin && chown root:root /var/log/mindx-dl/devicePlugin']
        securityContext:
          runAsUser: 0
          runAsNonRoot: false
        volumeMounts:
          - name: log-path
            mountPath: /var/log
      containers:
      - image: sealos.hub:5000/ascendhub/ascend-k8sdeviceplugin:v26.1.1-openeuler24.03
        imagePullPolicy: IfNotPresent
        name: device-plugin-01
        resources:
          requests:
            memory: 500Mi
            cpu: 500m
          limits:
            memory: 500Mi
            cpu: 500m
        command: ["/bin/bash", "-c", "--"]
        args: ["device-plugin -logFile=/var/log/mindx-dl/devicePlugin/devicePlugin.log -logLevel=0 --enable-healthz=true --healthz-address=11251"]
        livenessProbe:
          httpGet:
            path: /
            port: 11251
            scheme: HTTP
          initialDelaySeconds: 30
          periodSeconds: 15
          timeoutSeconds: 5
          failureThreshold: 3
        securityContext:
          privileged: true
          readOnlyRootFilesystem: true
        volumeMounts:
          - name: device-plugin
            mountPath: /var/lib/kubelet/device-plugins
          - name: pod-resource
            mountPath: /var/lib/kubelet/pod-resources
          - name: hiai-driver
            mountPath: /usr/local/Ascend/driver
            readOnly: true
          - name: log-path
            mountPath: /var/log/mindx-dl/devicePlugin
            subPath: mindx-dl/devicePlugin
          - name: tmp
            mountPath: /tmp
          - name: lingqu-log
            mountPath: /var/log/lingqu
          - name: localtime
            mountPath: /etc/localtime
            readOnly: true
          - name: data-trace-file-dir
            mountPath: /user/cluster-info/datatrace-config
          - name: k8s-containerd
            mountPath: /run/containerd
            readOnly: true
        env:
          - name: MOUNT_BY_RUNTIME_FOR_DP
            value: "true"
          - name: NODE_NAME
            valueFrom:
              fieldRef:
                fieldPath: spec.nodeName
          - name: HOST_IP
            valueFrom:
              fieldRef:
                fieldPath: status.hostIP
      volumes:
        - name: device-plugin
          hostPath:
            path: /var/lib/kubelet/device-plugins
        - name: pod-resource
          hostPath:
            path: /var/lib/kubelet/pod-resources
        - name: hiai-driver
          hostPath:
            path: /usr/local/Ascend/driver
        - name: log-path
          hostPath:
            path: /var/log
            type: Directory
        - name: data-trace-file-dir
          hostPath:
            path: /user/cluster-info/datatrace-config
            type: DirectoryOrCreate
        - name: tmp
          hostPath:
            path: /tmp
        - name: lingqu-log
          hostPath:
            path: /var/log/lingqu
            type: DirectoryOrCreate
        - name: localtime
          hostPath:
            path: /etc/localtime
        - name: k8s-containerd
          hostPath:
            path: /run/k8s-containerd
EOF

# 核验节点状态、所有 DaemonSet 与 NPU 可分配卡数（预期每台 910B 上报 8）
kubectl get nodes -o custom-columns='NAME:.metadata.name,ARCH:.status.nodeInfo.architecture,STATUS:.status.conditions[?(@.type=="Ready")].status,IP:.status.addresses[?(@.type=="InternalIP")].address,ASCEND910:.status.allocatable.huawei\.com/Ascend910,TAINTS:.spec.taints[*].key'
kubectl -n kube-system get pods -l name=ascend-device-plugin-ds -o wide
```

> **可选扩展：后续接入 `npu-exporter` 监控大盘**
> `sealos.hub:5000` 内已同步 `ascendhub/npu-exporter:v26.1.1-openeuler24.03`（`arm64`）。若未来需在现网 Grafana 查看 NPU HBM 显存、AICore 利用率、功耗与温度曲线，只需部署 `npu-exporter` DaemonSet（同样将宿主机 `/run/k8s-containerd` 挂载至容器 `/run/containerd` 并容忍 `huawei.com/Ascend910:NoSchedule`，暴露 `:8082/metrics`）并在 `monitoring` 命名空间补建一个 `ServiceMonitor` 即可自动对接现网 Prometheus。

---

## 6. 昇腾大模型镜像本地直跑与业务 YAML 生产模板

### 6.1 昇腾大镜像（15GB～40GB+）导入隔离 `k8s-containerd` 的正确姿势

在双运行时共存的 910B 节点上，**务必显式指定 `--address /run/k8s-containerd/containerd.sock` 与 `-n k8s.io`**！若直接敲 `ctr images import` 或 `docker load`，镜像会进到宿主机 Docker 的 `/run/containerd/containerd.sock`，K8s 完全看不见。

```bash
# 在目标昇腾 910B 节点执行
CTR="/opt/k8s-containerd/bin/ctr --address /run/k8s-containerd/containerd.sock -n k8s.io"

# === 方式 A：从本地 .tar 镜像包直接导入 K8s k8s.io 空间（不占 Master 1 仓库磁盘）===
${CTR} images import /data/910b/docker/vllm-ascend-v0.32.0rc1.tar

# === 方式 B（推荐）：若镜像已在宿主机 Docker 中，零落盘管道直导 K8s（不占额外临时磁盘）===
# docker save quay.io/ascend/vllm-ascend:v0.32.0rc1 | ${CTR} images import -

# 查看原始导入镜像名
${CTR} images ls | grep -i vllm

# 打上规范本地标签 + image-cri-shim 兼容指针 + 防 Kubelet ImageGC 误删锁（纯指针 0 额外空间）
ORIG_IMG="quay.io/ascend/vllm-ascend:v0.32.0rc1"
LOCAL_IMG="local.npu/ascend/vllm-ascend:v0.32.0rc1"
SHIM_IMG="sealos.hub:5000/ascend/vllm-ascend:v0.32.0rc1"

${CTR} images tag "${ORIG_IMG}" "${LOCAL_IMG}" 2>/dev/null || true
${CTR} images tag "${ORIG_IMG}" "${SHIM_IMG}" 2>/dev/null || true
${CTR} images label "${LOCAL_IMG}" io.cri-containerd.pinned=pinned
${CTR} images label "${SHIM_IMG}" io.cri-containerd.pinned=pinned

# 经由 crictl（复刻 Kubelet + image-cri-shim 真实查询链路）核验
crictl inspecti "${LOCAL_IMG}" | jq -r '.status.id, .status.repoTags'
```

### 6.2 昇腾 910B 大模型推理 Deployment 生产模板（以 vLLM-Ascend 为例）

> **免特权与自动驱动挂载说明**：因为 `k8s-containerd` 已默认启用 `Ascend Docker Runtime`，**业务 Pod 无需声明 `privileged: true`，也无需手写 `/dev/davinci*` 或 `/usr/local/Ascend/driver` 挂载**；只需在 `resources.limits` 中申请 `huawei.com/Ascend910`，运行时会自动精准注入分配到的 NPU 设备节点、驱动动态库与 `npu-smi`。

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: vllm-ascend-infer
  namespace: default
spec:
  replicas: 1
  selector:
    matchLabels:
      app: vllm-ascend-infer
  template:
    metadata:
      labels:
        app: vllm-ascend-infer
    spec:
      # 1. 定向调度到昇腾 910B 节点池（或用 kubernetes.io/hostname 锁死单机如 "910b-2"）
      nodeSelector:
        accelerator: "huawei-Ascend910"
        kubernetes.io/arch: "arm64"
        # kubernetes.io/hostname: "910b-2"   # 仅单机导入了大镜像时取消注释

      # 2. 容忍昇腾节点防挤占专用污点
      tolerations:
        - key: "huawei.com/Ascend910"
          operator: "Equal"
          value: "present"
          effect: "NoSchedule"

      # 3. 显式声明或省略均可（k8s-containerd 已将 ascend 设为默认运行时）
      runtimeClassName: ascend

      # 4. 挂载大号 /dev/shm（HCCL 多卡通信必备，默认 64MB 会导致推理/训练崩溃）与本地模型权重
      volumes:
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 32Gi
        - name: model-weights
          hostPath:
            path: /data/models
            type: Directory

      containers:
        - name: vllm-ascend
          image: local.npu/ascend/vllm-ascend:v0.32.0rc1
          imagePullPolicy: Never
          ports:
            - containerPort: 8000
          resources:
            limits:
              huawei.com/Ascend910: "4"   # 按需申请 1 / 2 / 4 / 8 张 910B4 卡
              cpu: "48"
              memory: "256Gi"
            requests:
              huawei.com/Ascend910: "4"
              cpu: "16"
              memory: "64Gi"
          volumeMounts:
            - name: dshm
              mountPath: /dev/shm
            - name: model-weights
              mountPath: /data/models
              readOnly: true
```

---

## 7. 全链路验收清单、排障速查与安全退群

### 7.1 四步一键全链路验收脚本（测完自动清理，零残留）

1. **核心服务与宿主机 Docker 零中断复核（在目标 910B 执行）**：

```bash
# 确认 K8s 侧 4 大核心服务全部 active；若存在宿主机 Docker，同步确认其容器 StartedAt / Pid 与操作前分秒一致
systemctl is-active k8s-containerd image-cri-shim kubelet chronyd
if command -v docker >/dev/null 2>&1 && systemctl is-active --quiet docker; then
  systemctl is-active docker containerd
  docker ps --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}'
  for c in $(docker ps -q); do
    docker inspect -f 'POST: {{.Name}} Status={{.State.Status}} StartedAt={{.State.StartedAt}} Pid={{.State.Pid}}' "$c"
  done
  systemctl show -p ActiveState -p ActiveEnterTimestamp docker containerd
fi
```

2. **非特权单卡隔离 + 跨架构（`arm64 ↔ amd64`）网络一键验收（在 Master 1 执行）**：

```bash
# 将 TARGET_NPU_NODE 替换为待验收的 910B 节点名（如 910b-2 或 910b-1）
(
  set -euo pipefail
  TARGET_NPU_NODE="910b-2"
  NS="ascend-verify-tmp"
  trap 'kubectl delete ns "$NS" --ignore-not-found --wait=true >/dev/null 2>&1 || true' EXIT

  kubectl delete ns "$NS" --ignore-not-found --wait=true >/dev/null 2>&1 || true
  kubectl create ns "$NS"

  cat << EOF | kubectl -n "$NS" apply -f -
apiVersion: v1
kind: Pod
metadata:
  name: echo-amd64
  labels: { app: echo-amd64 }
spec:
  nodeSelector: { kubernetes.io/hostname: k8s-worker-1 }
  containers:
  - name: server
    image: sealos.hub:5000/library/busybox:1.36
    imagePullPolicy: IfNotPresent
    command: ["sh", "-c", "mkdir -p /www && echo 'CROSS_ARCH_OK' > /www/index.html && httpd -f -p 8080 -h /www"]
---
apiVersion: v1
kind: Service
metadata: { name: echo-svc }
spec:
  selector: { app: echo-amd64 }
  ports: [{ port: 8080, targetPort: 8080 }]
---
apiVersion: v1
kind: Pod
metadata:
  name: npu-verify
spec:
  restartPolicy: Never
  nodeSelector: { kubernetes.io/hostname: "${TARGET_NPU_NODE}" }
  tolerations:
  - key: "huawei.com/Ascend910"
    operator: "Equal"
    value: "present"
    effect: "NoSchedule"
  containers:
  - name: tester
    image: sealos.hub:5000/ascendhub/ascend-k8sdeviceplugin:v26.1.1-openeuler24.03
    imagePullPolicy: IfNotPresent
    command: ["/bin/bash", "-c", "sleep 300"]
    resources:
      limits:
        huawei.com/Ascend910: "1"
EOF

  kubectl -n "$NS" wait --for=condition=Ready pod/echo-amd64 pod/npu-verify --timeout=90s
  # 断言 1：仅注入 1 张 NPU 且非特权容器内 npu-smi info 正常输出该单卡
  kubectl -n "$NS" exec npu-verify -- bash -c '
    ls -la /dev/davinci* /dev/devmm_svm /dev/hisi_hdc
    CNT=$(ls -1 /dev/davinci[0-9]* | wc -l)
    echo "DAVINCI_CARD_COUNT=${CNT}"
    [ "$CNT" -eq 1 ]
    npu-smi info
  '
  # 断言 2：CoreDNS + IPVS ClusterIP + Calico IPIP 跨架构互通
  RESP=$(kubectl -n "$NS" exec npu-verify -- curl -fsS --max-time 8 "http://echo-svc.${NS}.svc.cluster.local:8080/index.html")
  echo "CROSS_ARCH_HTTP_RESPONSE=${RESP}"
  [ "$RESP" = "CROSS_ARCH_OK" ]

  kubectl delete ns "$NS" --wait=true
  trap - EXIT
  echo "PASS: ${TARGET_NPU_NODE} 端到端全链路验收通过！"
)
```

### 7.2 高频故障根因速查表

| 故障现象 | 确切根因 | 标准处置方法 |
| :--- | :--- | :--- |
| `crictl` 或 `kubelet` 报 `unknown service runtime.v1.RuntimeService` | 误连了宿主机 Docker 的 `/run/containerd/containerd.sock`（`disabled_plugins=["cri"]`），常见于未修改 `10-kubeadm.conf` 末尾 `$KUBELET_EXTRA_ARGS` 或 `/var/lib/kubelet/config.yaml` | 检查并修正 `10-kubeadm.conf`、`/etc/crictl.yaml`、`/etc/image-cri-shim.yaml`、`/var/lib/kubelet/config.yaml` 全部指向 `unix:///run/k8s-containerd/containerd.sock`，重启 `kubelet` |
| 节点 `NotReady`，所有 Pod 卡在 `CreatePodSandbox`，报错 `open /run/systemd/resolve/resolv.conf: no such file or directory` | Ubuntu Master 下发的 `kubelet-config` 含 `systemd-resolved` 路径，openEuler 24.03 无此文件 | 执行 `sed -i 's\|/run/systemd/resolve/resolv.conf\|/etc/resolv.conf\|g' /var/lib/kubelet/config.yaml && systemctl restart kubelet` |
| 安装 `Ascend-docker-runtime` 报 `error in installation, err is owner not right /etc/k8s-containerd/config.toml 1001` | 解包遗留配置文件属主为非 `root` UID，被华为安全校验拦截 | 执行 `chown -R root:root /etc/k8s-containerd && chmod 644 /etc/k8s-containerd/config.toml` 后重新安装 |
| `kubelet` 无限重启报 `kubelet-client-current.pem: no such file or directory` 且 `bootstrap-kubelet.conf` 缺失 | 前次 `kubeadm join` 中断导致 TLS 引导死锁 | 按 **第 0 章** 无损清理 K8s 残留后，用新 Token 重新执行第 4.3 节 `kubeadm join` |
| `ascend-device-plugin` 未调度到 910B 节点 | 缺少 `v26.1.1` 必需标签 `workerselector=dls-worker-node` | 执行第 5.1 节 `kubectl label node <节点名> workerselector=dls-worker-node` |
| 910B 节点 Pod 与 `amd64` 节点 Pod 跨机通信超时 | 未加载 `ipip` 内核模块、未关闭 `firewalld` 或 `DOCKER-USER` 未放行 `100.64.0.0/10` | 检查 `lsmod \| grep ipip`、`systemctl is-active firewalld`、`iptables -S DOCKER-USER` |

### 7.3 910B 节点安全下线退群（零影响宿主机 Docker）

```bash
# 1. 在 Master 1 驱逐业务 Pod 并移除节点对象
kubectl drain <节点名> --ignore-daemonsets --delete-emptydir-data
kubectl delete node <节点名>

# 2. 登录该 910B 节点执行第 0 章无损清理（如需彻底卸载 K8s 侧组件，可再停用 k8s-containerd 与 image-cri-shim）
systemctl disable --now kubelet image-cri-shim k8s-containerd
# 宿主机 docker.service、containerd.service 及原有模型容器全程不受任何影响
```
