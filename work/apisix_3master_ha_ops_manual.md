# Ubuntu 24.04 + Sealos K8s：Apache APISIX 三主节点（3-Master HA）最佳部署与运维指导手册

本手册基于《Ubuntu 24.04 + Sealos 生产级 K8s 集群部署与离线扩充操作手册》构建的 **5 节点 Kubernetes `v1.31.11` 集群**（3 台 `control-plane` + 2 台 `worker`），提供在 **3 台 Master 节点上对称部署高可用 Apache APISIX API 网关及其独立 3 副本 `etcd` 配置中心**的生产级标准操作流程。全程在 `k8s-master-1 (10.157.64.14)` 以普通运维账号 **`k8sadmin`** 执行，所有脚本均采用子 Shell `( set -euo pipefail ... )` 封装并支持幂等重跑。

> **核心架构与避坑提要**：
> 1. **数据面零损耗直通（`DaemonSet` + `hostNetwork`）**：APISIX 通过 `nodeSelector` 与控制面污点容忍精准锁定 3 台 Master（`.14 / .15 / .16`），以 `hostNetwork: true` 直接监听宿主机 **`80 / 443`** 端口，绕开 `kube-proxy` NAT 转发损耗并天然保留真实客户端源 IP；配合 `dnsPolicy: ClusterFirstWithHostNet` 无缝解析集群内 `*.svc.cluster.local` 服务。
> 2. **非特权容器安全绑定低端口**：官方 `apache/apisix` 默认以非特权用户 `apisix (UID 636)` 运行。在 `hostNetwork: true` 下 Kubelet 禁止设置 Pod 级网络 `sysctls`，且 `containerd` 下单纯添加 `NET_BIND_SERVICE` 不会自动赋予非 root 进程 `Effective` 能力。本手册通过在 3 台 Master 统一配置 `net.ipv4.ip_unprivileged_port_start = 80`（仍保护 `22/53` 等系统端口），让原生非 root 容器安全直通绑定 `80/443`。
> 3. **配置中心真高可用与 `hostNetwork` 网络策略放行**：APISIX 专属 `etcd` 与 K8s 控制面宿主机 `etcd` 完全物理隔离（走 Calico CNI 容器网络，与宿主机 `:2379/:2380` 零冲突），通过 `podAntiAffinityPreset: hard` 强制反亲和与 `local-path-retain` 防误删存储，严格将 3 个副本一对一落盘在 3 台 Master 的 `/data/local-path-provisioner` 目录；同时针对新版 Chart 的 `validate.yaml` 拦截，显式开启 `etcd.networkPolicy.allowExternal: true`（解决 `hostNetwork: true` 下 APISIX 源 IP 为宿主机/Calico `tunl0` 隧道 IP、无法匹配 Pod 标签选择器而被 `etcd` NetworkPolicy 丢包的问题）。
> 4. **防 `:latest` 离线拉取故障**：显式将 `apisix`、`initContainer` 与 `bitnamilegacy/etcd` 的 `pullPolicy` 全部锁定为 `IfNotPresent`，即便承载 `sealos.hub:5000` 的 `k8s-master-1` 临时停机维护，`k8s-master-2 / 3` 上的网关与存储 Pod 重启也不会触发 `ErrImagePull`。
> 5. **滚动升级防端口抢占**：`hostNetwork` 模式下同节点新旧 Pod 无法同时监听 `80/443`，配置 `rollingUpdate.maxUnavailable: 1` 确保升级时逐台先停旧 Pod 释放端口再启新 Pod，其余 2 台 Master 全程无感承接流量。

---

## 1. 集群拓扑分工与端口矩阵核对

### 1.1 5 节点职责映射表

| 节点名称 | 内网 IP | K8s 角色 | APISIX 组件分布 | 持久化落盘路径 |
| :--- | :--- | :--- | :--- | :--- |
| **`k8s-master-1`** | `10.157.64.14` | `control-plane`（含 `sealos.hub:5000`） | `apisix`（DaemonSet）+ `apisix-etcd` 副本 A | `/data/local-path-provisioner`（`10Gi`，`Retain`） |
| **`k8s-master-2`** | `10.157.64.15` | `control-plane` | `apisix`（DaemonSet）+ `apisix-etcd` 副本 B | `/data/local-path-provisioner`（`10Gi`，`Retain`） |
| **`k8s-master-3`** | `10.157.64.16` | `control-plane` | `apisix`（DaemonSet）+ `apisix-etcd` 副本 C | `/data/local-path-provisioner`（`10Gi`，`Retain`） |
| **`k8s-worker-1`** | `10.157.64.17` | `<none>`（工作节点） | 不调度网关组件，专职运行业务服务 / 宿主机容器 | 按业务需求分配 |
| **`k8s-worker-2`** | `10.157.64.18` | `<none>`（工作节点） | 不调度网关组件，专职运行业务服务 / 宿主机容器 | 按业务需求分配 |

