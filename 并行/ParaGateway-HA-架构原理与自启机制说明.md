# ParaGateway 高可用集群 · 架构原理与自启机制深度说明

> **文档定位**：面向内部运维（SRE）与研发团队的交接与架构参考文档。全文基于项目实际部署套件（`paragateway-ha-deploy-kit/`）逐行代码核验编写，覆盖现网生产拓扑的真实 IP、端口与脚本路径，同时标注跨新环境复用时的参数替换项，并附带代码级潜藏风险审计。
>
> **配套文档**：日常操作、启停重启、备份恢复与一步一步故障排查，请参阅 [ParaGateway-HA-运维与故障排查手册.md](ParaGateway-HA-运维与故障排查手册.md)。

> [!IMPORTANT]
> **全集群红线原则**
> 1. **K8s 控制面隔离红线**：`10.157.64.14`（`k8s-master-1`）承载 Sealos Kubernetes 控制面，其 K8s 自带 etcd 占用 `:2379 / :2380`。**任何时候严禁触碰 K8s 进程、kubelet、`/etc/kubernetes` 及 `:2379/:2380` 端口**。ParaGateway 自建仲裁 etcd 独立运行在隔离 Docker 引擎（`host-docker.service`）的 `etcd-ha-ha3` 容器中，严格使用 `:12379 / :12380`。
> 2. **防旧库复活红线**：升级为 Patroni HA 后，`/opt/paragateway-ha/docker-compose.yml` 中仍保留旧单机 `postgres` 服务定义（供极端回退使用）。任何手工 `docker compose` 操作**必须显式指定服务名**（`redis haproxy api web`），严禁裸敲 `docker compose up -d` 拉起旧 `paragateway-postgres` 抢占 `5432` 端口。

---

## 一、整体架构设计与全链路零单点拓扑

### 1.1 高可用架构与端口全景图

![ParaGateway 全链路零单点高可用架构与端口拓扑图](diagrams/01-ha-architecture.jpg)

ParaGateway（ModelApiDispatchCenter）生产高可用集群采用 **「双机全栈网关 + 三节点独立 etcd 仲裁 + Keepalived 浮动 VIP」** 架构，消除了从流量入口、应用层、缓存层到关系型数据库及仲裁层的全部单点故障（Zero-SPOF）：

- **接入层（L3/L4 浮动 VIP）**：Keepalived 在网关节点 1（`.17`，`MASTER 100`）与网关节点 2（`.18`，`BACKUP 90`）之间通过 VRRP 维护浮动 VIP `10.157.64.240/24`（绑定网卡 `bond0:vip`），通过穿透探活脚本 `check_web.sh` 感知业务真实健康状态并在 3~6 秒内完成 VIP 漂移。
- **代理与路由层（双机对称 HAProxy）**：`.17` 与 `.18` 两台节点均运行 `paragateway-haproxy`，同时承担三项路由职责：
  1. `:8080` 对外 Web/大模型网关反向代理（负载均衡两节点 `:8000` 并提供 Blazor Server 会话粘滞）；
  2. `:5433` 对内 PostgreSQL 主库动态代理（仅转发给当前 Patroni `:8008/master` 返回 `200` 的唯一 Leader）；
  3. `:6380` 对内 Redis 主库动态代理（仅转发给当前 `INFO replication` 返回 `role:master` 的唯一主节点）。
- **无状态/半状态应用层（双活 Web + API）**：两台网关节点各自运行完整的 `paragateway-web`（Blazor Server + YARP 网关，`:8000`）和 `paragateway-api`（核心业务 API，`:5000`），两台节点的 API 均连接**本机 HAProxy 的 `:5433` 与 `:6380`**，由本机 HAProxy 自动透明路由到当前数据库主库与 Redis 主库。
- **数据层（Patroni PG18 + Redis 7 主从同步）**：
  - PostgreSQL 18 由 `paragateway-patroni` 托管，通过三节点独立 etcd 争抢分布式租约锁，自动完成 Leader 选举、物理流复制（Streaming Replication）、故障转移（Failover）与旧主 `pg_rewind` 归队；
  - Redis 7 采用 **「冷启动默认互为从库 + 宿主机守护进程跟随 Patroni Leader 锁动态提主」** 机制（`patroni-redis-sync.service`），严格保证任意时刻全集群最多只有一个 Redis Master。
- **仲裁层（3 节点独立 etcd）**：在 `.17`（`ha1`）、`.18`（`ha2`）与 `.14`（`ha3`）上组成 3 副本 Raft 集群（`:12379 / :12380`），容忍任意 1 台物理机宕机仍保持多数派（2/3）正常仲裁，从根本上杜绝双节点脑裂。

### 1.2 节点角色、现网坐标与新环境替换映射

| 节点角色 | 现网内网 IP / 标识 | 跳板与部署占位符（新环境替换） | 承载的 ParaGateway 组件 | 特殊约束 / 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **跳板机 / 管理机** | `10.157.64.14` (`k8s-master-1`)<br>公网入口 `211.143.159.218:8232` | `<JUMP_HOST>`<br>`<SSH_USER>`（现网 `nd`） | `/home/nd/ha-ctl.sh`<br>`/home/nd/stop-all-paragateway.sh`<br>`/home/nd/backup-paragateway.sh`<br>`/home/nd/paragateway-ha-20261124/`<br>`/home/nd/upgrade/`、`/home/nd/license.lic` | 已配置免密 SSH 到三节点且具备免密 `sudo -n`；部署每日 `02:30` 自动热备 crontab |
| **网关节点 1** | `10.157.64.17` (`ha1`) | `<NODE1_IP>` | `host-docker.service`、`keepalived (MASTER 100)`、`patroni-redis-sync`、`etcd-ha-ha1`、`paragateway-patroni`、`paragateway-redis`、`paragateway-haproxy`、`paragateway-api`、`paragateway-web` | 初始部署主库节点；保留停机态旧 `paragateway-postgres` 供回退 |
| **网关节点 2** | `10.157.64.18` (`ha2`) | `<NODE2_IP>` | `host-docker.service`、`keepalived (BACKUP 90)`、`patroni-redis-sync`、`etcd-ha-ha2`、`paragateway-patroni`、`paragateway-redis`、`paragateway-haproxy`、`paragateway-api`、`paragateway-web` | 初始部署从库节点；与 `.17` 架构完全对称 |
| **etcd 仲裁节点** | `10.157.64.14` (`ha3`) | `<ETCD3_IP>` | `host-docker.service`、`etcd-ha-ha3`（无 Docker 环境下自动降级为 `etcd-paragateway.service`） | 与跳板机同机；**严禁触碰本机 Sealos K8s `:2379/:2380`** |
| **对外浮动 VIP** | `10.157.64.240/24` (`bond0:vip`) | `<VIP_IP>` / `<NIC_NAME>` | 统一入口 `http://10.157.64.240:8080` | 由 Keepalived VRRP (`virtual_router_id 51`) 在 `.17` / `.18` 间自动漂移 |

### 1.3 全链路端口、网络模式与通信矩阵

理解容器的 **Docker 网络模式差异** 对排障至关重要：本集群混用了 **`--network host`**（基础设施仲裁与数据库）与 **`bridge: paragateway`**（代理与业务应用）两种模式。

