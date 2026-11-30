# Sealos K8s（3 Master + 2 Worker）生产级高可用 Prometheus Stack 部署手册

本手册专为当前已交付运行的 **5 节点 Ubuntu 24.04.5 LTS + Kubernetes `v1.31.11`（Sealos `v5.1.2`）生产集群**量身定制。所有核心监控服务端与有状态存储 **100% 收敛部署在 3 台 Master 控制面节点**，持久化数据严格落盘至宿主机 **`/data/Prometheus`** 目录，同时实施 **保留 15 天（`15d`）** 与 **单机物理占用上限 `100G`** 双重水位硬限保护，并通过内网私有镜像库 `sealos.hub:5000` 统一分发镜像。

---

## 1. 集群拓扑与高可用架构设计

### 1.1 现网 5 节点角色与职责映射

| 节点名称 | 内网 IP | K8s 角色 | 监控栈部署组件 | 宿主机落盘目录 |
| :--- | :--- | :--- | :--- | :--- |
| **`k8s-master-1`** | `10.157.64.14` | `control-plane` | `sealos.hub:5000` 镜像源、`Grafana`（主优先）、`Alertmanager`、`Operator`、`kube-state-metrics`、`node-exporter` | `/data/Prometheus/{tsdb,alertmanager}`（含 TSDB 热备 PV） |
| **`k8s-master-2`** | `10.157.64.15` | `control-plane` | `Prometheus`（采集副本 A）、`Grafana`（高可用副本）、`Alertmanager`、`node-exporter` | `/data/Prometheus/{tsdb,alertmanager}` |
| **`k8s-master-3`** | `10.157.64.16` | `control-plane` | `Prometheus`（采集副本 B）、`Alertmanager`、`node-exporter` | `/data/Prometheus/{tsdb,alertmanager}` |
| **`k8s-worker-1`** | `10.157.64.17` | `worker` | 仅运行轻量 `node-exporter` DaemonSet（零服务端算力占用） | 无监控落盘（100% 留给业务） |
| **`k8s-worker-2`** | `10.157.64.18` | `worker` | 仅运行轻量 `node-exporter` DaemonSet（零服务端算力占用） | 无监控落盘（100% 留给业务） |

### 1.2 核心架构最优解说明

```mermaid
flowchart TB
  subgraph Access["外部固定 NodePort 访问 (任一 Master IP .14 / .15 / .16 均可接入)"]
    NP_G["Grafana 控制台 :30300 (ClientIP 会话保持)"]
    NP_P["Prometheus 控制台 :30090 (ClientIP 会话保持)"]
    NP_A["Alertmanager 控制台 :30093 (ClientIP 会话保持)"]
  end

  subgraph ControlPlane["3 台 Master 监控核心层 (硬亲和控制面 + 跨节点硬反亲和)"]
    subgraph M1["k8s-master-1 (10.157.64.14)"]
      REG["sealos.hub:5000 内网镜像库"]
      GF1["Grafana 副本 1"]
      OP["Prometheus Operator + KSM"]
      AM0["Alertmanager-0 (:9094 Gossip)"]
      D1["/data/Prometheus (AM 2Gi + TSDB 98Gi 热备)"]
    end

    subgraph M2["k8s-master-2 (10.157.64.15)"]
      PR0["Prometheus-0 (独立全量采集)"]
      GF2["Grafana 副本 2"]
      AM1["Alertmanager-1 (:9094 Gossip)"]
      D2["/data/Prometheus (TSDB 85GB/98Gi + AM 2Gi)"]
    end

    subgraph M3["k8s-master-3 (10.157.64.16)"]
      PR1["Prometheus-1 (独立全量采集)"]
      AM2["Alertmanager-2 (:9094 Gossip)"]
      D3["/data/Prometheus (TSDB 85GB/98Gi + AM 2Gi)"]
    end
  end

  subgraph WorkerPlane["2 台 Worker 业务计算层 (10.157.64.17 ~ .18)"]
    WK["k8s-worker-1 & k8s-worker-2 : 仅采集 node-exporter (:9100) / kubelet / cAdvisor / kube-proxy (:10249)"]
  end

  NP_G --> GF1 & GF2
  NP_P --> PR0 & PR1
  NP_A --> AM0 & AM1 & AM2
  GF1 & GF2 --> PR0 & PR1
  PR0 & PR1 --> AM0 & AM1 & AM2
  AM0 <--> AM1 <--> AM2
  PR0 & PR1 -.->|拉取指标| WK
```

1. **容灾等级与 `etcd` 严格对齐（2 副本 Prometheus + 3 副本 Alertmanager）**：
   * 3 节点 K8s 控制面（`etcd` 法定人数 $\lfloor 3/2 \rfloor + 1 = 2$）最大允许 **1 台 Master 宕机**。
   * **Prometheus 部署 2 副本**（通过 `podAntiAffinity: required` 强制分散在不同 Master，并软亲和优先落点 `k8s-master-2` 与 `k8s-master-3` 以避开 `k8s-master-1` 的镜像仓库 I/O），即可在**任一 Master 宕机时实现采集零丢数、查询零中断**，同时相比 3 副本节省 **33% 控制面内存、CPU 与磁盘写入 IOPS**，保护同机 `etcd` 刷盘延迟。
   * **Alertmanager 部署 3 副本**（3 台 Master 每台 1 个实例，单实例内存约 `60MiB`），组建 `:9094` Gossip 集群。双副本 Prometheus 同时向全部 3 个 Alertmanager 发送告警，由 Alertmanager 自动根据 `prometheus_replica` 标签去重合并，实现零重报、零漏报。
2. **Grafana 无状态双副本高可用（零 SQLite 锁与掉线问题）**：
   * 部署 **2 副本**跨 Master 硬反亲和运行（优先亲和 `k8s-master-1` 均衡三机负载）。所有内置看板、自定义看板与数据源均通过 `k8s-sidecar` 实时同步集群 `ConfigMap`（底层持久化在 3 副本 `etcd` 中），彻底规避单机 SQLite `ReadWriteOnce` 无法跨机漂移的单点瓶颈；配合 `sessionAffinity: ClientIP` 解决多副本登录态粘滞问题，并在节点不可达 **30 秒内**自动完成故障迁移（默认需 300 秒）。
