# Sealos K8s（3 Master + 2 Worker）生产集群巡检与验收测试报告

- **测试日期**：2026-11-25 00:28 ~ 00:37（UTC+8）
- **测试入口节点**：`k8s-master-1`（公网 SSH 映射端口 `8232`，内网 IP `10.157.64.14`，运维账号 `k8sadmin`）
- **集群版本栈**：Ubuntu `24.04.5 LTS`（Kernel `6.8.0-139-generic`）+ Sealos `v5.1.2` + Kubernetes `v1.31.11` + containerd `1.7.28` + Calico `v3.28.1` + Helm `kube-prometheus-stack-93.4.1`
- **总体结论**：**通过（PASS）——集群控制面、etcd 存储、Calico 网络、IPVS 代理、CoreDNS 解析、动态本地存储及跨节点服务通信全部正常，可直接投入业务使用。**

---

## 1. 测试总览与分层验收矩阵

本次验收采用 **「静态配置核查 → 控制面与中间件健康度探针 → 监控指标全集群扫描 → 真实业务全链路端到端实测（含自动清理）」** 四级递进测试法，共执行 **11 项专项测试**：

```mermaid
flowchart LR
  subgraph L1["第一层：宿主机与底座环境"]
    T1["1. 系统资源/Swap/磁盘/时钟同步"]
    T2["2. 运行时 containerd 与内网镜像源"]
  end

  subgraph L2["第二层：K8s 控制面与核心存储"]
    T3["3. 节点状态与污点角色"]
    T4["4. API Server Readyz 与 APIService"]
    T5["5. 全套 PKI 证书有效期"]
    T6["6. 3 节点 etcd Raft 一致性"]
  end

  subgraph L3["第三层：网络、存储与监控平台"]
    T7["7. Calico CNI 与 IPVS 转发"]
    T8["8. StorageClass 与静态/动态 PV"]
    T9["9. Prometheus 采集目标与 NodePort"]
  end

  subgraph L4["第四层：端到端业务实测"]
    T10["10. 跨节点调度 + PVC 读写 + DNS + Service 互通"]
    T11["11. 测试资源回收与零残留校验"]
  end

  L1 --> L2 --> L3 --> L4
```

| 序号 | 测试模块 | 测试对象 | 实测结果 | 关键结论摘要 |
| :---: | :--- | :--- | :---: | :--- |
| 01 | 宿主机基线与时钟同步 | 5 台节点 CPU / 内存 / 磁盘 / Swap / NTP | **通过** | 单机 96C / 376GiB，Swap 全关，根分区使用率 4%~9%，5 机时钟偏差 `0.000 ms` |
| 02 | 集群节点与角色污点 | `kubectl get/describe nodes` | **通过** | 5 节点全部 `Ready`，四项压力指标全 `False`，3 Master 带 `NoSchedule` 污点 |
| 03 | API Server 与聚合层 | `/readyz?verbose`、`apiservices` | **通过** | 34 项健康子探针全 `ok`；24 个已注册 `APIService` 全部 `Available=True` |
| 04 | 集群 PKI 证书生命周期 | `kubeadm certs check-expiration` | **通过** | 11 张组件证书与 3 张根 CA 剩余有效期均为 **99 年**（至 2126-10-31） |
| 05 | etcd 三节点高可用一致性 | `etcdctl endpoint status` | **通过** | 1 主（`.15`）2 从，`RAFT TERM=4`，`RAFT INDEX=174257` 三节点零延迟、零报错 |
| 06 | 容器网络与服务代理 | Calico `TigeraStatus`、`kube-proxy` | **通过** | `apiserver`/`calico`/`ippools` 全 `Available=True`；`kube-proxy` 启用 `ipvs` 模式 |
| 07 | 存储制备与持久化卷 | `StorageClass`、`PV`、`PVC` | **通过** | 默认 `local-path` 配置就绪；监控静态 PV 绑定正常（`.14` 保留 98Gi 热备卷符合设计） |
| 08 | 容器运行时与镜像网络 | `containerd`、`sealos.hub:5000`、公网 | **需留意** | 内网 `sealos.hub:5000` 正常，`SystemdCgroup=true`；直连公网 Docker Hub 超时 |
| 09 | 监控告警栈与外部端口 | Prometheus API、`30300`/`30090`/`30093` | **需留意** | 3 个 NodePort 全返回 `HTTP 200`；53 个采集目标中 50 个 `UP`，3 个 `kube-etcd` 缺证书误报 |
| 10 | 端到端全链路业务验证 | 跨节点 Pod + 动态 PVC + DNS + ClusterIP | **通过** | 6s 内拉起并绑定 PVC，读写文件、内外网 DNS 解析、跨 Worker 访问 Service 全通 |
| 11 | 资源自动回收校验 | Namespace 与动态 PV 销毁验证 | **通过** | 临时命名空间与动态 PV/宿主机目录自动销毁，集群恢复测试前纯净状态 |