### 1.2 Master 节点宿主机端口占用核对（零冲突确认）

启用 `hostNetwork: true` 后，APISIX 进程直接在 3 台 Master 宿主机网络命名空间监听以下端口，与 Sealos K8s 控制面既有端口完全错开：

| 端口 | 所属进程 | 监听范围 | 用途与安全策略 |
| :--- | :--- | :--- | :--- |
| **`80` / `443`** | `apisix`（OpenResty） | `0.0.0.0`（3 台 Master） | 南北向 HTTP / HTTPS 业务流量直通入口 |
| **`9180`** | `apisix`（Admin API & UI） | `0.0.0.0`（受白名单保护） | 内置可视化控制台 `/ui/` 与管理 API（仅放行本机、Pod 网段与服务器网段 `10.157.64.0/24` + 密钥认证） |
| **`9091`** | `apisix`（Prometheus Exporter） | `0.0.0.0` / 集群内采集 | 暴露 `/apisix/prometheus/metrics`（与 `node-exporter` 的 `:9100` 互不冲突） |
| **`9092`** | `apisix`（Control API） | `127.0.0.1` | 仅限节点本机回环访问的内部控制接口 |
| `6443 / 2379-2381 / 5000 / 10250 / 10257 / 10259` | Sealos K8s 控制面 & Registry | Master 宿主机 | K8s 原有组件端口（`apisix-etcd` 运行在 CNI 容器网内，不占宿主机 `2379`） |

---

## 2. 前置环境检查与 3 台 Master 内核参数准备

以下操作登录 **`k8s-master-1`（`10.157.64.14`，账号 `k8sadmin`）** 执行。

### 2.1 核验节点标签与 `local-path-retain` 防误删存储就绪

```bash
(
  set -euo pipefail
  echo "=== 1. 核验 3 台控制面节点状态与标签 ==="
  kubectl get nodes -l node-role.kubernetes.io/control-plane -o wide

  echo "=== 2. 核验 local-path-retain StorageClass 与存储制备器状态 ==="
  kubectl get sc local-path-retain
  kubectl -n local-path-storage get pods -o wide
)
```

> **提示**：若上方提示 `storageclasses.storage.k8s.io "local-path-retain" not found`，请先返回《Sealos K8s 部署手册》执行 **第 4 章（4.1 & 4.2）** 完成 `local-path-provisioner`（含控制面污点容忍 `helperPod`）与 `local-path-retain` 的创建，再继续下方步骤。

### 2.2 预检 3 台 Master 端口空闲并开启 `80` 低端口非特权绑定

下方脚本在 `k8s-master-1` 本机直接执行，并通过 `ssh -t` 依次连接 `k8s-master-2 (10.157.64.15)` 与 `k8s-master-3 (10.157.64.16)`（按提示输入一次 `k8sadmin` 的 SSH 密码即可；也可将该段内核配置分别粘贴到 3 台 Master 终端直接执行）：

```bash
(
  set -euo pipefail
  REMOTE_SCRIPT='
    set -euo pipefail
    echo "--- Checking $(hostnamectl --static) ($(hostname -I | cut -d" " -f1)) ---"
    CONFLICT=0
    LISTEN_LINES=$(sudo ss -tulpnH | grep -E ":(80|443|9180|9091|9092)[[:space:]]" || true)
    if [ -n "$LISTEN_LINES" ]; then
      while IFS= read -r line; do
        [ -z "$line" ] && continue
        pid=$(echo "$line" | sed -nE "s/.*pid=([0-9]+).*/\1/p" | head -n1)
        exe=$(sudo readlink -f "/proc/${pid:-0}/exe" 2>/dev/null || true)
        if [[ "$exe" != *"/openresty/"* ]]; then
          echo "[冲突] $line (exe=${exe:-unknown})" >&2
          CONFLICT=1
        fi
      done <<< "$LISTEN_LINES"
    fi
    if [ "$CONFLICT" -eq 1 ]; then
      echo "[错误] 发现上述目标端口已被非 APISIX 进程占用，请先释放后再继续！" >&2
      exit 1
    fi
    sudo mkdir -p /data/local-path-provisioner
    if grep -qE "^[[:space:]]*net\.ipv4\.ip_unprivileged_port_start" /etc/sysctl.d/99-k8s.conf 2>/dev/null; then
      sudo sed -i -E "s|^[[:space:]]*net\.ipv4\.ip_unprivileged_port_start.*|net.ipv4.ip_unprivileged_port_start = 80|" /etc/sysctl.d/99-k8s.conf
    else
      echo "net.ipv4.ip_unprivileged_port_start = 80" | sudo tee -a /etc/sysctl.d/99-k8s.conf >/dev/null
    fi
    sudo sysctl -p /etc/sysctl.d/99-k8s.conf | grep ip_unprivileged_port_start
  '

  # 1. 本机 k8s-master-1 直接执行
  bash -c "${REMOTE_SCRIPT}"

  # 2. 远端 k8s-master-2 与 k8s-master-3 依次执行（按提示输入 k8sadmin 密码）
  for ip in 10.157.64.15 10.157.64.16; do
    ssh -t -o StrictHostKeyChecking=accept-new "k8sadmin@${ip}" "bash -c '${REMOTE_SCRIPT}'"
  done
  echo "OK: 3 台 Master 端口空闲且低端口绑定参数全部就绪！"
)
```