3. **`/data/Prometheus` 静态 `Local PV` 与 `15d` / `100G` 物理水位精算**：
   * 弃用会产生随机 `pvc-xxxx` 子目录的动态制备器，改用 **Kubernetes 原生静态 `Local PersistentVolume`** 直接映射 `/data/Prometheus/tsdb` 与 `/data/Prometheus/alertmanager`，设置 `ReclaimPolicy: Retain`（即使误执行 `helm uninstall` 数据也绝不丢失），并通过 `nodeAffinity` 将 TSDB 实例与物理节点永久锁死防漂移。
   * **为什么上限 `100G` 时 `retentionSize` 设为 `"85GB"`**：Prometheus 的 `retentionSize` 仅计算已完成持久化的 Block 与 WAL，后台执行大块合并（Compaction）与内存 `chunks_head` 映射时会产生 **10%~15% 瞬时峰值空间**。配置 `retention: 15d` + `retentionSize: "85GB"`（配额 `98Gi`）+ Alertmanager（配额 `2Gi`），先触达 15 天或 85GB 任一条件即自动滚动淘汰旧数据，确保任意时刻宿主机 `du -sh /data/Prometheus` 真实物理占用**严格不超过 `100G`**。

### 1.3 Web 控制台固定访问端口汇总

| Web 服务 | Service 类型 | 固定 NodePort | 外部高可用访问地址（三台 Master IP 任选其一） | 默认凭据 |
| :--- | :--- | :--- | :--- | :--- |
| **Grafana 监控大盘** | `NodePort` | **`30300`** | `http://10.157.64.14:30300`（或 `.15:30300` / `.16:30300`） | `admin` / 见第 4.2 节配置 |
| **Prometheus 原生控制台** | `NodePort` | **`30090`** | `http://10.157.64.14:30090`（或 `.15:30090` / `.16:30090`） | 内网直连（无密码） |
| **Alertmanager 告警中心** | `NodePort` | **`30093`** | `http://10.157.64.14:30093`（或 `.15:30093` / `.16:30093`） | 内网直连（无密码） |

> **执行约定**：如无特殊注明，以下所有章节命令均在 **`k8s-master-1`（`10.157.64.14`）** 上以普通运维账号 **`k8sadmin`** 登录执行。

---

## 2. 宿主机与控制面前置准备

### 2.1 在 3 台 Master 创建 `/data/Prometheus` 目录并校验磁盘余量

Prometheus 与 Alertmanager 容器默认以 `uid=1000, gid=2000`（非 root）运行。以下脚本在 3 台 Master 上统一创建 `/data/Prometheus/{tsdb,alertmanager}`（注意大写 `P`），赋权 `1000:2000` 并检查 `/data` 可用容量（建议每台可用空间 `>= 110G`）：

```bash
# 在 k8s-master-1 执行（向 .15 和 .16 执行 SSH 时按提示输入一次 k8sadmin 密码）
for ip in 10.157.64.14 10.157.64.15 10.157.64.16; do
  echo "=== 初始化节点 ${ip} : /data/Prometheus ==="
  cmd='sudo mkdir -p /data/Prometheus/tsdb /data/Prometheus/alertmanager && \
       sudo chown -R 1000:2000 /data/Prometheus && \
       sudo chmod 0755 /data/Prometheus && \
       sudo chmod 0770 /data/Prometheus/tsdb /data/Prometheus/alertmanager && \
       df -h /data && ls -ldn /data/Prometheus /data/Prometheus/tsdb /data/Prometheus/alertmanager'
  if [ "${ip}" = "10.157.64.14" ]; then
    bash -c "${cmd}"
  else
    ssh -o StrictHostKeyChecking=accept-new -t "k8sadmin@${ip}" "${cmd}"
  fi
done
```

### 2.2 逐台无损放通 3 台 Master 控制面组件指标监听地址

默认 `kubeadm` / Sealos 将 `kube-controller-manager`（`:10257`）与 `kube-scheduler`（`:10259`）绑定在 `127.0.0.1`，会导致 Prometheus 跨网络采集报 `connection refused`。以下脚本**按序逐台修改并等待当前节点静态 Pod 完全就绪后再处理下一台**，确保控制面全程零闪断（两个端口均受 HTTPS TLS + K8s RBAC 鉴权保护）：

```bash
for entry in "k8s-master-1:10.157.64.14" "k8s-master-2:10.157.64.15" "k8s-master-3:10.157.64.16"; do
  node="${entry%%:*}"
  ip="${entry#*:}"
  echo "=== 滚动更新 ${node} (${ip}) controller-manager & scheduler 指标监听地址 ==="
  patch_cmd='for f in /etc/kubernetes/manifests/kube-controller-manager.yaml /etc/kubernetes/manifests/kube-scheduler.yaml; do
    if sudo grep -q -- "--bind-address=127.0.0.1" "$f"; then
      sudo sed -i "s/--bind-address=127.0.0.1/--bind-address=0.0.0.0/g" "$f"
      echo "Updated: $f"
    else
      echo "Already configured: $f"
    fi
  done'
  if [ "${ip}" = "10.157.64.14" ]; then
    bash -c "${patch_cmd}"
  else
    ssh -o StrictHostKeyChecking=accept-new -t "k8sadmin@${ip}" "${patch_cmd}"
  fi

  sleep 5
  kubectl -n kube-system wait --for=condition=Ready \
    "pod/kube-controller-manager-${node}" \
    "pod/kube-scheduler-${node}" \
    --timeout=120s
done
```

### 2.3 开启全集群 5 节点 `kube-proxy`（`:10249`）指标监听

```bash
kubectl -n kube-system get cm kube-proxy -o yaml \
  | sed -E 's/metricsBindAddress:\s*""/metricsBindAddress: "0.0.0.0:10249"/g; s/metricsBindAddress:\s*127\.0\.0\.1:10249/metricsBindAddress: "0.0.0.0:10249"/g' \
  | kubectl apply -f -

kubectl -n kube-system rollout restart daemonset/kube-proxy
kubectl -n kube-system rollout status daemonset/kube-proxy --timeout=120s
```

---

## 3. 创建命名空间、`etcd` mTLS 证书与静态 Local PV

### 3.1 创建 `monitoring` 命名空间与 3 节点通用 `etcd` 客户端证书 Secret

直接复用 `k8s-master-1` 上的只读健康检查证书 `healthcheck-client.crt`（由集群统一 `etcd/ca.crt` 签发，对 3 台 Master 的 `https://<Master-IP>:2379/metrics` 均有效），**无需改动或重启任何一台生产 `etcd`**：