---

## 2. 分项测试详情：怎么测、实测数据、怎么看结果

以下每一节均提供 **测试命令（可直接复现）**、**本次实测关键输出** 以及 **结果判读标准**，方便后续日常巡检复用。

---

### 测试 01：宿主机基线、磁盘水位与全集群时钟同步检查

#### 1. 怎么测（测试方法与命令）
在主节点检查内核、CPU、内存、Swap 状态及本地挂载盘，并通过 Prometheus 汇总采集全集群 5 台节点的磁盘剩余空间与内核 NTP 时钟同步状态：

```bash
# 1) 检查单机系统版本、硬件规格、内存/Swap 与磁盘占用
uname -a
lscpu | grep -E "Model name|^CPU\(s\):"
free -h
swapon --show
df -hT -x tmpfs -x devtmpfs -x overlay

# 2) 通过 Prometheus API 一次性查看全集群 5 台节点的 NTP 同步状态与时钟偏移
curl -s 'http://10.96.1.156:9090/api/v1/query?query=node_timex_sync_status'
curl -s 'http://10.96.1.156:9090/api/v1/query?query=node_timex_offset_seconds'
```

#### 2. 本次实测输出摘要
- **硬件与内存**：`Intel(R) Xeon(R) Gold 6248R CPU @ 3.00GHz`（96 逻辑核），内存总量 `376Gi`（可用 `365Gi`），`Swap: 0B`（`swapon --show` 无输出）。
- **全集群根分区剩余容量**：
  - `10.157.64.14` (`k8s-master-1`)：`722.8 GiB` 可用 / `786.4 GiB` 总量
  - `10.157.64.15` (`k8s-master-2`)：`814.6 GiB` 可用 / `875.9 GiB` 总量
  - `10.157.64.16` (`k8s-master-3`)：`357.8 GiB` 可用 / `392.7 GiB` 总量
  - `10.157.64.17` (`k8s-worker-1`)：`724.2 GiB` 可用 / `786.4 GiB` 总量
  - `10.157.64.18` (`k8s-worker-2`)：`359.6 GiB` 可用 / `392.7 GiB` 总量
- **全集群 NTP 时钟同步**：`10.157.64.14 ~ .18` 共 5 台节点全部为 `sync=1, offset=0.000 ms`。

#### 3. 怎么看结果（判读标准）
- **`Swap` 必须为 `0B`**（`swapon --show` 为空）：若未关闭 Swap，kubelet 可能在内存波动时异常驱逐或拒绝启动（除非显式开启 NodeSwap 特性）。
- **磁盘剩余比例**：K8s 默认在根分区或镜像分区可用空间低于 `15%`（使用率 `>85%`）时触发 `DiskPressure` 并开始驱逐 Pod；当前各节点使用率仅 `4%~9%`，极其充裕。
- **时钟同步指标**：`node_timex_sync_status` 为 `1` 代表 Chrony/NTP 已锁定同步（`0` 代表失步）；`offset` 绝对值应小于 `50 ms`（超过数百毫秒会导致 etcd 选举抖动、TLS 证书校验或 Prometheus 查询时间戳错位）。

---

### 测试 02：K8s 节点状态、角色污点与压力条件检查