---

## 3. 拉取 Chart、生成高可用配置并同步镜像至 `sealos.hub:5000`

### 3.1 拉取官方 `apisix` Helm Chart 并归档至 `/data/offline-bundle/charts`

```bash
(
  set -euo pipefail
  sudo mkdir -p /data/offline-bundle/charts
  sudo chown -R k8sadmin:k8sadmin /data/offline-bundle

  helm repo add apisix https://apache.github.io/apisix-helm-chart --force-update
  helm repo update apisix
  rm -f /data/offline-bundle/charts/apisix-[0-9]*.tgz
  helm pull apisix/apisix -d /data/offline-bundle/charts/
  ls -lh /data/offline-bundle/charts/apisix-[0-9]*.tgz
)
```

### 3.2 生成三主节点高可用配置文件 `apisix-values.yaml`

```bash
(
  set -euo pipefail
  [ -f /etc/profile.d/k8s-cluster-vars.sh ] && source /etc/profile.d/k8s-cluster-vars.sh
  CLUSTER_CIDR="${CLUSTER_CIDR:-10.157.64.0/24}"

  cat << EOF > /data/offline-bundle/charts/apisix-values.yaml
global:
  imageRegistry: sealos.hub:5000
  security:
    allowInsecureImages: true

# 数据面采用 DaemonSet + hostNetwork 直通 3 台 Master 的 80/443 端口
useDaemonSet: true
hostNetwork: true
dnsPolicy: ClusterFirstWithHostNet

# 逐台滚动更新（先释放旧 Pod 宿主机端口再拉起新 Pod，其余 2 台 Master 无损承接流量）
updateStrategy:
  type: RollingUpdate
  rollingUpdate:
    maxUnavailable: 1

image:
  repository: sealos.hub:5000/apache/apisix
  pullPolicy: IfNotPresent

initContainer:
  image: sealos.hub:5000/library/busybox
  tag: "1.36"

# 严格锁定调度至 3 台控制面节点并容忍控制面 NoSchedule 污点
nodeSelector: &cp_sel
  node-role.kubernetes.io/control-plane: ""

tolerations: &cp_tol
  - key: node-role.kubernetes.io/control-plane
    operator: Exists
    effect: NoSchedule

apisix:
  ssl:
    enabled: true
    containerPort: 443
  admin:
    enabled: true
    enable_admin_ui: true
    ip: "0.0.0.0"
    port: 9180
    credentials:
      secretName: "apisix-admin-credentials"
    allow:
      ipList:
        - 127.0.0.1/24
        - 100.64.0.0/10
        - "${CLUSTER_CIDR}"
  pluginAttrs:
    prometheus:
      enable_export_server: true
      export_addr:
        ip: "0.0.0.0"
        port: 9091

# 集群内保留 ClusterIP Service 供内部服务按域名调用，外部直接访问 3 台 Master 的 80/443
service:
  type: ClusterIP
  http:
    enabled: true
    servicePort: 80
    containerPort: 80
  tls:
    enabled: true
    servicePort: 443
    containerPort: 443

# 独立 3 副本高可用 etcd 集群（强制反亲和一机一盘落盘 3 台 Master，与 K8s etcd 物理隔离）
etcd:
  enabled: true
  replicaCount: 3
  image:
    registry: sealos.hub:5000
    repository: bitnamilegacy/etcd
    pullPolicy: IfNotPresent
  nodeSelector: *cp_sel
  tolerations: *cp_tol
  podAntiAffinityPreset: hard
  # hostNetwork 模式下 APISIX 经宿主机/Calico tunl0 访问 etcd 无法按 Pod 标签匹配，须放行外部源校验（etcd 仍为集群内 ClusterIP）
  networkPolicy:
    allowExternal: true
  auth:
    rbac:
      create: false
  autoCompactionMode: "periodic"
  autoCompactionRetention: "1h"
  persistence:
    enabled: true
    storageClass: local-path-retain
    size: 10Gi
EOF
  echo "OK: 已生成 /data/offline-bundle/charts/apisix-values.yaml（允许管理网段: ${CLUSTER_CIDR}）"
)
```