| 端口 | 所属组件 / 容器 | 容器网络模式 | 宿主机监听地址 | 通信方向与用途说明 |
| :--- | :--- | :--- | :--- | :--- |
| `8080` | `paragateway-haproxy` | `bridge (paragateway)` | `0.0.0.0:8080 -> 8080` | 对外 Web 与大模型 API 统一入口；经 VIP `.240:8080` 访问 |
| `8000` | `paragateway-web` | `bridge (paragateway)` | `0.0.0.0:8000 -> 8000` | Blazor Server 前端 + YARP 反向代理（将 `/v1`、`/api` 转发给同网桥内 `http://api:5000/`） |
| `5000` | `paragateway-api` | `bridge (paragateway)` | `0.0.0.0:5000 -> 5000` | .NET 后端核心业务 API；暴露 `/health` 供本地诊断与基础态 watchdog 探测 |
| `5433` | `paragateway-haproxy` | `bridge (paragateway)` | `0.0.0.0:5433 -> 5433` | **PostgreSQL 主库代理端口**；本机 API 通过 `<本机IP>:5433` 连接，HAProxy 经 `:8008/master` 仅路由到唯一 Leader |
| `5432` | `paragateway-patroni` | **`host`** | `0.0.0.0:5432` | PostgreSQL 18 底层数据与物理流复制端口（旧 `paragateway-postgres` 必须停机避让此端口） |
| `8008` | `paragateway-patroni` | **`host`** | `0.0.0.0:8008` | Patroni REST API：`/master`（Leader 返回 `200`，Replica 返回 `503`）、`/replica`、`/cluster`、`/patroni` |
| `6380` | `paragateway-haproxy` | `bridge (paragateway)` | `0.0.0.0:6380 -> 6380` | **Redis 主库代理端口**；本机 API 通过 `<本机IP>:6380` 连接，HAProxy 经 `INFO replication` 仅路由到 `role:master` |
| `6379` | `paragateway-redis` | `bridge (paragateway)` | `0.0.0.0:6379 -> 6379` | Redis 7 实例底层数据与主从同步端口 |
| `8404` | `paragateway-haproxy` | `bridge (paragateway)` | `127.0.0.1:8404 -> 8404` | HAProxy 本机监控统计页面与 CSV 接口（`http://127.0.0.1:8404/;csv`），仅限宿主机本机访问 |
| `12379` | `etcd-ha-ha1/2/3` | **`host`** | `0.0.0.0:12379` | ParaGateway 专属 3 节点 etcd 客户端通信端口（Patroni DCS 读写与 `etcdctl` 查询） |
| `12380` | `etcd-ha-ha1/2/3` | **`host`** | `0.0.0.0:12380` | ParaGateway 专属 3 节点 etcd Raft 节点间（Peer）选举与日志复制端口 |
| `VRRP (IP 112)` | `keepalived` | 宿主机原生 | `bond0` | 两网关节点间组播心跳（`advert_int 1s`、`virtual_router_id 51`） |

### 1.4 完整业务请求与读写数据流

以一次用户通过浏览器登录或发起大模型 `/v1/chat/completions` 请求为例，全链路流转路径如下：

1. **接入层**：客户端访问 `http://10.157.64.240:8080`（或通过本地 SSH 隧道 `ssh -CN -p 8232 -L 8080:10.157.64.240:8080 nd@211.143.159.218` 访问 `http://127.0.0.1:8080`）。数据包命中当前持有 `bond0:vip` 的网关节点（正常为 `.17`）。
2. **入口负载均衡层**：该节点的 `paragateway-haproxy`（监听 `:8080`）接收 HTTP 请求，写入 `X-Real-IP` / `X-Forwarded-Proto`，依据 `balance source`（源 IP 哈希）与 `SRVSERVERID` Cookie 将请求粘滞路由到 `node1`（`10.157.64.17:8000`）或 `node2`（`10.157.64.18:8000`）。
3. **Web 与 YARP 网关层**：目标节点的 `paragateway-web`（`:8000`）处理 Blazor Server 页面渲染与 SignalR 长连接；对于 `/api/*` 与 `/v1/*` 流量，通过内置 YARP 经 Docker 内网 `paragateway` 桥接网络转发至**同节点**的 `http://api:5000/`。
4. **API 业务与动态主库路由层**：
   - `paragateway-api` 容器内的环境变量被 `configure-ha-node.py` 注入为：
     - `ConnectionStrings__DefaultConnection`: `Host=<本机IP>;Port=5433;Database=model_dispatch_center;...`
     - `ConnectionStrings__Redis`: `<本机IP>:6380,password=...,abortConnect=false,connectTimeout=1500,syncTimeout=1500`
   - **为什么填 `<本机IP>` 而不是 `127.0.0.1` 或 VIP？**
     - 不能用 `127.0.0.1`：因为 `api` 运行在独立 `bridge` 网络命名空间里，其 `127.0.0.1` 是容器自身而非宿主机或 HAProxy；
     - 不走 VIP `.240`：避免内部数据库流量在单机故障或跨节点时绕行 VIP，同时避免节点 2 的 API 在 VIP 漂移瞬间因跨机链路抖动而受牵连；
     - 走 `<本机IP>:5433` 与 `<本机IP>:6380`：经宿主机端口映射到**本机 `paragateway-haproxy`**，本机 HAProxy 再根据实时健康检查把 SQL 读写转发给当前唯一的 Patroni Leader（`.17:5432` 或 `.18:5432`），把缓存读写转发给当前唯一的 Redis Master（`.17:6379` 或 `.18:6379`）。
5. **数据持久化与异步复制层**：PostgreSQL 18 主库提交事务后通过物理流复制（WAL Streaming）实时同步到从库；Redis 主库同步数据至从库并持久化到各自宿主机 `/opt/paragateway-ha/data/redis`（AOF）。

### 1.5 关键持久化数据与配置目录分布

| 节点 | 宿主机路径 | 权限/属主关键点 | 存储内容与丢失影响 |
| :--- | :--- | :--- | :--- |
| `.17` / `.18` | `/opt/paragateway-ha/data/postgres/18/docker` | `uid/gid 999:999`（与 `PG_VERSION` 一致） | PostgreSQL 18 全部业务库表（`model_dispatch_center`）、用户、渠道、计费、审计日志；**最高优先级保护数据** |
| `.17` / `.18` | `/opt/paragateway-ha/data/redis` | Redis 容器挂载 `/data` | Redis 7 AOF 持久化文件（`--appendonly yes`） |
| `.17` / `.18` | `/opt/paragateway-ha/data/web-keys` | `999:999` | ASP.NET Core DataProtection 登录态加密密钥；清空会导致已登录用户 Cookie 全部失效 |
| `.17` / `.18` | `/opt/paragateway-ha/.env` | `600`（严禁外泄） | 两节点共享的 `PG_PASSWORD`、`REPLICATION_PASSWORD`、`REDIS_PASSWORD`、`JWT_KEY`、`PUBLIC_BASE_URL` |
| `.17` / `.18` | `/opt/paragateway-ha/conf/` | `haproxy/`、`patroni/`、`postgresql/`、`app/license.lic`、`redis-ha-sync.sh` | 各组件核心运行时配置与许可证文件 |
| `.17` / `.18` | `/opt/paragateway-ha/.installed`、`.ha-upgraded`、`upgrade-backup-*` | 标记与备份目录 | 记录部署/升级元数据，供 `upgrade.sh` 与 `rollback.sh` 读取恢复 |
| `.17` / `.18` / `.14` | `/data/pga-ha/etcd-ha{1,2,3}` | etcd 专属数据卷（需可用空间 `> 10GB`） | 3 节点 etcd Raft WAL 与 Patroni 集群元数据（`/db/paragateway/`） |
| `.14`（跳板机） | `/home/nd/backups/paragateway/` | `700`（归档文件 `600`） | 每日 `02:30` 在线热备产物：`paragateway-db-*.dump`（`pg_dump -Fc`）与 `paragateway-conf-keys-*.tar.gz` |

---

## 二、架构演进：基础双机部署态 → 生产全链路 HA 升级态

理解本项目的核心前提，是分清仓库中**两套脚本的承接关系**：新集群交付必须先运行第一阶段基础离线包 `paragateway-ha-20261124/deploy.sh`，再在其上运行第二阶段原地升级包 `upgrade/upgrade.sh`。

![架构演进对比：基础双机部署态 vs 生产全链路零单点 HA 态](diagrams/05-base-vs-ha-evolution.jpg)