#### 1. 怎么测（测试方法与命令）
```bash
# 查看所有节点状态、版本、内网 IP 与容器运行时
kubectl get nodes -o wide

# 查看各节点容量、污点（Taints）与是否禁止调度（Unschedulable）
kubectl get nodes -o custom-columns='NAME:.metadata.name,CPU:.status.capacity.cpu,MEM:.status.capacity.memory,PODS:.status.capacity.pods,TAINTS:.spec.taints[*].key,SCHED:.spec.unschedulable'

# 检查所有节点的五大健康条件（Conditions）
kubectl describe nodes | grep -E "Name:|Taints:|NetworkUnavailable|MemoryPressure|DiskPressure|PIDPressure|Ready "
```

#### 2. 本次实测输出摘要
```text
NAME           STATUS   ROLES           AGE     VERSION    INTERNAL-IP    CONTAINER-RUNTIME
k8s-master-1   Ready    control-plane   13h     v1.31.11   10.157.64.14   containerd://1.7.28
k8s-master-2   Ready    control-plane   12h     v1.31.11   10.157.64.15   containerd://1.7.28
k8s-master-3   Ready    control-plane   12h     v1.31.11   10.157.64.16   containerd://1.7.28
k8s-worker-1   Ready    <none>          7h46m   v1.31.11   10.157.64.17   containerd://1.7.28
k8s-worker-2   Ready    <none>          12h     v1.31.11   10.157.64.18   containerd://1.7.28
```
全部 5 台节点的 `Conditions` 均为：`NetworkUnavailable=False`、`MemoryPressure=False`、`DiskPressure=False`、`PIDPressure=False`、`Ready=True`。

#### 3. 怎么看结果（判读标准）
- **`STATUS` 列**：必须全部为 `Ready`。若出现 `NotReady`，说明该节点 `kubelet` 停止心跳或 CNI 网络插件未就绪；若出现 `Ready,SchedulingDisabled`，说明节点被执行过 `kubectl cordon` 维护隔离。
- **五大 `Conditions` 判读口诀**（**四 False 一 True**）：
  - `NetworkUnavailable`、`MemoryPressure`、`DiskPressure`、`PIDPressure` 这四项负面压力指标**必须全部为 `False`**；任一项变为 `True` 都意味着节点出现网络故障或资源耗尽。
  - 唯独 `Ready` 一项**必须为 `True`**。
- **污点隔离核对**：3 台 Master 带有 `node-role.kubernetes.io/control-plane:NoSchedule`，确保普通业务 Pod 只会调度到 `k8s-worker-1` 与 `k8s-worker-2`，保护控制面不被业务负载冲垮。

---

### 测试 03：API Server 深度就绪探针与 APIService 聚合层检查

#### 1. 怎么测（测试方法与命令）
```bash
# 1) 调用 API Server 原生 verbose 就绪端点，逐项检查内部控制器与 etcd 连接
kubectl get --raw='/readyz?verbose'

# 2) 检查所有注册的 APIService 扩展接口是否可用（排查 Webhook/聚合 API 阻塞）
kubectl get apiservices

# 3) 检查全集群所有 Pod 是否全部 Running 且容器全部就绪
kubectl get pods -A -o wide
```

#### 2. 本次实测输出摘要
- `/readyz?verbose` 输出 `[+]ping ok`、`[+]etcd ok`、`[+]etcd-readiness ok`、`[+]informer-sync ok` 等全部 34 项均为 `ok`，末尾显示 `readyz check passed`。
- `kubectl get apiservices` 共 24 项（含 `v3.projectcalico.org`、`v1.monitoring.coreos.com`），`AVAILABLE` 列**全部为 `True`**。
- `kubectl get pods -A` 共 53 个系统与监控 Pod，全部为 `Running` 且 `READY` 比例均为满额（`1/1`、`2/2`、`3/3`），无任何 `Pending`、`CrashLoopBackOff`、`Error` 或 `ImagePullBackOff`。