### 3.3 渲染提取全量镜像并高速同步至内置私有仓库 `sealos.hub:5000`

优先通过华为云国内对象存储源（SWR）与国内镜像加速源拉取并推入 `sealos.hub:5000`，确保 3 台 Master 均通过内网千兆/万兆高速拉取且后续可随时断网离线运行：

```bash
(
  set -euo pipefail
  [ -d /run/containers ] && sudo chmod 755 /run/containers && sudo chown -R "$(id -u):$(id -g)" "/run/containers/$(id -u)" 2>/dev/null || true
  APISIX_TGZ=$(ls -t /data/offline-bundle/charts/apisix-[0-9]*.tgz | head -n1)

  helm template apisix "${APISIX_TGZ}" -f /data/offline-bundle/charts/apisix-values.yaml \
    | grep -E '^\s*image:' \
    | sed -E 's/.*image:\s*//; s/["'\'']//g; s/\s+$//' \
    | sort -u | tee /data/offline-bundle/charts/apisix-images.txt

  regs=(swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io docker.1ms.run docker.xuanyuan.me m.daocloud.io/docker.io docker.io)
  while IFS= read -r img <&3; do
    [ -z "$img" ] && continue
    dest_path="${img%%@*}"; dest_path="${dest_path#sealos.hub:5000/}"
    if [[ "${dest_path%%/*}" == *.* || "${dest_path%%/*}" == *:* ]]; then dest_path="${dest_path#*/}"; fi
    src_path="$dest_path"
    [[ "$src_path" != */* ]] && src_path="library/${src_path}"

    if skopeo inspect --creds=admin:passw0rd --tls-verify=false "docker://sealos.hub:5000/${dest_path}" >/dev/null 2>&1; then
      echo "Already synced: sealos.hub:5000/${dest_path}"; continue
    fi
    ok=0
    for reg in "${regs[@]}"; do
      rc=0; echo "Syncing ${reg}/${src_path} -> sealos.hub:5000/${dest_path}"
      skopeo --command-timeout 180s copy --src-no-creds --dest-creds=admin:passw0rd --dest-tls-verify=false \
        "docker://${reg}/${src_path}" "docker://sealos.hub:5000/${dest_path}" < /dev/null || rc=$?
      if [ "$rc" -eq 0 ]; then ok=1; break; fi
      if [ "$rc" -eq 130 ] || [ "$rc" -eq 143 ]; then exit "$rc"; fi
    done
    [ "$ok" -eq 1 ] || { echo "ERROR: 镜像同步失败 ${dest_path}" >&2; exit 1; }
  done 3< /data/offline-bundle/charts/apisix-images.txt
)
```

---

## 4. 部署 APISIX 三节点高可用集群与健康验收

### 4.1 生成持久化管理密钥并执行 Helm 安装

预先在 `apisix` 命名空间生成随机高强度 `apisix-admin-credentials` Secret（已存在则自动复用，避免后续 `helm upgrade` 重置管理密钥，同时彻底规避官方公开默认弱密钥风险）：

```bash
(
  set -euo pipefail
  kubectl create namespace apisix --dry-run=client -o yaml | kubectl apply -f -
  if ! kubectl -n apisix get secret apisix-admin-credentials >/dev/null 2>&1; then
    kubectl -n apisix create secret generic apisix-admin-credentials \
      --from-literal=admin="$(openssl rand -hex 16)" \
      --from-literal=viewer="$(openssl rand -hex 16)"
  fi

  APISIX_TGZ=$(ls -t /data/offline-bundle/charts/apisix-[0-9]*.tgz | head -n1)
  helm upgrade --install apisix "${APISIX_TGZ}" \
    -n apisix \
    -f /data/offline-bundle/charts/apisix-values.yaml
)
```

### 4.2 核验 Pod 分布、3 节点 `etcd` 法定人数与三入口直通状态

确认 3 个 `apisix-etcd` Pod 与 3 个 `apisix` DaemonSet Pod **全部精准落在 `k8s-master-1 / 2 / 3` 上（一机一网关、一机一存储，Worker 节点零占用）**，且 3 台 Master 的 `80` 端口全部正常响应：