### 2.1 两代架构逐层对比

| 维度 | 阶段一：基础双机部署态（`paragateway-ha-20261124/deploy.sh`） | 阶段二：生产全链路 HA 态（`upgrade/upgrade.sh` + Keepalived + `host-docker`） |
| :--- | :--- | :--- |
| **对外流量入口** | 单节点 `HAProxy :8080`（默认在节点 1，主库切换时迁至新主，**入口 IP 会变**） | Keepalived 浮动 VIP `10.157.64.240:8080` + 双机对称 `HAProxy`，故障 **3~6s** 漂移，**入口地址永不变** |
| **应用健康探活** | HAProxy 仅探 `GET /`（Web 在 API 死后仍返回 200），被迫依赖宿主机 `paragateway-watchdog.service` 每 10s 查 `:5000/health`，连续 3 次失败后停 Web | HAProxy 与 Keepalived 均改为端到端穿透探针 `GET /api/system-settings/branding`（直穿 Web → YARP → API → DB/Redis），**停用并禁用 `paragateway-watchdog.service`** |
| **PostgreSQL 18 托管** | Compose 直跑 `paragateway-postgres` 主从异步复制；API 连接串写死节点 1 主库（节点 1 填 `postgres`，节点 2 填 `NODE1_IP`） | 停用旧 `paragateway-postgres`（保留容器供回退），改由 `paragateway-patroni` 原地接管原数据卷；API 连接串改指**本机 IP `:5433`** |
| **Redis 7 角色管理** | 静态配置：节点 1 为 Master，节点 2 启动参数写死 `--replicaof NODE1_IP 6379` | 双节点均默认 `--replicaof <对端IP> 6379 --replica-read-only yes`，由 `patroni-redis-sync.service` 每 2s 跟随 Patroni Leader 锁动态升降主从，API 连**本机 IP `:6380`** |
| **脑裂仲裁机制** | **无仲裁**；`failover.sh` 仅能检测对端 `5432` 是否可达，无法识别网络分区 | **3 节点独立 etcd Raft 集群**（`.17/.18/.14 :12379/:12380`），严格多数派选主 |
| **主库故障切换与回切** | 需人工确认旧主隔离后执行 `CONFIRM_FAILOVER=... ./failover.sh`；旧主修复后必须人工停库并跑 `rejoin-as-standby.sh` **清空本机数据重新 `pg_basebackup`** | **全自动**：Leader 租约超时（≤ 30s）后从库自动升主；旧主开机后自动经 `pg_rewind` 增量对齐为 `Replica (streaming)` |
| **PG 性能参数** | 按 8G 内存保守静态配置（`shared_buffers=1GB`、`wal_keep_size=512MB`） | 生产大内存调优（`shared_buffers=10GB`、`effective_cache_size=40GB`、`wal_keep_size=10GB`、`max_slot_wal_keep_size=20GB`） |

### 2.2 基础部署阶段（`deploy.sh`）的关键机制

1. **双节点应用为何都必须连主库**：`paragateway-api` 启动时执行 EF Core 数据库迁移（`MigrateAsync`）和种子数据写入（`Seed`），若连接只读从库会直接启动失败。因此基础部署时，节点 1 先完成 API 启动和首次迁移（最长等待 300s），避免双副本并发执行 DDL 冲突，随后才拉起节点 2 的应用指向节点 1 主库。
2. **PostgreSQL 初始化与物理复制建立**：
   - 节点 1 首次初始化数据卷时，官方镜像执行 `conf/postgresql/init/00-init.sh`（源自 `ha/postgres/master.init.sh`），创建 `replicator` 复制角色；脚本接着创建物理复制槽 `standby_node2`。
   - 节点 2 在数据目录为空时，以 `--user 999:999` 运行临时 `postgres:18` 容器执行 `pg_basebackup -Fp -Xs -P -R -S standby_node2 -c fast`，自动生成 `standby.signal` 与 `postgresql.auto.conf`（内含 `primary_conninfo` 和 `primary_slot_name`）。
3. **节点互信 SSH 密钥（`lib/trust.sh` + `lib/node-install-key.sh`）**：
   - `deploy.sh` 动态生成一把集群专用 Ed25519 密钥（注释 `paragateway-ha-cluster`），私钥存入两节点的 `~/.ssh/paragateway-ha`（600），公钥写入两节点的 `authorized_keys` 并预置 `known_hosts`。
   - **原始目的**：基础态下故障节点执行 `rejoin-as-standby.sh` 第 7 步时，需自动通过 SSH 将恢复后的双后端 `haproxy.cfg` 推送到对端 LB 节点并重建 HAProxy。
   - **安全边界**：由于部署用户拥有免密 sudo，两节点间互信意味着任一节点被攻破等同于双机失陷。在已升级为全链路 HA 态后，不再使用 `rejoin-as-standby.sh`，详见第六章风险审计。
4. **基础态看门狗（`paragateway-watchdog.service`）与防误杀保护**：
   - `watchdog.sh` 仅在存在开关文件 `/opt/paragateway-ha/.watchdog-enabled` 时才工作（防止一台尚未完成回切的旧主库被拉回负载池）。
   - 仅当 `Web 正在运行` 且本机 `127.0.0.1:5000/health` 连续 3 次（30s）失败时才停 Web，并记录 `STOPPED_BY_ME=1`；待 API 连续 2 次（20s）恢复健康后，仅重新拉起**由自己停掉的** Web。

### 2.3 原地无损升级阶段（`upgrade.sh` 9 步内部逻辑）

`upgrade/upgrade.sh` 被设计为**幂等、原地零搬迁数据卷、支持条件不满足暂停等待**的原地升级引擎：