#### 3. 怎么看结果（判读标准）
- **`/readyz?verbose`**：最后一行必须为 `readyz check passed`。如果某一项显示 `[-]`（如 `[-]etcd failed`），即可直接定位到具体的内部子模块故障。
- **`kubectl get apiservices`**：`AVAILABLE` 列必须全为 `True`。一旦存在 `False (MissingEndpoints)` 等失效扩展 API，会导致 `kubectl delete ns` 卡死在 `Terminating` 状态无法删除。
- **Pod `READY` 列**：不能只看 `STATUS` 为 `Running`，还必须看 `READY` 分子分母相等（例如 `2/2` 而非 `1/2`）；若分子小于分母，代表容器虽然进程未退出，但 `ReadinessProbe` 健康检查未通过，流量不会被转发进去。

---

### 测试 04：集群全套 PKI 证书有效期检查

#### 1. 怎么测（测试方法与命令）
```bash
sudo kubeadm certs check-expiration
```

#### 2. 本次实测输出摘要
```text
CERTIFICATE                EXPIRES                  RESIDUAL TIME   CERTIFICATE AUTHORITY
admin.conf                 Oct 31, 2126 03:23 UTC   99y             ca
apiserver                  Oct 31, 2126 03:23 UTC   99y             ca
apiserver-etcd-client      Oct 31, 2126 03:23 UTC   99y             etcd-ca
...（共 11 项叶子证书与 ca / etcd-ca / front-proxy-ca 3 项根证书全部为 99y）
```

#### 3. 怎么看结果（判读标准）
- 重点查看 **`RESIDUAL TIME`（剩余时间）** 列：原生 `kubeadm` 默认签发 `1y`（1 年）证书，到期未续签会导致整个集群 API 瞬间拒绝访问；Sealos 已在内核侧签发 **99 年有效期证书**，后续长期运维无证书过期停机风险。

---

### 测试 05：3 节点 etcd 高可用集群与 Raft 状态检查

#### 1. 怎么测（测试方法与命令）
进入 `etcd-k8s-master-1` 容器，携带双向 TLS 证书同时查询全部 3 台 Master 的 `2379` 端点状态表格：

```bash
sudo ETCDCTL_API=3 kubectl exec -n kube-system etcd-k8s-master-1 -- etcdctl \
  --endpoints=https://10.157.64.14:2379,https://10.157.64.15:2379,https://10.157.64.16:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  endpoint status -w table
```

#### 2. 本次实测输出摘要
```text
+---------------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
|         ENDPOINT          |        ID        | VERSION | DB SIZE | IS LEADER | IS LEARNER | RAFT TERM | RAFT INDEX | RAFT APPLIED INDEX | ERRORS |
+---------------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
| https://10.157.64.14:2379 | 142db19710657f39 |  3.5.15 |   31 MB |     false |      false |         4 |     174257 |             174257 |        |
| https://10.157.64.15:2379 | b0a89804995bc914 |  3.5.15 |   33 MB |      true |      false |         4 |     174257 |             174257 |        |
| https://10.157.64.16:2379 | 1a96b4b122fe9a8a |  3.5.15 |   33 MB |     false |      false |         4 |     174257 |             174257 |        |
+---------------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
```

#### 3. 怎么看结果（判读标准）
- **节点数与选主（`IS LEADER`）**：3 行全部返回，且有且仅有 **1 个 `true`**（当前为 `.15`）、2 个 `false`；`IS LEARNER` 必须全为 `false`。
- **任期与日志同步（`RAFT TERM` & `RAFT INDEX` & `RAFT APPLIED INDEX`）**：
  - 三节点的 `RAFT TERM` 必须完全相同；若不断快速增长，说明网络抖动或磁盘过慢导致频繁重选主。
  - 三节点的 `RAFT INDEX` 与 `RAFT APPLIED INDEX` 应当相等或仅差个位数；若某节点大幅落后，说明该节点存在严重磁盘 I/O 或网络瓶颈。
- **数据库体积（`DB SIZE`）与告警（`ERRORS`）**：`DB SIZE` 默认上限通常为 `2 GB`~`8 GB`，当前仅 `33 MB` 非常健康；`ERRORS` 列**必须为空**（如出现 `NOSPACE` 等告警集群将进入只读保护模式）。

---

### 测试 06：Calico 网络插件与 `kube-proxy` IPVS 模式检查