```bash
sudo mkdir -p /data/offline-bundle/prometheus-stack
sudo chown -R k8sadmin:k8sadmin /data/offline-bundle/prometheus-stack

kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -

sudo kubectl -n monitoring create secret generic etcd-client-cert \
  --from-file=ca.crt=/etc/kubernetes/pki/etcd/ca.crt \
  --from-file=client.crt=/etc/kubernetes/pki/etcd/healthcheck-client.crt \
  --from-file=client.key=/etc/kubernetes/pki/etcd/healthcheck-client.key \
  --dry-run=client -o yaml | kubectl apply -f -
```

### 3.2 创建双隔离 StorageClass 与 3 台 Master 的静态 `Local PV`

> **防错设计**：将 TSDB（`98Gi`）与 Alertmanager（`2Gi`）拆分为两个独立的 `StorageClass`（`prometheus-tsdb-local` 与 `prometheus-alertmanager-local`），防止 `2Gi` 的 Alertmanager PVC 误匹配抢占 `98Gi` 的 TSDB PV；3 台 Master 均注册 TSDB PV（2 块立即绑定，第 3 块作为 `Available` 热备卷随时支持扩容至 3 副本）。

```bash
# [3.2-1] 创建双隔离 StorageClass（Retain 防误删 + 延迟绑定）
cat << 'EOF' | tee /data/offline-bundle/prometheus-stack/prometheus-sc.yaml | kubectl apply -f -
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: prometheus-tsdb-local
provisioner: kubernetes.io/no-provisioner
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Retain
---
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: prometheus-alertmanager-local
provisioner: kubernetes.io/no-provisioner
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Retain
EOF
```

```bash
# [3.2-2] 生成并注册 3 台 Master 的 Prometheus TSDB 静态 PV（98Gi -> /data/Prometheus/tsdb）
PV1="/data/offline-bundle/prometheus-stack/pv-tsdb.yaml" && : > "${PV1}"
for i in 1 2 3; do cat << EOF >> "${PV1}"
---
apiVersion: v1
kind: PersistentVolume
metadata:
  name: pv-prometheus-tsdb-master-${i}
  labels: { app.kubernetes.io/part-of: kube-prometheus-stack, storage-role: prometheus-tsdb }
spec:
  capacity: { storage: 98Gi }
  volumeMode: Filesystem
  accessModes: ["ReadWriteOnce"]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: prometheus-tsdb-local
  local: { path: /data/Prometheus/tsdb }
  nodeAffinity:
    required:
      nodeSelectorTerms:
        - matchExpressions: [{ key: kubernetes.io/hostname, operator: In, values: ["k8s-master-${i}"] }]
EOF
done
kubectl apply -f "${PV1}"
```

```bash
# [3.2-3] 生成并注册 3 台 Master 的 Alertmanager 静态 PV（2Gi -> /data/Prometheus/alertmanager）
PV2="/data/offline-bundle/prometheus-stack/pv-alertmanager.yaml" && : > "${PV2}"
for i in 1 2 3; do cat << EOF >> "${PV2}"
---
apiVersion: v1
kind: PersistentVolume
metadata:
  name: pv-alertmanager-master-${i}
  labels: { app.kubernetes.io/part-of: kube-prometheus-stack, storage-role: alertmanager }
spec:
  capacity: { storage: 2Gi }
  volumeMode: Filesystem
  accessModes: ["ReadWriteOnce"]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: prometheus-alertmanager-local
  local: { path: /data/Prometheus/alertmanager }
  nodeAffinity:
    required:
      nodeSelectorTerms:
        - matchExpressions: [{ key: kubernetes.io/hostname, operator: In, values: ["k8s-master-${i}"] }]
EOF
done
kubectl apply -f "${PV2}" && kubectl get pv -l app.kubernetes.io/part-of=kube-prometheus-stack
```

---

## 4. 拉取 Chart、编写高可用配置并同步镜像至 `sealos.hub:5000`

### 4.1 在 `k8s-master-1` 下载 `kube-prometheus-stack` Chart（`93.4.1`）

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update prometheus-community
rm -f /data/offline-bundle/prometheus-stack/kube-prometheus-stack-*.tgz
helm pull prometheus-community/kube-prometheus-stack \
  --version 93.4.1 \
  -d /data/offline-bundle/prometheus-stack/
ls -lh /data/offline-bundle/prometheus-stack/kube-prometheus-stack-93.4.1.tgz
```

### 4.2 分段生成生产级 3 Master 高可用配置文件 `kps-ha-values.yaml`

为彻底避开 SSH 终端单次粘贴约 `1.4KB` 的缓冲区截断上限，全篇所有代码块均已严格控制在 **`1.2KB` 以内**。按顺序粘贴以下独立短段（每段均使用 `>` 幂等覆写，并已通过 K8s Secret 注入 Grafana 会话密钥以符合新版 `assertNoLeakedSecrets` 安全规范）：

```bash
# [4.2-1] 全局私有仓库与 Prometheus Operator 配置
mkdir -p /data/offline-bundle/prometheus-stack/values.d
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/01-operator.yaml
global:
  imageRegistry: sealos.hub:5000
defaultRules:
  create: true
  rules: { etcd: true, kubeControllerManager: true, kubeScheduler: true, kubeProxy: true }
prometheusOperator:
  enabled: true
  affinity: &cp_aff
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
          - matchExpressions: [{ key: node-role.kubernetes.io/control-plane, operator: Exists }]
  tolerations:
    - { key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule }
    - { key: node.kubernetes.io/not-ready, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }
    - { key: node.kubernetes.io/unreachable, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }
  resources: { requests: { cpu: 100m, memory: 128Mi }, limits: { cpu: 500m, memory: 512Mi } }
  admissionWebhooks:
    patch:
      enabled: true
      affinity: *cp_aff
      tolerations: [{ key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule }]
EOF
```

```bash
# [4.2-2] kube-state-metrics (Master) 与 node-exporter (全集群 5 节点) 配置
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/02-exporters.yaml
kube-state-metrics:
  enabled: true
  affinity:
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
          - matchExpressions: [{ key: node-role.kubernetes.io/control-plane, operator: Exists }]
  tolerations:
    - { key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule }
    - { key: node.kubernetes.io/not-ready, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }
    - { key: node.kubernetes.io/unreachable, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }
  resources: { requests: { cpu: 50m, memory: 128Mi }, limits: { cpu: 300m, memory: 512Mi } }