| 步骤 | 核心动作与底层细节 |
| :--- | :--- |
| **Step 0：前置清理与暂停等待** | ① 自动调用 `fix_host_docker_race` 修复三节点 `host-docker.service` 与 `containerd.service` 的开机竞态；<br>② `pre_clean` 清理上轮失败可能残留的 Patroni/etcd 容器，重新拉起旧 `paragateway-postgres` 并探测主从角色；若发现双机均只读（上轮失败残留 `standby.signal`），自动删除节点 1（或 `--original-master` 指定节点）的 `standby.signal` 并重启恢复可写主库；<br>③ 注册 14 项环境检查（SSH/sudo/Docker/磁盘 `>10G`/`.installed`/端口 `12379,12380,8008,5432`），在默认 `PF_WAIT=1` 模式下若条件未齐则每 30 秒复查一次直至环境就绪。 |
| **Step 1：备份与证据留档** | 首次升级时保存不可变原始快照 `.orig-pre-ha`（`docker-compose.yml`、`haproxy.cfg`、`postgresql.auto.conf`），并将当前配置、`.env`、`.installed` 备份至 `/opt/paragateway-ha/upgrade-backup-<ID>/`；抓取升级前 `docker ps` 留档。 |
| **Step 2：镜像分发与双模适配** | 将 `patroni-pg18-20261127.tar.gz` 与 `etcd-3.5.12.tar.gz` 推送至节点 1/2 并 `docker load`。对第三仲裁节点（`.14`）自动探测：若有 Docker 则 `docker load`；**若无 Docker 但有 `systemctl`**，脚本直接解压 `etcd-3.5.12.tar.gz` 各层文件系统提取出 `etcd`/`etcdctl` 二进制装至 `/usr/local/bin/`。 |
| **Step 3：拉起 3 节点 etcd** | 在 `.17/.18/.14` 启动 `etcd-ha-ha1/2/3`（或 `.14` 走 `etcd-paragateway.service`），监听 `12379/12380`，开启 `--auto-compaction-retention=1`，清理残留 `/db/paragateway/` 元数据并校验 `etcdctl endpoint health --cluster`。 |
| **Step 4：探明卷外 PG 配置** | 停库前查询原容器 `SHOW config_file` 与 `SHOW hba_file`（基础部署时它们位于卷外 `/etc/postgresql/`），记录需迁入数据目录的文件清单。 |
| **Step 5：停旧 watchdog 与旧 PG** | 停止并禁用两节点的 `paragateway-watchdog.service`；并行 `docker stop -t 30 paragateway-postgres`（**仅停不删**，保留容器供回退，数据卷原封不动）。 |
| **Step 6 & 7：原地接管启动 Patroni** | 渲染 `patroni.yml`（从 `.env` 读密码经环境变量传入 Python，不暴露在命令行）；将原 `postgresql.conf`/`pg_hba.conf` 迁入 `data/postgres/18/docker/` 并剥离卷外路径项与旧 `primary_conninfo`/`primary_slot_name`，按 `PG_VERSION` 属主修正 `chown`；**严格按「先旧主、后旧备」顺序**以 `--network host --shm-size=2g` 启动 `paragateway-patroni`。旧主通过 `method: do_nothing` 原地接管数据目录成为 `Leader`，旧备自动注册并开始流复制。 |
| **Step 8：全栈重构（`configure-ha-node.py`）** | 对 `.17` 与 `.18` 逐台执行 Python 配置改写：<br>① 自动解析 `/etc/keepalived/keepalived.conf` 提取 VIP（`10.157.64.240`），更新 `.env` 中 `PUBLIC_BASE_URL`（原文件备份为 `.env.orig-pre-vip`）；<br>② 生成 `/opt/paragateway-ha/conf/redis-ha-sync.sh` 并启用 `patroni-redis-sync.service`；<br>③ 改写 `haproxy.cfg`：将探针改为 `/api/system-settings/branding`、`inter 2s fall 2 rise 2 slowstart 10s`，追加 `pg-primary (:5433)` 与 `redis-primary (:6380)`；<br>④ 改写 `docker-compose.yml`：双节点 Redis 改为默认 `--replicaof <对端IP> 6379`、API 数据库/Redis 连接串改为 `<本机IP>:5433` 与 `<本机IP>:6380`、移除 `api.depends_on.postgres`、为节点 2 补齐 `haproxy` 服务定义、注入 `REDIS_PASSWORD` 及 `6380/5433` 端口映射；<br>⑤ 同步写入 `/etc/keepalived/scripts/check_web.sh` 并将节点 2 的 `priority 70` 自动修正为 `90`，重启 Keepalived。 |
| **Step 9：端到端验收与打标** | 校验双节点本地 `:5433` 均可写（`pg_is_in_recovery=f`）、本地 `:6380` 返回 `PONG`、VIP `:8080/api/system-settings/branding` 返回 `200`；在节点 1 写入 `/opt/paragateway-ha/.ha-upgraded`。 |

### 2.4 一键回退机制（`rollback.sh`）原理解析

由于 Patroni 全程直接读写原有宿主机数据卷 `/opt/paragateway-ha/data/postgres/18/docker`，且升级时保留了 `.orig-pre-ha` 不可变快照，`rollback.sh` 可以实现**零数据丢失回退**：
1. 停用并移除 `patroni-redis-sync.service`，停删 `paragateway-patroni` 与三节点 `etcd-ha-*`（同时兼容清理 `.14` 上的 `etcd-paragateway.service`），但保留 `/data/pga-ha` 数据目录以备重升。
2. 用 `.orig-pre-ha` 恢复两节点的 `docker-compose.yml`、`.env`（`.env.orig-pre-vip`）与 `haproxy.cfg`，重建 HAProxy。
3. 先主后备拉起原 `paragateway-postgres`：原主清掉 `standby.signal` 并重建 `standby_node2` 复制槽；原备恢复 `postgresql.auto.conf.orig-pre-ha` 并 `touch standby.signal` 恢复流复制。
4. 拉起全部原始 compose 服务，校验库查询、`api /health` 与 LB 访问，最后将 `.ha-upgraded` 重命名为 `.ha-upgraded.rolledback-<ID>`。

> [!WARNING]
> **回退后的已知脚本缺口**：检查 `upgrade/rollback.sh` 源码发现，虽然 `.ha-upgraded` 记录了原看门狗单元名且 `lib/common.sh` 提供了 `start_watchdog()`，但 `rollback.sh` 并未在收尾阶段调用它。若未来执行过回退，需人工在两台节点补跑 `sudo systemctl enable --now paragateway-watchdog` 恢复基础态看门狗保护。

---

## 三、核心高可用组件深度原理与参数调优依据

### 3.1 Keepalived 浮动 VIP 与端到端穿透探活

#### 工作机制
- **VRRP 选举**：`.17` 为 `state MASTER`（`priority 100`），`.18` 为 `state BACKUP`（`priority 90`），同属 `virtual_router_id 51`，每秒发送一次 VRRP 通告（`advert_int 1`），共享口令 `auth_pass 1111`。
- **动态权重降级**：`vrrp_script check_web` 每 **3 秒**执行一次 `/etc/keepalived/scripts/check_web.sh`（超时 `2s`，`fall 2`，`rise 2`，`weight -30`）。
  - 正常时：`.17` 有效优先级 = `100`，`.18` 有效优先级 = `90`，VIP `10.157.64.240/24` 挂载在 `.17` 的 `bond0:vip`。
  - `.17` 业务故障时：连续 2 次检测失败（约 **3~6 秒**）触发降权，`.17` 优先级变为 `100 - 30 = 70 < 90`，`.18` 立即接管 VIP。
  - `.17` 整机宕机时：`.18` 在约 **3 个 `advert_int`（~3 秒）**内未收到 Master 通告，直接升为 MASTER 接管 VIP。

#### 穿透探活脚本 `check_web.sh` 设计巧思
```bash
c1=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 0.5 --max-time 0.8 http://127.0.0.1:8080/api/system-settings/branding)
[ "$c1" = "200" ] || exit 1
c2=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 0.5 --max-time 0.8 http://127.0.0.1:8000/api/system-settings/branding)
[ "$c2" = "200" ] || exit 1
exit 0
```
- **为何同时检测 `:8080` 和 `:8000`？**
  - 检测 `:8080`：验证本机 `paragateway-haproxy` 存活且外部转发链路畅通；
  - 检测 `:8000`：验证本机 `paragateway-web → YARP → 本机 paragateway-api → DB/Redis` 全链路畅通。若只检测 `:8080`，当本机 Web/API 已挂但本机 HAProxy 把探测转发给了对端健康的 Web 时，`:8080` 仍会返回 `200`，导致 VIP 停留在半残节点上造成无谓跨机转发；双检同时成立才视为本机完全健康。
- **为何选用 `/api/system-settings/branding`？**
  - 该接口无需登录鉴权，却必须经过 `Web (Blazor/YARP) → API → PostgreSQL/Redis` 读取站点品牌配置才能返回 `200`，属于天然的**全链路穿透探针**，因此直接替代了基础态中 `GET / + watchdog` 的两段式探测方案。

### 3.2 双机 HAProxy 四端口路由与大模型长连接参数