#### 1. 怎么测（测试方法与命令）
```bash
# 1) 检查 Tigera Operator 管理的三大网络子系统综合状态
kubectl get tigerastatus

# 2) 检查 Calico IPPool 网段与跨主机隧道封装模式
kubectl get ippools -o yaml | grep -E "cidr:|ipipMode:|vxlanMode:|natOutgoing:|blockSize:"

# 3) 检查 kube-proxy 负载均衡模式与 IPVS 排除地址
kubectl get cm kube-proxy -n kube-system -o yaml | grep -E "mode:|clusterCIDR:|excludeCIDRs:" -A 1
```

#### 2. 本次实测输出摘要
```text
NAME        AVAILABLE   PROGRESSING   DEGRADED   SINCE
apiserver   True        False         False      9h
calico      True        False         False      7h48m
ippools     True        False         False      13h
```
- IPPool 配置：`cidr: 100.64.0.0/10`，`blockSize: 26`，`ipipMode: Always`，`natOutgoing: true`。
- `kube-proxy` 配置：`mode: ipvs`，`excludeCIDRs: 10.103.97.2/32`（保护 Sealos `lvscare` 控制面虚拟 IP 不被 kube-proxy 清理）。

#### 3. 怎么看结果（判读标准）
- **`tigerastatus` 三列黄金标准**：每一行都必须是 **`AVAILABLE=True`、`PROGRESSING=False`、`DEGRADED=False`**。若 `DEGRADED=True`，说明某台节点的 `calico-node` BGP/隧道握手失败或与 `typha` 断连。
- **`natOutgoing: true`**：确保 Pod 访问集群外部网络时会自动进行 SNAT 源地址转换，否则容器无法访问宿主机以外的网络。
- **`excludeCIDRs: 10.103.97.2/32`**：在 Sealos + IPVS 架构下**必不可少**；若缺失该配置，`kube-proxy` 会定期清空 Worker 节点上指向 3 台 Master API Server 的 `10.103.97.2:6443` 转发规则导致 Worker 失联。

---

### 测试 07：存储类（StorageClass）与静态/动态持久化卷检查

#### 1. 怎么测（测试方法与命令）
```bash
# 查看集群所有 StorageClass、PV 与 PVC 绑定状态
kubectl get sc,pv,pvc -A -o wide

# 查看默认动态本地存储 local-path 的宿主机落盘目录与辅助镜像配置
kubectl get cm local-path-config -n local-path-storage -o yaml
```

#### 2. 本次实测输出摘要
- 默认存储类：`local-path (default)`（制备器 `rancher.io/local-path`，绑定模式 `WaitForFirstConsumer`，落盘路径 `/data/local-path-provisioner`，辅助 Pod 镜像已指向内网 `sealos.hub:5000/library/busybox:1.36`）。
- 监控专用静态 PV：3 个 `pv-alertmanager-master-1~3`（各 `2Gi`）全部 `Bound`；`pv-prometheus-tsdb-master-2` 与 `master-3`（各 `98Gi`）已 `Bound`，`pv-prometheus-tsdb-master-1`（`98Gi`）状态为 `Available`。

#### 3. 怎么看结果（判读标准）
- **默认标记 `(default)`**：有且仅有一个 `StorageClass` 带 `(default)`，这样业务声明 PVC 不写 `storageClassName` 时也能自动分配存储。
- **`WaitForFirstConsumer`（延迟绑定）**：正常现象——新建 PVC 时若还没有挂载它的 Pod，PVC 会显示 `Pending` 并等待首个消费它的 Pod 调度落定后，才在对应节点创建目录并变为 `Bound`（避免存储建在 A 节点而 Pod 被调度到 B 节点的死锁）。
- **关于 `pv-prometheus-tsdb-master-1` 处于 `Available`**：对照《高可用 Prometheus Stack 部署手册》，Prometheus 部署为 2 副本（落在 `master-2` 与 `master-3`），`master-1` 上的 `98Gi` PV 是预置的热备静态卷，属于**正常设计状态**。
- **`helperPod` 镜像源**：`local-path` 在创建/销毁目录时会临时拉起 `helper-pod`；此处已正确指向内网 `sealos.hub:5000/library/busybox:1.36`，即使完全断网也能正常创建和销毁 PVC。