```bash
(
  set -euo pipefail
  echo "=== 1. 等待 3 副本 apisix-etcd 与 3 节点 apisix DaemonSet 全部就绪 ==="
  kubectl -n apisix rollout status statefulset/apisix-etcd --timeout=180s
  kubectl -n apisix rollout status daemonset/apisix --timeout=180s

  echo "=== 2. 检查 Pod 节点分布与 PVC 绑定情况（预期 6 个 Pod 均匀分布在 3 台 Master）==="
  kubectl -n apisix get pods -o wide
  kubectl -n apisix get pvc,svc -o wide

  echo "=== 3. 检查 APISIX 专属 3 节点 etcd Raft 集群健康状态（预期 1 Leader + 2 Followers）==="
  kubectl -n apisix exec apisix-etcd-0 -- etcdctl \
    --endpoints=http://apisix-etcd-0.apisix-etcd-headless.apisix.svc.cluster.local:2379,http://apisix-etcd-1.apisix-etcd-headless.apisix.svc.cluster.local:2379,http://apisix-etcd-2.apisix-etcd-headless.apisix.svc.cluster.local:2379 \
    endpoint status -w table

  echo "=== 4. 逐台测试 3 台 Master 的 80 端口直通响应（未配路由时返回 404 Route Not Found 即正常）==="
  for ip in 10.157.64.14 10.157.64.15 10.157.64.16; do
    echo "--- Testing http://${ip} ---"
    curl -sS -D - "http://${ip}" -o /dev/null | head -n 5
  done
)
```

### 4.3 获取 Admin Key 并访问内置可视化控制台（Admin UI）

```bash
# 读取 Chart 自动生成并持久化在 Secret 中的 Admin API 密钥
echo "APISIX Admin Key: $(kubectl -n apisix get secret apisix-admin-credentials -o jsonpath='{.data.admin}' | base64 -d)"
```

> **打开内置 Web 控制台（`/ui/`）的两种安全方式（任选其一）**：
> * **方式 A（办公机与服务器 `10.157.64.0/24` 网络路由可达且在 `ipList` 白名单内）**：
>   浏览器直接打开任一 Master 地址：`http://10.157.64.14:9180/ui/`（或 `.15:9180/ui/`、`.16:9180/ui/`），粘贴上方 `APISIX Admin Key` 登录（3 台共享同一套 `apisix-etcd`，在任一台修改路由，3 台毫秒级同步生效）。
> * **方式 B（推荐：跨网段办公电脑免改白名单，通过本地 SSH 隧道安全访问）**：
>   在您**自己的办公电脑（Mac / Windows 终端）**执行一行本地端口转发：
>   `ssh -N -L 9180:127.0.0.1:9180 k8sadmin@10.157.64.14`
>   保持终端不关，在办公电脑浏览器打开 **`http://127.0.0.1:9180/ui/`** 输入 `APISIX Admin Key` 即可安全管理！
> * **避坑提醒**：由于启用了 `hostNetwork: true`，3 台 Master 宿主机的 `:9180` 已被 APISIX 直接监听，**请勿在 Master 节点上执行 `kubectl port-forward ... 9180:9180`**（否则会报 `address already in use`）。若办公网段固定（如 `10.10.0.0/16`）且希望直连，只需将该网段追加到 `apisix-values.yaml` 的 `apisix.admin.allow.ipList` 后重跑 `4.1` 即可。

---

## 5. 全链路闭环验收测试（3 台 Master 入口 -> 2 台 Worker 负载）

本章完全基于已缓存的 `sealos.hub:5000/library/busybox:1.36` 镜像（零外网依赖），在 **`k8s-worker-1 (10.157.64.17)` 与 `k8s-worker-2 (10.157.64.18)`** 上各拉起 1 个测试后端 Pod，验证「3 台 Master 任一 `80` 入口 -> `ClusterFirstWithHostNet` CoreDNS 解析 -> 跨节点负载均衡至 2 台 Worker」全链路闭环。

### 5.1 在 2 台 Worker 上部署双副本测试后端并下发测试路由