| 配置段落 / 参数 | 现网取值 | 底层设计原因与工程依据 |
| :--- | :--- | :--- |
| `timeout client / server / tunnel` | `30m` | ① Blazor Server 使用 SignalR 长连接维持电路，可能长时间静默；② 大模型流式输出（SSE）上游总超时可达 20 分钟，默认秒级/分钟级超时会直接掐断对话。 |
| `balance source` + `cookie SRVSERVERID insert indirect nocache` | 双重会话粘滞 | Blazor Server 的 UI 电路状态存放在 Web 进程内存中，同一浏览器必须持续命中同一 Web 节点。源 IP 哈希兜底 API/非浏览器客户端，`SRVSERVERID` Cookie 解决 NAT/公司统一出口下多用户同源 IP 粘滞问题。 |
| `http-check send meth GET uri /api/system-settings/branding ver HTTP/1.1 hdr Host localhost` | 显式带 `Host` 头 | HAProxy 默认 `httpchk` 发送不带 `Host` 的 HTTP/1.0 请求；ASP.NET Core / Blazor 在构造 `BaseUri` 时缺 `Host` 头会直接抛出 `UriFormatException` 返回 `500`，导致后端被误判 `DOWN`。 |
| `default-server inter 2s fall 2 rise 2 slowstart 10s` | 快速摘除与缓启动 | 后端故障约 4 秒摘除、恢复约 4 秒回池，`slowstart 10s` 防止刚启动预热中的 .NET 进程被瞬间满载打垮。 |
| `listen pg-primary` (`:5433`) | `mode tcp` + `option httpchk GET /master` 查 `port 8008` | Patroni REST API 严格保证只有持有 etcd Leader 锁的唯一节点 `/master` 返回 `200`，从库返回 `503`。HAProxy 每 2 秒探测（`fall 3 rise 2`），自动将应用读写引流至真主库。 |
| `listen redis-primary` (`:6380`) | `mode tcp` + `tcp-check` 发 `AUTH` & `INFO replication` 匹配 `role:master` | 利用环境变量 `${REDIS_PASSWORD}` 认证后解析主从角色，确保 `:6380` 永远只指向当前 Redis Master，防止应用连到 `replica-read-only` 节点报 `READONLY` 写入错误。 |
| `listen stats` (`*:8404`) | 容器内 `*:8404` + 宿主机 `127.0.0.1:8404` | Docker 端口转发会把流量送到容器 `eth0` 而非容器回环口，故配置里必须 `bind *:8404`；安全隔离由 Compose 宿主机绑定 `127.0.0.1:8404:8404` 保证。 |

### 3.3 Patroni + PostgreSQL 18 自动选主与参数调优依据表

配置文件位于 `/opt/paragateway-ha/conf/patroni/patroni.yml`（源自 `upgrade/ha-patroni/patroni.yml.template`），容器通过 `--network host`、`--shm-size=2g` 运行。

| 参数 | 配置值 | 原理解析与调优依据 |
| :--- | :--- | :--- |
| `scope` / `namespace` | `paragateway` / `/db/` | Patroni 在 etcd 中的键前缀为 `/db/paragateway/`，记录 `leader`、`config`、`members/ha1`、`members/ha2`、`initialize`、`optime/tl`。 |
| `ttl` / `loop_wait` / `retry_timeout` | `30` / `5` / `10`（秒） | Leader 每 `5s` 向 etcd 续租一次；若连续续租失败超过 `retry_timeout=10s` 或总租约过期 `ttl=30s`，旧主主动降级只读，备库在 etcd 锁释放后竞争成为新 Leader。决定了故障转移时间窗口约为 **15~30 秒**。 |
| `maximum_lag_on_failover` | `1048576`（1 MB） | **数据一致性保护闸门**：主库宕机时，仅当备库尚未接收的 WAL 延迟 ≤ 1MB 时才允许自动升主；若延迟超过 1MB，Patroni 拒绝自动切换以防丢失过多未同步事务（此时需运维评估后手动处理）。 |
| `use_pg_rewind` | `true` | **旧主无损自愈核心**：主备切换后新主时间线（Timeline, `TL`）递增；当旧主恢复启动时，Patroni 自动以 `rewind`（`paragateway` 超级用户）运行 `pg_rewind`，仅回滚旧主分叉后未同步的少量数据块，无需全量 `pg_basebackup` 即可快速作为 `Replica` 归队。 |
| `use_slots` + `max_slot_wal_keep_size` | `true` + `20GB` | Patroni 为每个备库维护物理复制槽保证 WAL 不断链；但若备库长期宕机，无限保留 WAL 会把主库磁盘写满导致全库宕机。设置 **`max_slot_wal_keep_size: 20GB`** 为主库磁盘设置硬保护上限，超出后主动废弃槽位保主库（备库归队时再行重做）。 |
| `wal_keep_size` / `max_wal_size` / `min_wal_size` | `10GB` / `8GB` / `1GB` | 充裕的 WAL 保留空间配合 `checkpoint_timeout: 15min` 与 `checkpoint_completion_target: 0.9`，大幅平滑大并发审计/计费写入时的 I/O 尖峰，同时减少备库短时重启后丢 WAL 的概率。 |
| `shared_buffers` / `effective_cache_size` | `10GB` / `40GB` | 面向大内存生产机（64GB+ 物理内存）调优：`shared_buffers` 缓存热点数据页，`effective_cache_size` 指导查询优化器评估 OS Page Cache 命中率；搭配 `maintenance_work_mem: 1GB`、`work_mem: 32MB`、`max_connections: 200`。 |
| 容器 `--shm-size=2g` 与 `shared_buffers=10GB` 的关系 | 合法但需关注并行查询 | PostgreSQL 18 默认 `shared_memory_type = mmap` 使用匿名映射内存（**不占用 `/dev/shm`**），因此 `shared_buffers=10GB` 可以在 `--shm-size=2g` 容器中正常运行；但动态共享内存（`dynamic_shared_memory_type = posix`，用于并行查询工作进程）会使用 `/dev/shm`，重度并发分析查询需留意 `/dev/shm` 使用率。 |
| `hot_standby` / `hot_standby_feedback` | `'on'` / `'on'` | 允许从库只读查询并向主库反馈正在进行的事务快照，防止主库 VACUUM 提前清理引发从库查询冲突中止。 |
| `pg_hba`（Patroni 托管） | `local trust` + `scram-sha-256` | Patroni 每次启动按模板重写 `pg_hba.conf`，强制外部业务与 `replicator` 复制连接走 `scram-sha-256` 认证，本机 Unix Socket (`local`) 免密供 `docker exec psql` 运维命令使用。 |

### 3.4 三节点独立 etcd 仲裁集群与 Sealos K8s 隔离

- **为何必须 3 节点？** Raft 共识算法要求存活节点数满足严格多数派 $\lfloor N/2 \rfloor + 1$。2 节点集群多数派是 2，挂掉任意 1 台即丧失仲裁能力；3 节点集群多数派是 2，挂掉任意 1 台（无论是主库机、备库机还是仲裁机 `.14`）都能正常维持选主与续租。
- **独立端口与实例隔离**：
  - 客户端口 `12379`、Peer 端口 `12380`，集群令牌 `--initial-cluster-token=paragateway-ha-3n`，数据目录 `/data/pga-ha/etcd-ha{1,2,3}`，完全避开 `.14` 上 Sealos K8s 控制面占用的 `2379/2380`。
- **自动压缩防爆仓（`--auto-compaction-retention=1`）**：
  - Patroni 每 5 秒刷新一次租约键值，会产生持续的 MVCC 历史版本。若不开启自动压缩，etcd 默认 2GB 后端配额最终会被打满并触发 `NOSPACE` 告警导致整个集群变为只读、Patroni 无法续租。设置为 `1` 表示每小时自动压缩历史版本，从根源消除配额耗尽风险。
- **第三节点双部署形态**：
  - 当 `.14` 具备 Docker（现网运行 `host-docker.service`）时，以容器 `etcd-ha-ha3`（`--restart unless-stopped --network host`）运行；
  - 若未来移植到无 Docker 的纯仲裁机，`upgrade.sh` 自动解压镜像包提取 `etcd` 二进制安装至 `/usr/local/bin/etcd`，并生成 `etcd-paragateway.service`（`Restart=always`）实现同等自启能力。

### 3.5 Redis 7 主从与 `patroni-redis-sync.service` 防脑裂原理

Redis 官方本身不带分布式强一致锁（Sentinel 需要额外再维护一套 3 节点仲裁进程）。本架构巧妙地**复用 Patroni 已经争抢到的 etcd Leader 锁**作为 Redis 的唯一主从权威源（Single Source of Truth）：