---

### 测试 08：容器运行时、内网镜像仓库与外部网络连通性检查

#### 1. 怎么测（测试方法与命令）
```bash
# 1) 检查 containerd Cgroup 驱动、Sandbox 镜像与私有仓库配置
grep -E "sandbox_image|config_path|SystemdCgroup" /etc/containerd/config.toml
find /etc/containerd/certs.d -type f -exec head -n 50 {} +

# 2) 检查本机已缓存镜像列表
sudo crictl images

# 3) 测试宿主机访问公网网页与公网 Docker Hub 镜像仓库连通性
curl -sI -m 5 -o /dev/null -w "Internet (baidu.com): HTTP %{http_code}\n" https://www.baidu.com
curl -sI -m 5 -o /dev/null -w "DockerHub (registry-1.docker.io): HTTP %{http_code}\n" https://registry-1.docker.io/v2/
```

#### 2. 本次实测输出摘要
- `SystemdCgroup = true`（与 kubelet 保持一致），`sandbox_image = "sealos.hub:5000/pause:3.10"`。
- `/etc/containerd/certs.d/` 下已配置 `sealos.hub:5000`（`http://sealos.hub:5000`）。
- `Internet (baidu.com): HTTP 200`；`DockerHub (registry-1.docker.io): HTTP 000`（连接超时）。

#### 3. 怎么看结果（判读标准）
- **`SystemdCgroup = true`**：Ubuntu 24.04 采用 cgroup v2，`containerd` 必须开启 `SystemdCgroup = true`，否则高负载下会出现 kubelet 与容器运行时统计不一致甚至节点驱逐异常。
- **公网镜像拉取判读**：若 `DockerHub` 返回 `HTTP 401` 代表网络可达（正常鉴权挑战），返回 `HTTP 000` 代表网络阻断或超时。因此**部署新业务时，不能直接拉取无前缀的 Docker Hub 公网镜像**，应将业务镜像导入推送至 `sealos.hub:5000` 或配置国内/企业镜像加速源。

---

### 测试 09：Prometheus 采集目标、活跃告警与 NodePort 端口检查

#### 1. 怎么测（测试方法与命令）
```bash
# 1) 测试三大监控控制台 NodePort 可达性（注意使用节点内网 IP 而非 127.0.0.1）
curl -s -m 5 -o /dev/null -w "Grafana (30300): HTTP %{http_code}\n" http://10.157.64.14:30300/api/health
curl -s -m 5 -o /dev/null -w "Prometheus (30090): HTTP %{http_code}\n" http://10.157.64.14:30090/-/healthy
curl -s -m 5 -o /dev/null -w "Alertmanager (30093): HTTP %{http_code}\n" http://10.157.64.14:30093/-/healthy

# 2) 查询 Prometheus 中所有非 UP（采集失败）的目标与当前触发告警
python3 -c '
import json, urllib.request
t = json.loads(urllib.request.urlopen("http://10.96.1.156:9090/api/v1/targets").read())
down = [x for x in t["data"]["activeTargets"] if x["health"] != "up"]
print(f"Total: {len(t[\"data\"][\"activeTargets\"])}, Down: {len(down)}")
for d in down: print("DOWN:", d["labels"].get("job"), d["scrapeUrl"], d["lastError"])
'
```

#### 2. 本次实测输出摘要
- **NodePort 状态**：Grafana (`10.157.64.14:30300`)、Prometheus (`:30090`)、Alertmanager (`:30093`) 全部返回 **`HTTP 200`**。
- **Prometheus Targets**：总计 **53 个活跃采集目标，50 个 `UP`**（包括 `apiserver`、`kubelet`、`coredns`、`kube-controller-manager`、`kube-scheduler`、`kube-proxy`、`node-exporter`、`kube-state-metrics` 全部正常），仅 **3 个 `kube-etcd` 目标 `DOWN`**：
  - 报错原因：`Get "https://10.157.64.14:2379/metrics": tls: failed to verify certificate: x509: certificate signed by unknown authority`（触发了 `TargetDown` / `etcdInsufficientMembers` 告警）。
  - 另有 `node-exporter` 的 `CPUThrottlingHigh`（`severity=info` 提示级告警）。