```bash
(
  set -euo pipefail
  cat << 'EOF' | kubectl apply -f -
apiVersion: v1
kind: Namespace
metadata:
  name: apisix-smoke
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: echo-backend
  namespace: apisix-smoke
spec:
  replicas: 2
  selector:
    matchLabels:
      app: echo-backend
  template:
    metadata:
      labels:
        app: echo-backend
    spec:
      affinity:
        podAntiAffinity:
          preferredDuringSchedulingIgnoredDuringExecution:
            - weight: 100
              podAffinityTerm:
                labelSelector:
                  matchLabels:
                    app: echo-backend
                topologyKey: kubernetes.io/hostname
      containers:
        - name: web
          image: sealos.hub:5000/library/busybox:1.36
          imagePullPolicy: IfNotPresent
          env:
            - name: NODE_NAME
              valueFrom:
                fieldRef:
                  fieldPath: spec.nodeName
          command: ["/bin/sh", "-c"]
          args:
            - |
              mkdir -p /www
              echo "APISIX 3-Master HA OK | BackendNode=${NODE_NAME} | BackendPod=${HOSTNAME}" > /www/index.html
              exec httpd -f -p 8080 -h /www
          ports:
            - containerPort: 8080
---
apiVersion: v1
kind: Service
metadata:
  name: echo-backend
  namespace: apisix-smoke
spec:
  selector:
    app: echo-backend
  ports:
    - port: 80
      targetPort: 8080
EOF

  kubectl -n apisix-smoke rollout status deploy/echo-backend --timeout=90s
  kubectl -n apisix-smoke get pods -o wide

  # 通过本机 Admin API (127.0.0.1:9180) 注册测试路由 /ha-smoke
  ADMIN_KEY=$(kubectl -n apisix get secret apisix-admin-credentials -o jsonpath='{.data.admin}' | base64 -d)
  curl -fsS -X PUT http://127.0.0.1:9180/apisix/admin/routes/ha-smoke \
    -H "X-API-KEY: ${ADMIN_KEY}" -H "Content-Type: application/json" \
    -d '{
      "uri": "/ha-smoke",
      "plugins": {
        "proxy-rewrite": { "uri": "/index.html" }
      },
      "upstream": {
        "type": "roundrobin",
        "nodes": {
          "echo-backend.apisix-smoke.svc.cluster.local:80": 1
        }
      }
    }' >/dev/null
  sleep 1

  echo "=== 依次请求 3 台 Master 的 80 端口，验证配置实时同步与双 Worker 负载均衡 ==="
  for ip in 10.157.64.14 10.157.64.15 10.157.64.16; do
    echo ">>> Requesting Master ${ip}:80/ha-smoke"
    curl -fsS "http://${ip}/ha-smoke"
    curl -fsS "http://${ip}/ha-smoke"
  done
)
```

确认 3 台 Master（`.14 / .15 / .16`）全部返回 `APISIX 3-Master HA OK` 且 `BackendNode` 在 `k8s-worker-1` 与 `k8s-worker-2` 之间轮询切换，即证明三主高可用网关数据面、配置同步与跨节点网络 100% 正常！

### 5.2 验收完毕一键无痕清理测试资源

```bash
(
  set -euo pipefail
  ADMIN_KEY=$(kubectl -n apisix get secret apisix-admin-credentials -o jsonpath='{.data.admin}' | base64 -d)
  curl -fsS -X DELETE http://127.0.0.1:9180/apisix/admin/routes/ha-smoke \
    -H "X-API-KEY: ${ADMIN_KEY}" >/dev/null || true
  kubectl delete ns apisix-smoke --wait=true
  echo "OK: 测试路由与临时命名空间已无痕清理。"
)
```

---

## 6. 北向入口高可用接入建议与日常运维备查（Day-2 Ops）

### 6.1 外部流量接入 3 台 Master（`.14 / .15 / .16`）的三种标准方式

当前 `10.157.64.14`、`10.157.64.15`、`10.157.64.16` 三台机器的 `80 / 443` 端口完全对等提供服务，上游调用方可按机房基础设施任选以下方式接入：

| 接入方案 | 适用场景 | 配置要点 |
| :--- | :--- | :--- |
| **方案 1：硬件 / 云四层负载均衡（F5 / 云 SLB / 外部 Nginx）** | 有前置硬件 LB 或机房边界网关 | 后端池填入 `10.157.64.14:80`、`.15:80`、`.16:80`（及 `:443`），开启 TCP `:80` 主动探活，任一 Master 维护自动秒级摘流 |
| **方案 2：内网 DNS 多 A 记录轮询** | 局域网内部调用且无额外 LB 设备 | 将网关域名（如 `api.internal.lan`）同时解析到 `.14`、`.15`、`.16` 三条 A 记录 |
| **方案 3（可选增强）：在 3 台 Master 部署 Keepalived 虚拟 IP（VIP）** | 无前置 LB，但要求对外只暴露 **1 个固定高可用 IP** | 申请同网段 1 个空闲 IP（如 `10.157.64.20`），在 3 台 Master 安装 `keepalived` 探活本机 `:80` 端口；主节点故障时 VIP 1 秒内自动漂移至存活 Master（附录提供模板） |