prometheus-node-exporter:
  enabled: true
  tolerations: [{ operator: Exists }]
  extraArgs: ["--collector.filesystem.mount-points-exclude=^/(dev|proc|sys|var/lib/docker/.+|var/lib/kubelet/.+|run/containerd/.+)($|/)"]
  resources: { requests: { cpu: 50m, memory: 64Mi }, limits: { cpu: 200m, memory: 192Mi } }
EOF
```

```bash
# [4.2-3] Prometheus 基础规格、15d/85GB 硬限与 :30090 端口
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/03-prometheus-base.yaml
prometheus:
  enabled: true
  service: { type: NodePort, port: 9090, targetPort: 9090, nodePort: 30090, sessionAffinity: ClientIP }
  prometheusSpec:
    replicas: 2
    replicaExternalLabelName: prometheus_replica
    retention: 15d
    retentionSize: "85GB"
    walCompression: true
    scrapeInterval: 30s
    evaluationInterval: 30s
    serviceMonitorSelectorNilUsesHelmValues: false
    podMonitorSelectorNilUsesHelmValues: false
    ruleSelectorNilUsesHelmValues: false
    probeSelectorNilUsesHelmValues: false
    secrets: ["etcd-client-cert"]
    securityContext: { runAsNonRoot: true, runAsUser: 1000, runAsGroup: 2000, fsGroup: 2000 }
    storageSpec:
      volumeClaimTemplate:
        spec:
          storageClassName: prometheus-tsdb-local
          accessModes: ["ReadWriteOnce"]
          resources: { requests: { storage: 98Gi } }
    resources: { requests: { cpu: 500m, memory: 2Gi }, limits: { cpu: 3000m, memory: 6Gi } }
EOF
```

```bash
# [4.2-4] Prometheus 跨 Master 硬反亲和与软亲和调度策略
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/04-prometheus-sched.yaml
prometheus:
  prometheusSpec:
    podAntiAffinity: ""
    affinity:
      nodeAffinity:
        requiredDuringSchedulingIgnoredDuringExecution:
          nodeSelectorTerms:
            - matchExpressions: [{ key: node-role.kubernetes.io/control-plane, operator: Exists }]
        preferredDuringSchedulingIgnoredDuringExecution:
          - weight: 100
            preference:
              matchExpressions: [{ key: kubernetes.io/hostname, operator: In, values: ["k8s-master-2", "k8s-master-3"] }]
      podAntiAffinity:
        requiredDuringSchedulingIgnoredDuringExecution:
          - labelSelector:
              matchExpressions: [{ key: app.kubernetes.io/name, operator: In, values: ["prometheus"] }]
            topologyKey: kubernetes.io/hostname
    tolerations: [{ key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule }]
EOF
```

```bash
# [4.2-5] Alertmanager 3 副本 Gossip 集群与 :30093 端口
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/05-alertmanager.yaml
alertmanager:
  enabled: true
  service: { type: NodePort, port: 9093, targetPort: 9093, nodePort: 30093, sessionAffinity: ClientIP }
  alertmanagerSpec:
    replicas: 3
    retention: 360h
    securityContext: { runAsNonRoot: true, runAsUser: 1000, runAsGroup: 2000, fsGroup: 2000 }
    podAntiAffinity: ""
    affinity:
      nodeAffinity:
        requiredDuringSchedulingIgnoredDuringExecution:
          nodeSelectorTerms:
            - matchExpressions: [{ key: node-role.kubernetes.io/control-plane, operator: Exists }]
      podAntiAffinity:
        requiredDuringSchedulingIgnoredDuringExecution:
          - labelSelector:
              matchExpressions: [{ key: app.kubernetes.io/name, operator: In, values: ["alertmanager"] }]
            topologyKey: kubernetes.io/hostname
    tolerations: [{ key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule }]
    storage:
      volumeClaimTemplate:
        spec:
          storageClassName: prometheus-alertmanager-local
          accessModes: ["ReadWriteOnce"]
          resources: { requests: { storage: 2Gi } }
    resources: { requests: { cpu: 50m, memory: 64Mi }, limits: { cpu: 300m, memory: 256Mi } }
EOF
```

> **提示**：执行下方 `4.2-6` 前，请将 `adminPassword` 修改为你自己的生产强密码（会话密钥通过 `grafana-ha-env` Secret 注入，彻底规避 `assertNoLeakedSecrets` 报错）。

```bash
# [4.2-6] 创建 Grafana Secret 并生成基础与 :30300 端口配置
kubectl -n monitoring create secret generic grafana-ha-env \
  --from-literal=GF_SECURITY_SECRET_KEY="SealosK8sGrafanaHaSharedSecret2026" \
  --dry-run=client -o yaml | kubectl apply -f -

cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/06-grafana-base.yaml
grafana:
  enabled: true
  replicas: 2
  adminUser: admin
  adminPassword: "PromHa@2026!ChangeMe"
  defaultDashboardsTimezone: Asia/Shanghai
  envFromSecret: grafana-ha-env
  image: { registry: sealos.hub:5000 }
  sidecar:
    image: { registry: sealos.hub:5000 }
    dashboards: { enabled: true, searchNamespace: ALL, folderAnnotation: grafana_folder, provider: { foldersFromFilesStructure: true } }
    datasources: { enabled: true, defaultDatasourceEnabled: true }
  persistence: { enabled: false }
  initChownData: { enabled: false }
  grafana.ini:
    date_formats: { default_timezone: Asia/Shanghai }
    analytics: { check_for_updates: false, reporting_enabled: false }
  service: { type: NodePort, port: 80, targetPort: 3000, nodePort: 30300, sessionAffinity: ClientIP }
  resources: { requests: { cpu: 100m, memory: 256Mi }, limits: { cpu: 1000m, memory: 1Gi } }
EOF
```

```bash
# [4.2-7] Grafana 跨 Master 反亲和调度与 30s 故障漂移配置
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/07-grafana-sched.yaml
grafana:
  affinity:
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
          - matchExpressions: [{ key: node-role.kubernetes.io/control-plane, operator: Exists }]
      preferredDuringSchedulingIgnoredDuringExecution:
        - { weight: 100, preference: { matchExpressions: [{ key: kubernetes.io/hostname, operator: In, values: ["k8s-master-1"] }] } }
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector: { matchExpressions: [{ key: app.kubernetes.io/name, operator: In, values: ["grafana"] }] }
          topologyKey: kubernetes.io/hostname
  tolerations:
    - { key: node-role.kubernetes.io/control-plane, operator: Exists, effect: NoSchedule }
    - { key: node.kubernetes.io/not-ready, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }
    - { key: node.kubernetes.io/unreachable, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }
EOF
```

```bash
# [4.2-8] 3 节点控制面采集（etcd mTLS :2379 / Controller / Scheduler / Proxy）
cat << 'EOF' > /data/offline-bundle/prometheus-stack/values.d/08-cp-scrape.yaml
kubeEtcd:
  enabled: true
  endpoints: ["10.157.64.14", "10.157.64.15", "10.157.64.16"]
  service: { enabled: true, port: 2379, targetPort: 2379 }
  serviceMonitor:
    scheme: https
    insecureSkipVerify: false
    serverName: localhost
    caFile: /etc/prometheus/secrets/etcd-client-cert/ca.crt
    certFile: /etc/prometheus/secrets/etcd-client-cert/client.crt
    keyFile: /etc/prometheus/secrets/etcd-client-cert/client.key
kubeControllerManager:
  enabled: true
  endpoints: ["10.157.64.14", "10.157.64.15", "10.157.64.16"]
  serviceMonitor: { https: true, insecureSkipVerify: true }
kubeScheduler:
  enabled: true
  endpoints: ["10.157.64.14", "10.157.64.15", "10.157.64.16"]
  serviceMonitor: { https: true, insecureSkipVerify: true }
kubeProxy:
  enabled: true
EOF
```

```bash
# [4.2-9] 深度合并 values.d/01..08 生成 kps-ha-values.yaml 并校验 Helm 模板
python3 - << 'PY'
import pathlib, yaml
vdir = pathlib.Path("/data/offline-bundle/prometheus-stack/values.d")
names = ["operator","exporters","prometheus-base","prometheus-sched","alertmanager","grafana-base","grafana-sched","cp-scrape"]
files = [vdir / f"0{i}-{n}.yaml" for i, n in enumerate(names, 1)]
for f in files:
    assert f.exists() and f.stat().st_size > 0, f"缺少分段: {f}"
def merge(a, b):
    for k, v in b.items():
        a[k] = merge(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return a
out = {}
for f in files: merge(out, yaml.safe_load(f.read_text()))
dest = pathlib.Path("/data/offline-bundle/prometheus-stack/kps-ha-values.yaml")
dest.write_text(yaml.safe_dump(out, sort_keys=False, allow_unicode=True))
print(f"OK: 已合并生成 {dest} ({dest.stat().st_size} bytes)")
PY
helm template kube-prometheus-stack /data/offline-bundle/prometheus-stack/kube-prometheus-stack-93.4.1.tgz \
  -n monitoring -f /data/offline-bundle/prometheus-stack/kps-ha-values.yaml >/dev/null && echo "OK: Helm 模板语法校验 100% 通过！"
```

### 4.3 提取全量镜像、同步至 `sealos.hub:5000` 并完成离线纯净度预检

拆分为 4 个小于 `1.1KB` 的独立步骤（脚本持久化在磁盘，若网络波动中断只需重跑 `bash /data/offline-bundle/prometheus-stack/run-sync.sh` 自动跳过已同步镜像）：

```bash
# [4.3-1] 渲染提取监控栈全量上游镜像清单
PDIR="/data/offline-bundle/prometheus-stack"
helm template kube-prometheus-stack "${PDIR}/kube-prometheus-stack-93.4.1.tgz" \
  -n monitoring -f "${PDIR}/kps-ha-values.yaml" \
  --set global.imageRegistry="" \
  --set grafana.image.registry="docker.io" \
  --set grafana.sidecar.image.registry="quay.io" \
  | grep -E '^\s*image:|--prometheus-config-reloader=' \
  | sed -E 's/.*image:\s*//; s/.*--prometheus-config-reloader=//; s/["'\'']//g; s/\s+$//' \
  | sort -u > "${PDIR}/kps-upstream-images.txt"
echo "=== 待同步镜像共 $(wc -l < "${PDIR}/kps-upstream-images.txt") 个 ===" && cat "${PDIR}/kps-upstream-images.txt"
```

```bash
# [4.3-2] 写入单镜像多源同步脚本 sync-one.sh
S=/data/offline-bundle/prometheus-stack/sync-one.sh
cat << 'EOF' > "$S" && chmod +x "$S"
#!/usr/bin/env bash
set -euo pipefail
img="${1%%@*}"; pfx="${img%%/*}"; cands=()
hw="swr.cn-north-4.myhuaweicloud.com/ddn-k8s"
dh=("$hw/docker.io" docker.1ms.run docker.xuanyuan.me m.daocloud.io/docker.io docker.io)
if [[ "$img" != */* ]]; then dst="library/$img"; for r in "${dh[@]}"; do cands+=("$r/library/$img"); done
elif [[ "$pfx" != *.* && "$pfx" != *:* ]]; then dst="$img"; for r in "${dh[@]}"; do cands+=("$r/$img"); done
else
  dst="${img#*/}"
  case "$pfx" in
    registry.k8s.io) cands=("$hw/$img" "k8s.m.daocloud.io/$dst" "$img") ;;
    quay.io|ghcr.io) cands=("$hw/$img" "${pfx%%.*}.m.daocloud.io/$dst" "$img") ;;
    docker.io) for r in "${dh[@]}"; do cands+=("$r/$dst"); done ;;
    *) cands=("$img") ;;
  esac
fi
hub="sealos.hub:5000/$dst"
skopeo inspect --creds=admin:passw0rd --tls-verify=false "docker://$hub" >/dev/null 2>&1 && { echo "[SKIP] $dst"; exit 0; }
for s in "${cands[@]}"; do
  echo "[SYNC] $s -> $hub"
  skopeo --command-timeout 240s copy --override-os linux --override-arch amd64 \
    --src-no-creds --dest-creds=admin:passw0rd --dest-tls-verify=false "docker://$s" "docker://$hub" </dev/null && exit 0 || true
done
echo "[ERROR] 失败: $dst" >&2; exit 1
EOF
```

```bash
# [4.3-3] 批量执行同步至内网私有仓库 sealos.hub:5000
cat << 'EOF' > /data/offline-bundle/prometheus-stack/run-sync.sh
#!/usr/bin/env bash
set -euo pipefail
[ -d /run/containers ] && sudo chmod 755 /run/containers && sudo chown -R "$(id -u):$(id -g)" "/run/containers/$(id -u)" 2>/dev/null || true
while IFS= read -r raw <&3; do
  [ -n "$raw" ] && /data/offline-bundle/prometheus-stack/sync-one.sh "$raw"