1. **冷启动“双从”防脑裂设计**：
   `configure-ha-node.py` 将 `.17` 与 `.18` 两台节点 `docker-compose.yml` 中的 `redis` 启动命令统一改写为：
   ```text
   redis-server --appendonly yes --requirepass ${REDIS_PASSWORD} --masterauth ${REDIS_PASSWORD} --replica-read-only yes --replicaof <对端IP> 6379
   ```
   这样无论哪台机器重启，Redis 刚启动时永远处于只读从库态，绝不会在旧主复活瞬间出现“双 Master 各自接受写入”的脑裂。
2. **每 2 秒状态机对齐（`/opt/paragateway-ha/conf/redis-ha-sync.sh`）**：
   宿主机 `patroni-redis-sync.service` 无限循环每 2 秒执行一次检测：
   - 查询本机 Patroni：`curl http://127.0.0.1:8008/master`；
   - 查询本机 Redis：`INFO replication` 获取 `role` 与 `master_host`；
   - **若 HTTP 返回 `200`（本机是 Patroni Leader）**：若当前 Redis `role != master`，立即执行 `REPLICAOF NO ONE` 提升为 Master（写 syslog `logger -t patroni-redis-sync`）；
   - **若 HTTP 非 `200`（本机是 Replica 或 Patroni 未就绪）**：若当前 `role != slave` 或 `master_host != <对端IP>`，立即执行 `REPLICAOF <对端IP> 6379` 降级为从库。
3. **关键边界效应（必须知晓）**：
   因为 Redis 角色完全跟随 Patroni Leader，一旦 **3 节点 etcd 丧失多数派（≥2 个 etcd 宕机）**，两台节点的 Patroni `:8008/master` 都会返回 `503`；此时两台节点的 `patroni-redis-sync` 会同时把各自 Redis 设为 `REPLICAOF 对端`，进入 **“双从死锁”** 状态，HAProxy `:6380` 会全部标红 `DOWN`。一旦恢复 etcd 多数派选出 Patroni Leader，Redis 将在 **2 秒内自动解锁自愈**。

### 3.6 `host-docker.service` 与 Sealos K8s 混部隔离原理

现网三台服务器均与 Sealos Kubernetes 集群混部，K8s 底层使用宿主机 `containerd.service`（`/run/containerd/containerd.sock`）。ParaGateway 通过独立的 `/opt/host-docker/bin/dockerd` 运行容器，其 `host-docker.service` 做了三项关键设计：

1. **共享宿主机 containerd（防双运行时冲突与重启竞态）**：
   ```ini
   After=network-online.target containerd.service
   Wants=network-online.target containerd.service
   ExecStart=/opt/host-docker/bin/dockerd --containerd=/run/containerd/containerd.sock
   ```
   强制等待 K8s 的 `containerd.service` 就绪并复用其 socket。Docker 使用独立的 `moby` namespace，K8s 使用 `k8s.io` namespace，两者在同一 containerd 进程下逻辑完全隔离、互不干扰，同时避免了 `dockerd` 私自拉起第二套 containerd 导致的资源抢占和状态失联。
2. **`DOCKER-USER` iptables 放行规则（保 K8s 网络生死线）**：
   ```ini
   ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT'
   ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT'
   ```
   Docker 引擎启动后默认将宿主机 iptables `FORWARD` 链策略改为 `DROP`，极易截断 Sealos K8s Pod 网段（`100.64.0.0/10` CGNAT 保留段）的跨节点转发流量。这两条 `ExecStartPost` 规则在每次 Docker 启动后把 `100.64.0.0/10` 的源/目的放行规则插到 `DOCKER-USER` 链最顶部，彻底保护 K8s 集群通信不受影响。
3. **独立存储根目录与日志防爆盘（`host-docker/daemon.json`）**：
   `"data-root": "/data/docker"` 将镜像与容器可写层放在独立数据盘，并全局配置 `json-file` 日志轮转上限（`max-size: 100m`, `max-file: 3`；同时 compose 内单容器进一步限制为 `50m x 5`），防止容器 stdout 日志无限增长打爆磁盘。

---

## 四、宿主机开机自启全链路机制深度拆解

本节完整回答核心问题：**当服务器意外断电重启、或执行 `reboot` 后，所有服务究竟是由谁、按什么顺序、以什么条件自动拉起并恢复业务服务的？**

![ParaGateway 宿主机开机全链路服务自启机制与依赖图](diagrams/02-boot-autostart-chain.jpg)

### 4.1 全集群自启总控清单（按节点与托管层分类）

| 节点 | 服务 / 容器名称 | 自启托管方式 | 自启策略与配置文件位置 | 现网状态 | 关键依赖与说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `.17` / `.18` / `.14` | `containerd.service` | `systemd` | 系统默认启用；Socket `/run/containerd/containerd.sock` | **Enabled** | Sealos K8s 与 `host-docker` 共同的底层容器运行时 |
| `.17` / `.18` / `.14` | `host-docker.service` | `systemd` | `WantedBy=multi-user.target`<br>`Restart=always` (`RestartSec=2`)<br>`/etc/systemd/system/host-docker.service` | **Enabled** | `After=network-online.target containerd.service`；启动后自动补插 `DOCKER-USER` iptables 规则，随后拉起全部 `unless-stopped` 容器 |
| `.17` / `.18` | `etcd-ha-ha1` / `etcd-ha-ha2` | Docker 引擎 | `--restart unless-stopped` (`--network host`) | **自启** | `upgrade.sh` 通过 `docker run` 直接创建（不在 compose 中） |
| `.14` | `etcd-ha-ha3`（或 `etcd-paragateway.service`） | Docker 引擎（或 `systemd`） | `--restart unless-stopped`（无 Docker 时走 `/etc/systemd/system/etcd-paragateway.service`，`Restart=always`） | **自启** | 独立于 K8s `:2379`，仅监听 `:12379/:12380` |
| `.17` / `.18` | `paragateway-patroni` | Docker 引擎 | `--restart unless-stopped` (`--network host`) | **自启** | `upgrade.sh` 通过 `docker run` 创建（不在 compose 中）；接管 `:5432` 与 `:8008` |
| `.17` / `.18` | `paragateway-redis` | Docker 引擎（Compose 定义） | `restart: unless-stopped` (`/opt/paragateway-ha/docker-compose.yml`) | **自启** | 启动默认带 `--replicaof <对端> 6379 --replica-read-only yes` |
| `.17` / `.18` | `paragateway-haproxy` | Docker 引擎（Compose 定义） | `restart: unless-stopped` (`/opt/paragateway-ha/docker-compose.yml`) | **自启** | 监听 `:8080`、`:5433`、`:6380`、`127.0.0.1:8404` |
| `.17` / `.18` | `paragateway-api` | Docker 引擎（Compose 定义） | `restart: unless-stopped` (`/opt/paragateway-ha/docker-compose.yml`) | **自启** | 升级后已移除 `depends_on: postgres`，依赖本机 HAProxy `:5433/:6380` 连通后自愈 |
| `.17` / `.18` | `paragateway-web` | Docker 引擎（Compose 定义） | `restart: unless-stopped` (`/opt/paragateway-ha/docker-compose.yml`) | **自启** | 转发 `/v1` `/api` 到同网桥 `api:5000` |
| `.17` / `.18` | `paragateway-postgres`（**旧单机库**） | Docker 引擎（Compose 残留） | Compose 中仍是 `unless-stopped`，但容器处于**手动停止态**，且 `ha-ctl.sh start` 会加固为 `--restart=no` | **严禁自启** | 仅留供 `rollback.sh` 回退；若误启动会与 Patroni 争抢 `:5432` |
| `.17` / `.18` | `patroni-redis-sync.service` | `systemd` | `WantedBy=multi-user.target`，`Restart=always` (`RestartSec=2`)<br>`/etc/systemd/system/patroni-redis-sync.service` | **Enabled** | 运行 `/opt/paragateway-ha/conf/redis-ha-sync.sh`，每 2s 按 `:8008/master` 同步 Redis 角色 |
| `.17` / `.18` | `keepalived.service` | `systemd` | `WantedBy=multi-user.target`<br>`/etc/keepalived/keepalived.conf` | **Enabled** | 每 3s 执行 `/etc/keepalived/scripts/check_web.sh`，通过后高优先级接管 VIP `.240` |
| `.17` / `.18` | `paragateway-watchdog.service` | `systemd` | `/etc/systemd/system/paragateway-watchdog.service` | **Disabled（HA 态已停用）** | 已被 HAProxy/Keepalived 穿透探针替代；仅基础态或回退后使用 |
| `.14`（跳板机） | `cron` (`nd` 用户 crontab) | `cron.service` | `30 2 * * * /home/nd/backup-paragateway.sh >> ...` | **Enabled** | 每天凌晨 `02:30` 自动热备数据库与密钥，滚动保留 3 天 |