#### 3. 怎么看结果（判读标准）
- **为什么测 NodePort 不能 `curl 127.0.0.1:30300`**：在 `kube-proxy` **IPVS 模式**下，NodePort 虚拟服务绑定在宿主机物理网卡 IP（`10.157.64.x`）与 `kube-ipvs0` 接口上，默认不绑定 `127.0.0.1` 回环口。访问或建立 SSH 隧道时必须指向 `10.157.64.14`（或 `.15` / `.16`），返回 `HTTP 200` 即代表正常。
- **如何区分真故障与监控配置误报**：当 Prometheus 报 `etcdInsufficientMembers` 时，先看 `/api/v1/targets` 的 `lastError`。若报 `connection refused` 是真宕机；此处报 `x509: certificate signed by unknown authority` 且 **测试 05** 中 `etcdctl` 实测三节点完全健康，即可确认属于 **Prometheus 未挂载 etcd CA/客户端证书导致的采集鉴权失败（误报）**。

---

### 测试 10 & 11：端到端业务全链路实测与无痕清理验证

为了验证集群“不仅看着正常，而且真正跑业务也完全可用”，我们在独立临时命名空间 `k8s-healthcheck-tmp` 中执行了一次涵盖 **跨节点调度 + 动态 PVC 挂载读写 + CoreDNS 内外网解析 + 跨节点 Service 通信 + 自动销毁回收** 的闭环实测。

#### 1. 怎么测（测试方法与复现脚本）
```bash
NS="k8s-healthcheck-tmp"
kubectl create ns "$NS"

# 部署：1 个动态 PVC + Worker-2 上的服务端 Pod/Service + Worker-1 上挂载 PVC 的客户端 Pod
cat <<'EOF' | kubectl -n "$NS" apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: test-pvc
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 64Mi
---
apiVersion: v1
kind: Pod
metadata:
  name: echo-server
  labels:
    app: echo-server
spec:
  nodeName: k8s-worker-2
  containers:
  - name: server
    image: sealos.hub:5000/library/busybox:1.36
    imagePullPolicy: IfNotPresent
    command: ["sh", "-c", "mkdir -p /www && echo 'HELLO_FROM_WORKER2' > /www/index.html && httpd -f -p 8080 -h /www"]
---
apiVersion: v1
kind: Service
metadata:
  name: echo-svc
spec:
  selector:
    app: echo-server
  ports:
  - port: 8080
    targetPort: 8080
---
apiVersion: v1
kind: Pod
metadata:
  name: client-pvc-test
spec:
  nodeSelector:
    kubernetes.io/hostname: k8s-worker-1
  containers:
  - name: client
    image: sealos.hub:5000/library/busybox:1.36
    imagePullPolicy: IfNotPresent
    command: ["sh", "-c", "echo 'PVC_WRITE_OK' > /mnt/data/probe.txt && sleep 300"]
    volumeMounts:
    - name: data
      mountPath: /mnt/data
  volumes:
  - name: data
    persistentVolumeClaim:
      claimName: test-pvc
EOF

# 等待双节点 Pod 就绪并执行四项实测断言
kubectl -n "$NS" wait --for=condition=Ready pod/echo-server pod/client-pvc-test --timeout=30s
kubectl -n "$NS" get pods,pvc -o wide

# 断言 1：验证动态本地存储卷写入与读取
kubectl -n "$NS" exec client-pvc-test -- cat /mnt/data/probe.txt

# 断言 2：验证 CoreDNS 解析集群内部域名与外部公网域名
kubectl -n "$NS" exec client-pvc-test -- nslookup kubernetes.default.svc.cluster.local
kubectl -n "$NS" exec client-pvc-test -- nslookup echo-svc.${NS}.svc.cluster.local
kubectl -n "$NS" exec client-pvc-test -- nslookup www.baidu.com

# 断言 3：验证 Worker-1 Pod -> IPVS ClusterIP -> Calico IPIP 隧道 -> Worker-2 Pod 跨机通信
kubectl -n "$NS" exec client-pvc-test -- wget -qO- -T 5 http://echo-svc.${NS}.svc.cluster.local:8080/index.html

# 断言 4：清理临时命名空间并确认 PV 零残留
kubectl delete ns "$NS" --wait=true
kubectl get pv | grep "$NS" || echo "Clean!"
```