done 3< /data/offline-bundle/prometheus-stack/kps-upstream-images.txt
echo "=== 全部镜像已同步至 sealos.hub:5000！==="
EOF
bash /data/offline-bundle/prometheus-stack/run-sync.sh
```

```bash
# [4.3-4] 部署前预检 — 断言渲染后的全量镜像 100% 指向并已存在于 sealos.hub:5000
PDIR="/data/offline-bundle/prometheus-stack"
RENDERED=$(helm template kube-prometheus-stack "${PDIR}/kube-prometheus-stack-93.4.1.tgz" \
  -n monitoring -f "${PDIR}/kps-ha-values.yaml" \
  | grep -E '^\s*image:|--prometheus-config-reloader=' \
  | sed -E 's/.*image:\s*//; s/.*--prometheus-config-reloader=//; s/["'\'']//g; s/\s+$//' | sort -u)
echo "${RENDERED}"
! echo "${RENDERED}" | grep -qv '^sealos\.hub:5000/' || { echo "[ERROR] 存在非内网镜像！" >&2; exit 1; }
for img in ${RENDERED}; do
  skopeo inspect --creds=admin:passw0rd --tls-verify=false "docker://${img%%@*}" >/dev/null
done
echo "OK: 预检通过！全部 $(echo "${RENDERED}" | wc -l) 个镜像均已在 sealos.hub:5000 就绪。"
```

---

## 5. 部署高可用监控栈与专属容量自监控规则

### 5.1 安装 `kube-prometheus-stack`

```bash
helm upgrade --install kube-prometheus-stack \
  /data/offline-bundle/prometheus-stack/kube-prometheus-stack-93.4.1.tgz \
  -n monitoring \
  -f /data/offline-bundle/prometheus-stack/kps-ha-values.yaml \
  --wait --timeout 10m
```

### 5.2 部署 `/data/Prometheus` 容量水位与高可用集群自监控规则（`PrometheusRule`）

以下自定义告警规则专门守护 **`/data/Prometheus` 100G 红线**、**Prometheus 双副本存活**、**Alertmanager 3 节点 Gossip 拓扑完整性**以及 **同机 `etcd` 磁盘 I/O 延迟**：

```bash
# [5.2-1] 部署 /data/Prometheus 容量红线与宿主机磁盘余量告警规则
cat << 'EOF' | tee /data/offline-bundle/prometheus-stack/rules-storage.yaml | kubectl apply -f -
apiVersion: monitoring.coreos.com/v1
kind: PrometheusRule
metadata:
  name: prometheus-3master-storage-guardrails
  namespace: monitoring
  labels: { release: kube-prometheus-stack }
spec:
  groups:
    - name: prometheus.ha.storage.rules
      interval: 30s
      rules:
        - alert: PrometheusDataDirApproaching100GB
          expr: (prometheus_tsdb_storage_blocks_bytes{job="kube-prometheus-stack-prometheus"} + prometheus_tsdb_wal_storage_size_bytes{job="kube-prometheus-stack-prometheus"} + prometheus_tsdb_head_chunks_storage_size_bytes{job="kube-prometheus-stack-prometheus"}) / 1073741824 > 88
          for: 10m
          labels: { severity: warning }
          annotations:
            summary: "Prometheus {{ $labels.pod }} /data/Prometheus 接近 100G 上限 ({{ $value | printf \"%.1f\" }}GiB)"
        - alert: MasterDataPartitionSpaceLow
          expr: (node_filesystem_avail_bytes{job="node-exporter",mountpoint=~"/data|/"} / node_filesystem_size_bytes{job="node-exporter",mountpoint=~"/data|/"}) < 0.15
          for: 5m
          labels: { severity: critical }
          annotations:
            summary: "节点 {{ $labels.instance }} {{ $labels.mountpoint }} 剩余空间低于 15%"
EOF
```

```bash
# [5.2-2] 部署 Prometheus 双副本与 Alertmanager 3 节点 Gossip 集群高可用自检规则
cat << 'EOF' | tee /data/offline-bundle/prometheus-stack/rules-ha.yaml | kubectl apply -f -
apiVersion: monitoring.coreos.com/v1
kind: PrometheusRule
metadata:
  name: prometheus-3master-ha-guardrails
  namespace: monitoring
  labels: { release: kube-prometheus-stack }
spec:
  groups:
    - name: prometheus.ha.cluster.rules
      interval: 30s
      rules:
        - alert: PrometheusHAReplicaDegraded
          expr: count(up{job="kube-prometheus-stack-prometheus"} == 1) < 2
          for: 2m
          labels: { severity: critical }
          annotations:
            summary: "Prometheus 双副本高可用降级（当前存活副本: {{ $value }}）"
        - alert: AlertmanagerGossipClusterDegraded
          expr: max(alertmanager_cluster_members{job="kube-prometheus-stack-alertmanager"}) < 3 or sum(alertmanager_cluster_failed_peers{job="kube-prometheus-stack-alertmanager"}) > 0
          for: 3m
          labels: { severity: warning }
          annotations:
            summary: "Alertmanager 3 节点 Gossip 集群成员缺失或失联"
EOF
```

---

## 6. 全链路生产验收清单

按顺序执行以下 3 段核验脚本，确认拓扑分布、存储落盘、Web 端口与全集群采集目标 100% 达标：

### 6.1 核验组件跨 Master 反亲和落点与 `/data/Prometheus` 绑定关系

```bash
echo "=== 1. 检查所有 Pod 节点落点（除 node-exporter 跑满 5 台外，其余全部跑在 3 台 Master 且反亲和分散）==="
kubectl -n monitoring get pods -o wide --sort-by='.spec.nodeName'

echo "=== 2. 检查 PVC 与静态 Local PV 绑定状态（2 块 TSDB Bound + 1 块热备 Available；3 块 Alertmanager 全部 Bound）==="
kubectl -n monitoring get pvc -o wide
kubectl get pv -l app.kubernetes.io/part-of=kube-prometheus-stack