### 4.2 开机自启五阶段演进过程

当一台网关节点（如 `.17`）冷启动或 `reboot` 时，系统并非线性阻塞启动，而是**分层并行拉起 + 幂等轮询自收敛**：

1. **阶段 1（OS 与运行时就绪）**：内核启动网卡 `bond0` 完成（`network-online.target`），`containerd.service` 启动并暴露 `/run/containerd/containerd.sock`。
2. **阶段 2（隔离 Docker 引擎就绪）**：`host-docker.service` 启动，接入宿主机 `containerd.sock`，执行 `ExecStartPost` 注入 `DOCKER-USER` 链 `100.64.0.0/10` 放行规则。
3. **阶段 3（Docker 容器与宿主机守护进程并行拉起）**：
   - Docker 引擎遍历所有未手动停止且策略为 `unless-stopped` 的容器，并行拉起 `etcd-ha-ha1`、`paragateway-patroni`、`paragateway-redis`、`paragateway-haproxy`、`paragateway-api`、`paragateway-web`（跳过处于手动停止态/`restart=no` 的旧 `paragateway-postgres`）。
   - 与此同时，systemd 并行拉起 `patroni-redis-sync.service` 和 `keepalived.service`。
   - **此时安全保护生效**：因为 Web/API 刚起还未就绪，`check_web.sh` 返回失败，Keepalived 自动对本机扣减 30 分优先级，**不会提前把 VIP 抢回未就绪的节点**；`patroni-redis-sync` 在 `paragateway-redis` 未运行或 `:8008` 未就绪时安静等待下一轮 2 秒循环，绝不崩溃退出。
4. **阶段 4（分布式仲裁与存储角色收敛）**：
   - `etcd-ha-ha1` 立即重新加入 3 节点 Raft 集群并追平元数据；
   - `paragateway-patroni` 连接 etcd：
     - **若是单节点重启（对端已是 Leader）**：本机发现集群已有合法 Leader，自动以 `Replica` 身份运行 `pg_rewind`（若时间线有分叉）并建立流复制进入 `streaming` 状态；
     - **若是全机房断电后三节点集体冷启动**：待至少 2 台 etcd 在线达成多数派后，两台 Patroni 对比 WAL 位置（LSN），数据最新的节点抢得 Leader 锁启动为主库，另一台自动成为 `Replica`。
   - `patroni-redis-sync` 在检测到 `:8008/master=200` 的那台唯一主库节点上执行 `REPLICAOF NO ONE` 提主，另一台保持 `REPLICAOF <主库IP> 6379`。
5. **阶段 5（路由与入口全链路就绪）**：
   - 两节点的 `paragateway-haproxy` 在 2~4 秒内探测到 `pg-primary`（`:5433`）与 `redis-primary`（`:6380`）均 `UP`；
   - 两节点的 `paragateway-api` 连通 `:5433` 与 `:6380` 后启动成功，本机 `paragateway-web` 对 `/api/system-settings/branding` 返回 `200`；
   - `check_web.sh` 连续 2 次（6 秒）返回 `200`，恢复完整优先级，整节点正式回归双活服务池。

### 4.3 必须牢记的三大自启陷阱

1. **陷阱一：`host-docker.service` 与 `containerd.service` 开机竞态（历史 `Exited (255)` 根因）**
   - **现象**：早期版本 `host-docker.service` 缺少 `After=containerd.service` 和 `--containerd=/run/containerd/containerd.sock`。开机瞬间 `dockerd` 比 K8s `containerd` 更早启动，落入了空私有 containerd 实例，导致宿主机重启后全部 ParaGateway 容器处于 `Exited (255)` 状态且无法自愈。
   - **已修复点**：`host-docker/host-docker.service` 与 `upgrade.sh` 的 `fix_host_docker_race()` 已自动加固该依赖；但新机交付或重建宿主机 systemd 文件时必须复核该行配置。
2. **陷阱二：旧 `paragateway-postgres` 容器的“裸 compose 复活”风险**
   - `upgrade.sh` 停止旧 `paragateway-postgres` 后保留了其在 `docker-compose.yml` 中的定义（`restart: unless-stopped`）。Docker 对 `unless-stopped` 的语义是“只要上一次是被用户显式 `docker stop` 停掉的，daemon 重启时就不拉起”，但如果有人在 `/opt/paragateway-ha` 目录下执行不带服务名的 `docker compose up -d`，Compose 会直接把它重新拉起，与宿主机网络的 `paragateway-patroni` 激烈争抢 `5432` 端口。
   - 因此日常操作必须使用 `/home/nd/ha-ctl.sh` 或显式列出 `redis haproxy api web`。
3. **陷阱三：全集群集体断电重启时 API 的早期启动重试**
   - 因为升级后去除了 `api` 对 `postgres` 的 `depends_on`，三机同时冷启时 `api` 可能比 Patroni 选主早几秒启动。由于 `paragateway-api` 配置了 `restart: unless-stopped`，即便首次启动因数据库连接尚未就绪退出，Docker 也会按退避间隔自动重启直至 `:5433` 与 `:6380` 就绪。如极端情况下退避时间拉长，执行 `/home/nd/ha-ctl.sh restart-app` 可立即拉平。

---

## 五、单节点突发故障自动转移与自愈时序解析

![单节点宕机自动故障转移与重启自愈时序图](diagrams/03-failover-timeline.jpg)

以承载当前 **VIP + PostgreSQL Leader + Redis Master** 的主网关节点 `ha1`（`10.157.64.17`）突发断电或 `reboot` 为例，系统在零人工干预下的精确演化时序如下：