#### 2. 本次实测输出摘要
1. **调度与存储绑定耗时**：仅 **6 秒**，`client-pvc-test`（落点 `k8s-worker-1`，IP `100.64.83.67`）与 `echo-server`（落点 `k8s-worker-2`，IP `100.117.34.135`）均进入 `1/1 Running`；`test-pvc` 自动生成 `pvc-dbc812b4-8c4d-4df1-aa07-afe4c864a6f1` 并进入 `Bound`。
2. **PVC 读写输出**：准确输出 `PVC_WRITE_OK`。
3. **DNS 解析输出**：通过 `10.96.0.10:53`（CoreDNS）成功解析 `kubernetes.default.svc.cluster.local` -> `10.96.0.1`、`echo-svc.k8s-healthcheck-tmp.svc.cluster.local` -> `10.96.3.14`，以及公网 `www.baidu.com` -> `36.152.44.132 / 36.152.44.93`。
4. **跨节点服务调用输出**：从 `k8s-worker-1` 访问 `echo-svc` 成功返回 `HELLO_FROM_WORKER2`。
5. **销毁回收验证**：执行删除后，`kubectl get ns k8s-healthcheck-tmp` 返回 `NotFound`，临时 PV 已被 `local-path` 自动清除，集群零测试残留。

#### 3. 怎么看结果（判读标准）
- 这组测试是一条完整的**业务黄金链路**：只要这四步断言全部返回预期文本且正常销毁，即可 100% 证明 **Scheduler 调度器 + Kubelet + Containerd + Local-Path 存储插件 + CoreDNS + Kube-Proxy (IPVS) + Calico 跨机 IPIP 隧道** 全部协同工作正常。
- 若第 3 步失败而第 1 步成功：查 CoreDNS Pod 与宿主机 `/etc/resolv.conf`；
- 若第 4 步超时而 Pod 同节点能通、跨节点不通：查宿主机防火墙是否拦截了 **IPIP 协议（IP Protocol 4）** 或网卡 MTU 配置。

---

## 3. 发现项说明与后续可选优化建议

1. **业务镜像分发方式（必读）**
   - 集群采用内网私有仓库 `sealos.hub:5000` 架构，公网 Docker Hub 不可直连。上线业务应用时，请将镜像推送至 `sealos.hub:5000/<项目>/<镜像>:<标签>` 并在 Deployment YAML 中引用该地址（或在 5 台节点 `/etc/containerd/certs.d/` 下统一配置可用的镜像源）。
2. **修复 Prometheus 中 `kube-etcd` 的证书校验告警（建议优化）**
   - 在 `k8s-master-1` 将 `/etc/kubernetes/pki/etcd/{ca.crt,healthcheck-client.crt,healthcheck-client.key}` 创建为 `monitoring` 命名空间下的 Secret（如 `etcd-client-cert`），并在 `kube-prometheus-stack` 的 Helm values 中配置 `prometheus.prometheusSpec.secrets: ["etcd-client-cert"]` 及 `kubeEtcd.serviceMonitor` 的 `caFile`/`certFile`/`keyFile`，即可让 3 个 `kube-etcd` 目标转为 `UP` 并消除告警。
3. **按需补充 `metrics-server` 与网关层（APISIX / Ingress）**
   - 当前未安装 `metrics-server`（执行 `kubectl top nodes/pods` 会提示 `Metrics API not available`，不影响 Grafana 查看监控）。若业务需要使用 `kubectl top` 或基于 CPU/内存的 `HorizontalPodAutoscaler (HPA)`，可补充部署 `metrics-server`。
   - 当前集群内尚未部署 Ingress / API 网关（`kubectl get ingressclass` 为空），如需统一七层域名接入，可按同目录《APISIX 3-Master 高可用部署运维手册》继续交付网关层。