### 6.2 常见生产路由配置模板（K8s 内部服务 / 宿主机服务 / 大模型 SSE 流式接口）

通过 Admin UI（`/ui/`）或 Admin API 配置路由时，推荐参考以下两类典型场景：

#### 场景 A：代理大模型推理 / SSE 流式响应 / WebSocket 服务（防流式卡顿与长连接超时）

代理 LLM 推理服务（如 `vLLM` / `SGLang` / 宿主机推理容器）时，建议拉长 `upstream.timeout`（默认 `6s` 在长首字延迟 TTFT 下易触发 `504`），流式 SSE 原生由 APISIX 透传无需额外关闭缓冲：

```bash
# 示例：将 /v1/* 转发至 Worker 宿主机或集群内推理服务，放宽连接/发送/读取超时至 600s，并开启被动健康检查自动剔除故障实例
ADMIN_KEY=$(kubectl -n apisix get secret apisix-admin-credentials -o jsonpath='{.data.admin}' | base64 -d)
curl -fsS -X PUT http://127.0.0.1:9180/apisix/admin/routes/llm-gateway-demo \
  -H "X-API-KEY: ${ADMIN_KEY}" -H "Content-Type: application/json" \
  -d '{
    "name": "llm-inference-route",
    "uris": ["/v1/*"],
    "enable_websocket": true,
    "upstream": {
      "type": "roundrobin",
      "nodes": {
        "10.157.64.17:8000": 1,
        "10.157.64.18:8000": 1
      },
      "timeout": {
        "connect": 10,
        "send": 600,
        "read": 600
      },
      "keepalive_pool": {
        "size": 320,
        "idle_timeout": 60,
        "requests": 1000
      }
    }
  }'
```
*(注：以上为命令模板示例，实际使用时请替换为真实后端地址与路由名。)*

#### 场景 B：上传 HTTPS 证书开启 `:443` TLS 卸载

```bash
ADMIN_KEY=$(kubectl -n apisix get secret apisix-admin-credentials -o jsonpath='{.data.admin}' | base64 -d)
curl -fsS -X PUT http://127.0.0.1:9180/apisix/admin/ssls/prod-wildcard-cert \
  -H "X-API-KEY: ${ADMIN_KEY}" -H "Content-Type: application/json" \
  -d "{
    \"cert\": $(jq -Rs . < /path/to/fullchain.pem),
    \"key\": $(jq -Rs . < /path/to/privkey.pem),
    \"snis\": [\"api.example.com\", \"*.example.com\"]
  }"
```

### 6.3 `apisix-etcd` 路由配置定时快照备份与灾备恢复

所有 APISIX 路由、上游、插件与 SSL 证书均保存在 `apisix-etcd` 中，建议在 `k8s-master-1` 配置每日自动快照落盘至 `/data/offline-bundle/apisix-backup/`：

```bash
(
  set -euo pipefail
  sudo mkdir -p /data/offline-bundle/apisix-backup
  sudo chown -R k8sadmin:k8sadmin /data/offline-bundle/apisix-backup

  cat << 'EOF' | sudo tee /usr/local/bin/backup-apisix-etcd.sh >/dev/null
#!/usr/bin/env bash
set -euo pipefail
BACKUP_DIR="/data/offline-bundle/apisix-backup"
mkdir -p "${BACKUP_DIR}"
TS=$(date '+%Y%m%d-%H%M%S')

# 自动选取当前存活的一个 apisix-etcd Pod 执行快照导出
POD=$(KUBECONFIG=/home/k8sadmin/.kube/config kubectl -n apisix get pods -l app.kubernetes.io/name=etcd \
  --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')

KUBECONFIG=/home/k8sadmin/.kube/config kubectl -n apisix exec "${POD}" -- \
  etcdctl --endpoints=http://127.0.0.1:2379 snapshot save /tmp/apisix-etcd.db >/dev/null
KUBECONFIG=/home/k8sadmin/.kube/config kubectl -n apisix cp \
  "${POD}:/tmp/apisix-etcd.db" "${BACKUP_DIR}/apisix-etcd-${TS}.db" >/dev/null
KUBECONFIG=/home/k8sadmin/.kube/config kubectl -n apisix exec "${POD}" -- rm -f /tmp/apisix-etcd.db

cp -f "${BACKUP_DIR}/apisix-etcd-${TS}.db" "${BACKUP_DIR}/apisix-etcd-latest.db"
find "${BACKUP_DIR}" -name 'apisix-etcd-20*.db' -mtime +14 -delete
echo "[$(date '+%F %T')] Saved APISIX etcd snapshot: ${BACKUP_DIR}/apisix-etcd-${TS}.db"
EOF

  sudo chmod 755 /usr/local/bin/backup-apisix-etcd.sh
  /usr/local/bin/backup-apisix-etcd.sh

  echo '15 2 * * * k8sadmin /usr/local/bin/backup-apisix-etcd.sh >> /var/log/apisix-etcd-backup.log 2>&1' \
    | sudo tee /etc/cron.d/apisix-etcd-backup >/dev/null
  sudo chmod 644 /etc/cron.d/apisix-etcd-backup
  ls -lh /data/offline-bundle/apisix-backup/
)
```