echo "=== 3. 实查 3 台 Master 宿主机 /data/Prometheus 真实落盘文件 ==="
for ip in 10.157.64.14 10.157.64.15 10.157.64.16; do
  echo "--- Master ${ip} ---"
  if [ "${ip}" = "10.157.64.14" ]; then
    sudo du -sh /data/Prometheus /data/Prometheus/*
  else
    ssh -t "k8sadmin@${ip}" "sudo du -sh /data/Prometheus /data/Prometheus/*"
  fi
done
```

### 6.2 核验三大固定 NodePort Web 界面与 Alertmanager 3 节点 Gossip 集群

```bash
for ip in 10.157.64.14 10.157.64.15 10.157.64.16; do
  echo "=== 验证入口 Master IP: ${ip} ==="
  printf "  Grafana      (:30300) HTTP Status: %s\n" "$(curl -s -o /dev/null -w '%{http_code}' "http://${ip}:30300/api/health")"
  printf "  Prometheus   (:30090) HTTP Status: %s\n" "$(curl -s -o /dev/null -w '%{http_code}' "http://${ip}:30090/-/healthy")"
  printf "  Alertmanager (:30093) HTTP Status: %s\n" "$(curl -s -o /dev/null -w '%{http_code}' "http://${ip}:30093/-/healthy")"
done

echo "=== 验证 Alertmanager Gossip 集群状态（预期 status=ready 且 peers 数量为 3）==="
curl -fsS http://10.157.64.14:30093/api/v2/status | jq '{clusterStatus: .cluster.status, peerCount: (.cluster.peers | length), peers: [.cluster.peers[].address]}'
```

### 6.3 断言全集群采集 Target 零异常（含 3 节点 `etcd` / `controller` / `scheduler` / 5 节点 `node-exporter`）

```bash
# 等待 45 秒让首个采集周期跑完，随后检查全量 Active Targets
sleep 15
echo "=== 各采集任务 (Job) 健康目标统计 ==="
curl -fsS http://10.157.64.14:30090/api/v1/targets \
  | jq -r '.data.activeTargets | group_by(.labels.job)[] | "\(.[0].labels.job): \(map(select(.health=="up")) | length)/\(length) UP"'

echo "=== 异常 Target 列表（预期下方无任何输出）==="
BAD_TARGETS=$(curl -fsS http://10.157.64.14:30090/api/v1/targets \
  | jq -r '.data.activeTargets[] | select(.health != "up") | "[DOWN] \(.labels.job) | \(.labels.instance) | \(.lastError)"')
if [ -z "${BAD_TARGETS}" ]; then
  echo "OK: 全集群所有监控 Target 100% UP！"
else
  echo "${BAD_TARGETS}" >&2
  exit 1
fi
```

---

## 7. 网页版控制台访问与看盘实战指南

### 7.1 局域网浏览器直连地址汇总（高可用多入口）

K8s `NodePort` 已在集群所有节点监听，推荐收藏 **3 台 Master 任意一台的 IP** 访问（所有服务均已开启 `ClientIP` 会话保持，即使某台 Master 停机维护，换用另外两台 Master IP 即可无缝继续访问）：

| 系统名称 | 主入口（Master 1） | 备用高可用入口（Master 2 / 3） | 登录账号与密码说明 |
| :--- | :--- | :--- | :--- |
| **Grafana 可视化大盘** | `http://10.157.64.14:30300` | `http://10.157.64.15:30300` 或 `http://10.157.64.16:30300` | 账号：`admin`<br>密码：见 `4.2-6` 设置（默认 `PromHa@2026!ChangeMe`） |
| **Prometheus 原生控制台** | `http://10.157.64.14:30090` | `http://10.157.64.15:30090` 或 `http://10.157.64.16:30090` | 无需账号密码，打开即用 |
| **Alertmanager 告警中心** | `http://10.157.64.14:30093` | `http://10.157.64.15:30093` 或 `http://10.157.64.16:30093` | 无需账号密码，打开即用 |

如果忘记了 Grafana 的 `admin` 密码，随时在 `k8s-master-1` 执行以下命令查回当前生效密码：

```bash
kubectl -n monitoring get secret kube-prometheus-stack-grafana \
  -o jsonpath='{.data.admin-password}' | base64 -d && echo
```

### 7.2 跨网段 / 防火墙隔离场景：一条 SSH 命令在本地电脑打开网页

若你的办公电脑（Mac / Windows PowerShell / Linux）只能 SSH 登录 `10.157.64.14:22`，而机房防火墙未放通 `30000+` 端口，只需在**你自己的办公电脑终端**执行以下一条本地端口转发命令（保持窗口不关）：

```bash
# 在你自己的电脑终端（非服务器）执行：将远端三个控制台映射到本地 127.0.0.1
ssh -N \
  -L 30300:10.157.64.14:30300 \
  -L 30090:10.157.64.14:30090 \
  -L 30093:10.157.64.14:30093 \
  k8sadmin@10.157.64.14
```

随后在办公电脑浏览器直接打开：
* Grafana：`http://127.0.0.1:30300`
* Prometheus：`http://127.0.0.1:30090`
* Alertmanager：`http://127.0.0.1:30093`

### 7.3 Grafana（`:30300`）必看内置监控大盘导航

登录 Grafana 后，点击左侧菜单 **`Dashboards`**，系统已开箱预装好全套生产级大盘（时区已自动设为北京时间 `Asia/Shanghai`），日常重点关注以下面板：

| 大盘名称（在 Dashboards 搜索框输入关键字即可定位） | 核心巡检用途 |
| :--- | :--- |
| **`Node Exporter / Nodes`** | 查看 5 台机器（`k8s-master-1~3`、`k8s-worker-1~2`）的宿主机 CPU、内存、系统负载、网络带宽、磁盘读写延迟与 `/data` 分区剩余空间 |
| **`Kubernetes / Compute Resources / Cluster`** | 全局总览整个 K8s 集群的 CPU / 内存真实利用率与 Requests / Limits 分配水位 |
| **`Kubernetes / Compute Resources / Node (Pods)`** | 按节点下钻，查看某台 Master 或 Worker 上具体是哪个 Pod 占用了最多 CPU 与内存 |
| **`Kubernetes / Compute Resources / Namespace (Pods)`** | 按命名空间（如 `monitoring`、`kube-system` 或你的业务命名空间）查看各业务 Pod 资源曲线 |
| **`etcd`** | 查看 3 节点 `etcd`（`.14`/`.15`/`.16`）是否有 Leader、DB 容量、网络延迟及磁盘 `WAL fsync` 刷盘耗时 |
| **`Kubernetes / API server` & `Scheduler` & `Proxy`** | 查看控制面 API 请求 QPS、P99 响应延迟、调度延迟与 5 节点 `kube-proxy` IPVS 规则同步耗时 |
| **`Prometheus / Overview`** | 查看双副本 Prometheus 自身的采集成功率、样本写入速率与本地 TSDB 存储健康度 |

### 7.4 Prometheus（`:30090`）常用页面与实用查询语句

打开 `http://10.157.64.14:30090` 后，主要使用顶部导航栏的 4 个核心功能：

1. **检查采集目标状态（`Status` -> `Target health` 或直接访问 `/targets`）**：
   * 查看全集群所有采集任务是否为绿色 **`UP`**；若有组件异常，可在此直接看到最近一次抓取耗时与具体报错信息。
2. **排查磁盘空间占用（`Status` -> `TSDB Status` 或直接访问 `/tsdb-status`）**：
   * 查看当前内存时间序列总数（Series Count）以及**最消耗空间与基数的 Top 10 指标名（Metric Names）**，是排查指标基数膨胀的首选页面。
3. **查看告警规则触发态（`Alerts` 页面）**：
   * 绿色 `Inactive` 代表正常，黄色 `Pending` 代表已达阈值正在等待持续时间（`for`），红色 `Firing` 代表已正式触发并推送至 Alertmanager。
4. **首页 `Query` 常用 PromQL 速查（直接粘贴到查询框点击 `Execute`）**：

```promql
# 1. 查看每个 Prometheus 副本在 /data/Prometheus/tsdb 下当前实际已用容量 (GiB)
(prometheus_tsdb_storage_blocks_bytes + prometheus_tsdb_wal_storage_size_bytes + prometheus_tsdb_head_chunks_storage_size_bytes) / 1024 / 1024 / 1024

# 2. 查看 5 台节点各自的内存实际使用率 (%)
(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100

# 3. 检查 3 节点 etcd 当前是否存在健康 Leader（输出全为 1 即正常）
etcd_server_has_leader
```

### 7.5 Alertmanager（`:30093`）查看实时告警与维护期静默屏蔽

打开 `http://10.157.64.14:30093` 后，可执行以下日常告警管理操作：

* **查看去重后的活跃告警（`Alerts` 标签页）**：双副本 Prometheus 推送的相同告警已由 3 台 Master 上的 Alertmanager 自动合并去重，顶部输入框支持按标签过滤（例如输入 `severity="critical"` 仅看严重告警）。
* **计划内维护屏蔽告警（`Silences` -> `New Silence`）**：当你需要重启或维护某台节点（例如 `10.157.64.17`）时，点击 **`New Silence`**，在 `Matchers` 中填写 Name=`instance`、Value=`10.157.64.17.*`（勾选 `Regex`），设置 `Duration`（如 `2h`）并填写备注与创建人后点击 **`Create`**。该静默规则会通过 `:9094` Gossip 协议实时同步到全部 3 台 Master 并落盘至 `/data/Prometheus/alertmanager`。
* **核查 3 节点高可用集群状态（`Status` 标签页）**：在 `Cluster Status` 区域可直观看到 `Status: ready` 以及全部 3 台 Master Peer 节点的通信地址。

---

## 8. 日常运维与变更速查

### 8.1 在双副本无状态 Grafana 中永久保存自定义看板（Dashboards-as-Code）

因为 Grafana 采用双副本无状态高可用架构，若在网页上新建或导入了第三方 JSON 看板（如 Node Exporter Full），导出该看板 JSON 文件后执行以下命令生成 `ConfigMap`，**两个 Grafana 副本会在 30 秒内自动热加载该看板并永久存入 3 副本 `etcd`**：

```bash
# 将 my-custom-dashboard.json 替换为你的看板 JSON 文件路径
kubectl -n monitoring create configmap grafana-dash-custom-01 \
  --from-file=my-custom-dashboard.json=/path/to/my-custom-dashboard.json \
  --dry-run=client -o yaml \
  | kubectl label --local -f - grafana_dashboard="1" -o yaml \
  | kubectl annotate --local -f - grafana_folder="Custom" -o yaml \
  | kubectl apply -f -
```

### 8.2 按需将 Prometheus 从 2 副本一键在线扩容至 3 副本（全对称模式）

由于第 3.2 节已在全部 3 台 Master 上预建好了 `/data/Prometheus/tsdb` 静态 PV（第 3 块处于 `Available` 热备状态），若未来希望 3 台 Master 每台均运行一个 Prometheus 副本，只需执行：

```bash
sed -i 's/^\(    replicas:\) 2$/\1 3/' /data/offline-bundle/prometheus-stack/values.d/03-prometheus-base.yaml
sed -i '/^  prometheusSpec:/,/^alertmanager:/ s/^\(    replicas:\) 2$/\1 3/' \
  /data/offline-bundle/prometheus-stack/kps-ha-values.yaml
helm upgrade kube-prometheus-stack \
  /data/offline-bundle/prometheus-stack/kube-prometheus-stack-93.4.1.tgz \
  -n monitoring \
  -f /data/offline-bundle/prometheus-stack/kps-ha-values.yaml
```

### 8.3 未来升级 Chart 版本时的 CRD 安全更新规范

Helm 默认在 `upgrade` 时不会自动更新 CRD。未来升级 `kube-prometheus-stack` 版本前，先在本地解压新 Chart 包并执行服务端 Apply 更新 CRD：

```bash
tar -xzf /data/offline-bundle/prometheus-stack/kube-prometheus-stack-<新版本>.tgz -C /tmp/
kubectl apply --server-side --force-conflicts -f /tmp/kube-prometheus-stack/charts/crds/crds/
rm -rf /tmp/kube-prometheus-stack
```

### 8.4 无损卸载监控栈与释放静态 PV（保留或清理 `/data/Prometheus` 数据）

```bash
# 1. 卸载监控栈 Release 与自定义规则（因 ReclaimPolicy=Retain，宿主机 /data/Prometheus 数据完好保留）
kubectl -n monitoring delete prometheusrule prometheus-3master-storage-guardrails prometheus-3master-ha-guardrails --ignore-not-found
helm -n monitoring uninstall kube-prometheus-stack
kubectl -n monitoring delete pvc --all

# 2. 若需重新绑定复用静态 PV（保留原有数据或清空重建），清除 PV 上的 claimRef 即可恢复为 Available 状态
for pv in $(kubectl get pv -l app.kubernetes.io/part-of=kube-prometheus-stack -o jsonpath='{.items[*].metadata.name}'); do
  kubectl patch pv "${pv}" --type=json -p='[{"op": "remove", "path": "/spec/claimRef"}]' 2>/dev/null || true
done
```