| 时间窗口 | 触发条件与内部动作 | 外部业务体感 |
| :--- | :--- | :--- |
| **T = 0s（故障发生）** | `ha1 (.17)` 突发断电或强制重启。`ha2 (.18)` 与 `ha3 (.14)` 上的 etcd 仍保持 **2/3 多数派**在线，Raft 集群持续可写。 | 原落在 `.17` 的正在进行中的长连接中断。 |
| **T = 3~6s（VIP 漂移）** | 若为整机断电，`.18` Keepalived 在约 3s 收不到 VRRP 心跳后自动由 `BACKUP` 升为 `MASTER`；若为进程故障，`.17` `check_web.sh` 连续 2 次失败（6s）扣减 30 分（`70 < 90`），VIP `10.157.64.240` 自动漂移至 `.18` 的 `bond0:vip`。 | 流量入口切至 `.18:8080`，但数据库尚未选出新主库，写操作暂不可用。 |
| **T = 15~30s（PG 选主窗口）** | `.17` 上原 Patroni Leader 无法续租，etcd 中的 `/db/paragateway/leader` 锁在 `ttl: 30s` 内到期失效。`.18` Patroni 校验自身 WAL 延迟 `< 1MB`（`maximum_lag_on_failover`）后抢锁成功，将本机 PG18 提升为新 `Leader`（Timeline `+1`），`127.0.0.1:8008/master` 由 `503` 变为 `200`。 | 此约 15~30s 窗口内，依赖数据库的接口与页面刷新会短暂返回 **`503`**。 |
| **T + 2s（Redis 升主与切流恢复）** | `.18` 的 `patroni-redis-sync.service` 在 2 秒周期内检测到本地 `:8008/master = 200`，执行 `REPLICAOF NO ONE` 将本地 Redis 提升为 `role:master`；`.18` 的 HAProxy 在 2~4 秒内探测到 `:5433` 与 `:6380` 切向 `.18` 并标记 `UP`。 | **VIP 入口全面恢复 `HTTP 200` 正常读写**。 |
| **故障机重启归队（全自动自愈）** | `.17` 重启后，`host-docker.service` 自动拉起各容器：`etcd-ha-ha1` 重连 Raft 集群；`paragateway-patroni` 发现 `.18` 为新 Leader，自动执行 `pg_rewind` 对齐时间线并降级为 `Replica (streaming, lag=0)`；`patroni-redis-sync` 保持 `.17` Redis 为 `.18` 的从库；`.17` 的 API/Web 经本机 HAProxy `:5433/:6380` 透明连往 `.18` 主库，通过 `check_web.sh` 连续 2 次 `200` 校验。 | **VIP 抢占回切现象**：因 `.17` 配置为 `MASTER (100)` 且未配 `nopreempt`，VIP 会自动切回 `.17`，但后端应用保持双活、数据库主库仍稳居 `.18`（无需切回，业务正常）。 |

> [!NOTE]
> **RPO / RTO 与用户体验边界说明**
> - **RTO（恢复时间目标）**：单应用故障约 **4~6 秒**（HAProxy 摘除）；单机整机宕机（含数据库主备切换）约 **15~35 秒**。
> - **RPO（数据丢失边界）**：PostgreSQL 与 Redis 均为**异步流复制**，极端瞬间断电时，主库尚未传至从库的最后毫秒级事务可能丢失（受 `maximum_lag_on_failover: 1MB` 约束，不会在大延迟下盲目升主）。
> - **会话与登录态**：由于 Blazor Server 电路保存在单节点内存，且两节点 `/opt/paragateway-ha/data/web-keys` 独立不共享，发生节点切换或 VIP 抢占漂移时，原会话会断开，用户刷新页面重新登录即可。

---

## 六、代码级潜藏风险与优化建议审计（内部交接必读）

通过对 `paragateway-ha-deploy-kit/` 全部源码与配置模板的逐行审查，整理出以下 **9 项真实存在的架构细节与潜藏风险点**，供内部运维排障研判与后续版本迭代优化：

| 序号 | 涉及文件 | 发现的具体现象 / 隐患 | 影响评估与运维/研发建议 |
| :---: | :--- | :--- | :--- |
| **1** | `keepalived/node2-backup/keepalived.conf` | ① `router_id` 与节点 1 相同（均写为 `web_master`）；<br>② 节点 1 未配置 `nopreempt`（默认抢占模式）。 | `router_id` 重复不影响 VRRP 选举但会混淆日志；未配 `nopreempt` 导致 `.17` 故障恢复后主动抢回 VIP，引发一次非必要长连接中断。建议：将节点 2 改为 `router_id web_backup`，并在评估双机均设为 `state BACKUP` + `nopreempt` 后再调整。 |
| **2** | `keepalived/scripts/check_web.sh` & `upgrade/ha-patroni/configure-ha-node.py` | 探活超时极为激进：`--connect-timeout 0.5 --max-time 0.8`，且连续失败 2 次（6s）即扣 30 分漂移 VIP。 | 生产高并发、.NET GC 停顿或数据库偶发慢查询超过 800ms 时，易造成 VIP 误判抖动甚至频繁来回漂移。建议：如观测到无故 VIP 漂移，可将 `--max-time` 适度放宽至 `1.5`~`2.0` 秒，同时将 `keepalived.conf` 中 `timeout` 调至 `3`、`fall` 调至 `3`。 |
| **3** | `upgrade/upgrade.sh` (L308) & `docker-compose.yml` | `upgrade.sh` 停止旧 `paragateway-postgres` 时仅执行 `docker stop`，未执行 `docker update --restart=no`（仅 `ha-ctl.sh start` 中补了该语句）；且旧服务仍留在 `docker-compose.yml` 中。 | 一旦运维人员误在 `/opt/paragateway-ha` 执行裸 `docker compose up -d`，旧 PG 会立即复活抢占 `5432` 端口。建议：所有日常操作一律走 `ha-ctl.sh`，或显式加服务名 `redis haproxy api web`。 |
| **4** | `upgrade/rollback.sh` | `.ha-upgraded` 保存了 `WATCHDOG_UNITS_NODE1/2`，`lib/common.sh` 也定义了 `start_watchdog()`，但 `rollback.sh` 全文**未调用 `start_watchdog`**。 | 若执行一键回退退回基础态，两台节点将处于无 `paragateway-watchdog` 保护的裸奔状态（API 挂掉后 HAProxy 仍把流量发给 Web）。建议：执行回退后务必人工 `systemctl enable --now paragateway-watchdog`。 |
| **5** | `upgrade/ha-patroni/patroni.yml.template` & `upgrade.sh` (L372) | `shared_buffers: 10GB`、`effective_cache_size: 40GB` 为大内存生产机硬编码；容器 `--shm-size=2g`。 | 若直接拿本套件部署到 8GB/16GB 内存的测试机或新客户机，Patroni/PG18 会因内存不足 OOM 无法启动；生产环境若执行复杂并行分析查询也可能触达 2GB `/dev/shm` 上限。新机部署前需按物理内存（`shared_buffers` 约占内存 25%）调整模板。 |
| **6** | `upgrade/ha-patroni/patroni.yml.template` (L18) | `maximum_lag_on_failover: 1048576`（1MB）。 | 若主库在突发批量写入（滞后 >1MB）瞬间宕机，Patroni 会拒绝自动升主以防丢数据，集群进入无主只读/不可写状态，需要运维人工评估后强制 `patronictl failover`。 |
| **7** | `paragateway-ha-20261124/ha/docker-compose.template.yml` & `README.md` | ① 两节点 `/opt/paragateway-ha/data/web-keys` 本地独立存储不共享；<br>② 网关代码内备用通道状态 `_activatedStandbyChannels` 为进程内内存状态。 | 节点切换或 VIP 漂移会导致已登录管理台用户需重新登录；两副本在大模型渠道限流熔断切备用通道时的状态可能短暂不一致。 |
| **8** | `paragateway-ha-20261124/lib/trust.sh` | 基础部署时在两节点间建立了 `~/.ssh/paragateway-ha` 免密互信（且用户具备免密 sudo）。 | HA 升级态已废弃 `rejoin-as-standby.sh`，两节点间不再需要 SSH 互信。若客户安全基线严格要求消除横向移动风险，可在完成 `upgrade.sh` 后人工清理两节点的 `~/.ssh/paragateway-ha*` 及 `authorized_keys` 中带 `paragateway-ha-cluster` 注释的行。 |
| **9** | `ops-scripts/ha-ctl.sh`、`stop-all-paragateway.sh`、`backup-paragateway.sh` | 脚本头部硬编码了现网 IP（`.17/.18/.14/.240`）与用户 `nd`；`backup-paragateway.sh` 中 `-mtime +$((RETENTION_DAYS - 1))` 在 `RETENTION_DAYS=3` 时为 `+2`（匹配满 72 小时的旧文件）。 | 迁移到新集群时务必先修改 3 个脚本顶部的 IP 和用户名变量，避免误操作原现网机器或备份脚本失效。 |