### 6.4 对接 Prometheus 监控（若已部署 `kube-prometheus-stack`）

若集群中部署了 `kube-prometheus-stack`，直接应用以下 `PodMonitor` 即可自动采集 3 台 Master 上 APISIX 的 QPS、延迟分位数（P95/P99）、上游健康度与带宽指标（需同时在目标路由开启 `prometheus` 插件）：

```bash
cat << 'EOF' | kubectl apply -f -
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: apisix-gateway
  namespace: apisix
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: apisix
  podMetricsEndpoints:
    - targetPort: 9091
      path: /apisix/prometheus/metrics
      interval: 15s
EOF
```

### 6.5 安全卸载与彻底重置备查（平时请勿执行）

由于使用了 `local-path-retain` 防误删策略，`helm uninstall` 默认会安全保留 3 台 Master `/data/local-path-provisioner` 下的 `etcd` 历史数据卷；仅在需要**彻底清空重装**时按需删除 PVC 与 PV：

```bash
# 1. 仅卸载网关程序（保留 PVC / PV 历史路由数据与 Admin Key Secret）
helm -n apisix uninstall apisix

# 2. 【高危仅彻底重置时执行】连同持久化路由数据与命名空间一并清空
kubectl -n apisix delete pvc --all
kubectl delete ns apisix
```

---

## 附录：可选为 3 台 Master 配置 Keepalived 单入口高可用虚拟 IP（VIP）

若机房没有前置硬件负载均衡器，希望向外部调用方提供 **唯一固定的高可用网关入口 IP**（例如同网段空闲 IP `10.157.64.20`），可在 3 台 Master（`.14 / .15 / .16`）上加装轻量级 `keepalived`，实时探活本机 APISIX `:80` 端口：

```bash
# 在每台 Master 分别执行（注意修改 VIP、NIC 业务网卡名；PRIORITY 在 .14/.15/.16 上分别设为 100 / 90 / 80）
sudo apt-get update && sudo apt-get install -y keepalived

export VIP="10.157.64.20/24"
export VRID="64"               # 同一二层网段若有多套 Keepalived，请确保 virtual_router_id (1-255) 唯一不冲突
export NIC=$(ip -o -4 route show to default | awk '{print $5; exit}')
export PRIORITY="100"          # k8s-master-1 设 100，k8s-master-2 设 90，k8s-master-3 设 80

cat << 'CHK' | sudo tee /etc/keepalived/check_apisix.sh >/dev/null
#!/usr/bin/env bash
ss -tln | awk '{print $4}' | grep -qE '(^|:)80$'
CHK
sudo chmod 755 /etc/keepalived/check_apisix.sh

cat << EOF | sudo tee /etc/keepalived/keepalived.conf >/dev/null
global_defs {
    script_user root
    enable_script_security
}
vrrp_script chk_apisix {
    script "/etc/keepalived/check_apisix.sh"
    interval 2
    weight -30
    fall 2
    rise 2
}
vrrp_instance VI_APISIX {
    state BACKUP
    interface ${NIC}
    virtual_router_id ${VRID}
    priority ${PRIORITY}
    nopreempt
    advert_int 1
    authentication {
        auth_type PASS
        auth_pass ApisixHa24
    }
    virtual_ipaddress {
        ${VIP}
    }
    track_script {
        chk_apisix
    }
}
EOF

sudo systemctl enable --now keepalived && sudo systemctl restart keepalived
ip -4 addr show dev "${NIC}"
```

配置完成后，外部统一访问 `http://10.157.64.20` / `https://10.157.64.20` 即可：当承载 VIP 的节点停机或本机 APISIX `:80` 进程退出时，VIP 会在 `2~3` 秒内自动无损漂移至另一台健康的 Master 节点（开启 `nopreempt` 非抢占模式，避免旧节点恢复时二次抖动）。
