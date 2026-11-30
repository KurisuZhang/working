# ParaGateway 高可用集群（双机网关 + 三节点仲裁）完整运维手册

本文档适用于已完成全链路零单点改造的 **ParaGateway（ModelApiDispatchCenter）高可用集群**，涵盖**日常零丢数据启停/重启**、**`patronictl` 主从巡检与切换**、**从零开始全新部署**、**备份恢复**与**常见故障应急处理**。

> [!IMPORTANT]
> **红线隔离原则（必读）**
> 1. `10.157.64.14` 同时承载 Sealos Kubernetes 控制面，其 K8s 自带 etcd 占用 `:2379/:2380`。**严禁触碰 K8s 任何进程及 `:2379` 端口**；ParaGateway 自建仲裁 etcd 独立运行在宿主机隔离 Docker（`host-docker.service`）容器 `etcd-ha-ha3` 中，仅使用 `:12379/:12380` 端口。
> 2. 日常重启服务或维护宿主机时，**严禁执行 `stop-all-paragateway.sh --purge` 或 `deploy.sh`**，否则会清空数据库与密钥目录。日常运维请始终使用本文档 **「第二章：零丢数据日常启停与重启」**。

---

## 一、集群拓扑、端口与持久化目录总览

### 1.1 高可用架构图

```mermaid
flowchart TD
    Client["客户端 / 本地 SSH 隧道"] --> VIP["Keepalived 浮动 VIP (10.157.64.240:8080)"]
    VIP --> HAP1["节点1 HAProxy (10.157.64.17:8080)"]
    VIP -. "故障自动漂移" .-> HAP2["节点2 HAProxy (10.157.64.18:8080)"]

    HAP1 --> WEB1["节点1 Web (:8000) + API (:5000)"]
    HAP1 --> WEB2["节点2 Web (:8000) + API (:5000)"]
    HAP2 --> WEB1
    HAP2 --> WEB2

    WEB1 --> LOCAL1["本机 HAProxy 路由 (:5433 PG主 / :6380 Redis主)"]
    WEB2 --> LOCAL2["本机 HAProxy 路由 (:5433 PG主 / :6380 Redis主)"]

    LOCAL1 --> PG["Patroni + PostgreSQL 18 主从集群 (.17 ha1 / .18 ha2 :5432)"]
    LOCAL2 --> PG
    LOCAL1 --> RD["Redis 7 主从 + patroni-redis-sync (.17 / .18 :6379)"]
    LOCAL2 --> RD

    PG --> ETCD["ParaGateway 独立 Docker etcd 三节点仲裁 (:12379/:12380) - .17 / .18 / .14"]
```

### 1.2 节点与角色清单

| 节点角色 | 内网 IP | 主机标识 | 运行的 ParaGateway 组件 | 备注 |
| :--- | :--- | :--- | :--- | :--- |
| **跳板机 / 管理机** | `211.143.159.218` (`SSH :8232`) | `k8s-master-1` (`10.157.64.14`) | 部署脚本 `/home/nd/ha-ctl.sh`、`/home/nd/upgrade/`、`/home/nd/paragateway-ha-20261124/` | 免密登录内网各节点 (`nd`) |
| **网关节点 1** | `10.157.64.17` | `ha1` | `keepalived (MASTER 100)`、`paragateway-haproxy`、`paragateway-web`、`paragateway-api`、`paragateway-patroni`、`paragateway-redis`、`patroni-redis-sync`、`etcd-ha-ha1` | 应用与数据库双活/主备节点 |
| **网关节点 2** | `10.157.64.18` | `ha2` | `keepalived (BACKUP 90)`、`paragateway-haproxy`、`paragateway-web`、`paragateway-api`、`paragateway-patroni`、`paragateway-redis`、`patroni-redis-sync`、`etcd-ha-ha2` | 应用与数据库双活/主备节点 |
| **etcd 仲裁节点** | `10.157.64.14` | `ha3` | 仅运行 Docker 容器 `etcd-ha-ha3`（端口 `12379/12380`） | **严禁触碰本机 K8s `:2379`** |
| **对外浮动 VIP** | `10.157.64.240` | `bond0:vip` | 统一业务访问入口：`http://10.157.64.240:8080` | 随节点健康检查自动漂移 |

### 1.3 关键端口说明

| 端口 | 所属组件 | 作用说明 |
| :--- | :--- | :--- |
| `8080` | `paragateway-haproxy` | 对外 Web 与大模型网关统一入口（反向代理两节点 `:8000`，探针为 `/api/system-settings/branding`） |
| `8000` | `paragateway-web` | Blazor Server 前端 + YARP 网关容器端口 |
| `5000` | `paragateway-api` | 后端核心业务 API 容器端口（健康检查 `/health`） |
| `5433` | `paragateway-haproxy` | **PostgreSQL 主库本地代理端口**（通过 `:8008/master` 自动只将读写流量路由给当前 Patroni Leader） |
| `5432` | `paragateway-patroni` | PostgreSQL 18 实例底层端口（由 Patroni 托管；旧 `paragateway-postgres` 容器必须保持停止） |
| `8008` | `paragateway-patroni` | Patroni REST API 端口（`/master` 返回 `200` 代表主库，`/replica` 返回 `200` 代表从库） |
| `6380` | `paragateway-haproxy` | **Redis 主库本地代理端口**（通过 `INFO replication` 检测 `role:master` 自动路由到当前 Redis 主节点） |
| `6379` | `paragateway-redis` | Redis 7 实例底层端口（由 `patroni-redis-sync.service` 跟随本机 Patroni 主从角色自动切换主从） |
| `8404` | `paragateway-haproxy` | HAProxy 本机监控统计端口（仅绑定 `127.0.0.1:8404`，CSV 接口为 `http://127.0.0.1:8404/;csv`） |
| `12379 / 12380` | `etcd-ha-ha1/2/3` | ParaGateway 专属 3 节点 etcd 客户端与集群通信端口（避开 K8s 默认 `2379/2380`） |

### 1.4 持久化数据目录（零丢数据保护对象）

| 所在节点 | 宿主机路径 | 存储内容 |
| :--- | :--- | :--- |
| `.17` / `.18` | `/opt/paragateway-ha/data/postgres/18/docker` | PostgreSQL 18 全部业务表、用户、渠道、计费与审计数据 |
| `.17` / `.18` | `/opt/paragateway-ha/data/redis` | Redis AOF 持久化缓存数据 |
| `.17` / `.18` | `/opt/paragateway-ha/data/web-keys` | ASP.NET Core DataProtection 登录态加密密钥（删掉会导致所有已登录会话失效） |
| `.17` / `.18` | `/opt/paragateway-ha/.env` 与 `conf/` | 数据库密码、Redis 密码、JWT 密钥、License 许可证与各组件配置 |
| `.17` / `.18` / `.14` | `/data/pga-ha/etcd-ha{1,2,3}` | Patroni 集群元数据与选主租约状态 |

### 1.5 本地电脑 SSH 端口转发访问方式

由于浮动 VIP `10.157.64.240` 在主备切换时会漂移到不同物理机（SSH Host Key 会变化），**本地电脑切勿直接 `ssh` 登录 `.240`**，应通过跳板机直接将本地 `8080` 转发至内网 VIP `10.157.64.240:8080`：

```bash
# 在你自己的电脑终端执行（保持窗口运行，随后浏览器打开 http://127.0.0.1:8080 即可）：
# -C 压缩传输 | -N 只转发端口不执行远程命令 | -p 8232 跳板机SSH端口 | -L 本地端口:内网VIP:VIP端口
ssh -CN -p 8232 -L 8080:10.157.64.240:8080 nd@211.143.159.218
```

---

## 二、日常启停与重启（100% 不丢失数据）

> [!WARNING]
> **核心避坑点（手动操作 Compose 必看）**
> `/opt/paragateway-ha/docker-compose.yml` 中仍保留了升级前的单机服务定义 `postgres`（供极端情况下 `rollback.sh` 回退使用，平时处于 `Exited` 且 `--restart=no` 状态）。
> 因此在 `/opt/paragateway-ha` 目录手动启动容器时，**必须显式指定服务名 `docker compose up -d redis haproxy api web`**，**绝对不要**不带服务名直接敲 `docker compose up -d`，否则会把旧 `paragateway-postgres` 拉起来争抢 Patroni 的 `5432` 端口！

### 2.1 方式一：使用跳板机一键安全运维脚本（强烈推荐）

跳板机已内置零丢数据控制脚本 `/home/nd/ha-ctl.sh`，已自动处理启停依赖顺序、主从优雅 Checkpoint 及排除旧 `postgres` 容器：

```bash
# 登录跳板机后执行：

# 1. 一键查看 VIP 探活、两节点容器、HAProxy 后端及 Patroni / etcd 集群状态
/home/nd/ha-ctl.sh status

# 2. 仅重启前端 Web 容器（逐台滚动重建，等待前一台返回 HTTP 200 再动下一台，业务零中断、不丢数据）
/home/nd/ha-ctl.sh restart-web

# 3. 指定只重启某一台节点的 Web 容器（例如 .17 的 Web 异常时）
/home/nd/ha-ctl.sh restart-web 10.157.64.17

# 4. 滚动重启两节点的 API + Web 容器（配置变更或应用假死时使用，不动数据库与 Redis）
/home/nd/ha-ctl.sh restart-app

# 5. 安全停止全集群（机房断电维护前执行：按 Web/API/HAProxy -> Redis -> Patroni从/主 -> etcd 逆序停止，保留全部数据）
/home/nd/ha-ctl.sh stop

# 6. 安全启动全集群（维护结束后执行：按 etcd -> Patroni -> Redis -> HAProxy/API/Web 顺序拉起并校验 VIP 200）
/home/nd/ha-ctl.sh start

# 7. 全集群完整优雅重启（零丢数据）
/home/nd/ha-ctl.sh restart
```

### 2.2 方式二：手动分步命令（不丢数据，附完整注释）

若需脱离封装脚本手动维护，请在跳板机（`nd@k8s-master-1`）严格按下列命令与顺序执行。

#### 场景 A：仅重启掉了的 `web` 或 `api` 容器（最快、零停机）

```bash
# 仅重建并启动 .17 和 .18 的 Web 容器（--no-deps 确保不联动重启依赖服务，数据与登录密钥完全保留）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate --no-deps web"
done

# 若需同时重启 API 和 Web 容器：
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate --no-deps api web"
done
```

#### 场景 B：完整安全【停止】全集群（保留全部数据与容器）

```bash
# 第 1 步：先停两节点的入口代理与无状态业务层（切断外部新写入流量）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose stop web api haproxy"
done

# 第 2 步：停止两节点的 Redis 角色同步守护进程与 Redis 容器（数据自动落盘至 data/redis）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "sudo systemctl stop patroni-redis-sync && cd /opt/paragateway-ha && sudo docker compose stop redis"
done

# 第 3 步：优雅停止两节点 Patroni + PostgreSQL 18（-t 30 留出 30 秒让 PostgreSQL 完成干净 Checkpoint 落盘）
# 建议先停 Replica 节点，再停 Leader 节点，避免触发无谓的故障转移选主
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "sudo docker stop -t 30 paragateway-patroni"
done

# 第 4 步：最后停止三节点 ParaGateway 自建 etcd 容器（仅用 docker stop，切勿用 docker rm，且绝不触碰 .14 的 K8s 2379）
ssh nd@10.157.64.17 "sudo docker stop etcd-ha-ha1"
ssh nd@10.157.64.18 "sudo docker stop etcd-ha-ha2"
ssh nd@10.157.64.14 "sudo docker stop etcd-ha-ha3"
```

#### 场景 C：完整安全【启动】全集群（加载原有数据直接恢复）

```bash
# 第 1 步：最先启动三节点 ParaGateway 自建 etcd 仲裁容器（Patroni 选主依赖 etcd 多数派在线）
ssh nd@10.157.64.17 "sudo docker start etcd-ha-ha1"
ssh nd@10.157.64.18 "sudo docker start etcd-ha-ha2"
ssh nd@10.157.64.14 "sudo docker start etcd-ha-ha3"
sleep 3  # 等待 3 秒让三节点 etcd 完成 Raft 握手

# 第 2 步：启动两节点 Patroni（先确保旧单机 paragateway-postgres 处于停止禁用态，防止抢占 5432）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "sudo docker update --restart=no paragateway-postgres >/dev/null 2>&1 || true; sudo docker stop paragateway-postgres >/dev/null 2>&1 || true; sudo docker start paragateway-patroni"
done
sleep 8  # 等待 Patroni 自动选出 Leader 并建立流复制

# 校验 Patroni 主从是否已选出 Leader（应看到一主 Leader running + 一从 Replica streaming）
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"

# 第 3 步：启动两节点 Redis 容器及主从角色自动同步服务
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d redis && sudo systemctl start patroni-redis-sync"
done
sleep 3  # 等待 patroni-redis-sync 将主库所在节点的 Redis 提升为 master

# 第 4 步：启动两节点 HAProxy + API + Web（注意：显式写服务名 haproxy api web，切勿包含 postgres！）与 Keepalived
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d haproxy api web && sudo systemctl start keepalived"
done

# 第 5 步：验证高可用浮动 VIP 入口端到端返回 HTTP 200
curl -i http://10.157.64.240:8080/api/system-settings/branding
```

---

## 三、核心组件巡检与主从管理命令速查

### 3.1 Patroni（PostgreSQL 18 高可用）巡检与切换

在 `.17` 或 `.18` 任一正在运行的节点上均可执行：

```bash
# 【核心巡检命令】查看 PostgreSQL 高可用集群成员、主从角色、运行状态、时间线与复制延迟
# 字段说明：
#   Member   : 节点名（ha1 对应 .17，ha2 对应 .18）
#   Role     : Leader（当前读写主库） / Replica（只读流复制从库）
#   State    : running（主库正常） / streaming（从库实时流复制正常）
#   TL       : Timeline 时间线编号（每次主从切换递增，两节点一致即为正常）
#   Lag in MB: 复制延迟，正常应为 0
sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list

# 【计划内无损主从切换 Switchover】例如维护当前主库所在物理机前，手动把 Leader 平滑切给另一台（交互式确认，零丢数据）
sudo docker exec -it paragateway-patroni patronictl -c /etc/patroni/patroni.yml switchover

# 【从库重做同步 Reinit】极端情况下若某台从库 WAL 损坏无法追平主库，用主库数据在线重做指定从库（例如重做 ha1）
sudo docker exec -it paragateway-patroni patronictl -c /etc/patroni/patroni.yml reinit paragateway ha1

# 【HTTP 接口探活】供脚本或排障快速确认本机是否为主库（返回 HTTP 200 为主库，503 为从库）
curl -i http://127.0.0.1:8008/master
curl -s http://127.0.0.1:8008/cluster | python3 -m json.tool
```

### 3.2 三节点自建 etcd 仲裁集群巡检

```bash
# 检查三台机器上的 ParaGateway 专属 etcd (12379) 健康状态（均返回 {"health":"true"} 即正常）
for ip in 10.157.64.17 10.157.64.18 10.157.64.14; do
  echo -n "$ip -> "
  curl -s http://$ip:12379/health
  echo ""
done

# 在 .17 上查看三节点 etcd 集群详细成员表格与 Raft Leader 状态
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint status -w table"
```

### 3.3 Redis 主从与 HAProxy 路由巡检

```bash
# 在任一网关节点（.17 或 .18）查看 HAProxy 各后端池（gateway_nodes / pg-primary / redis-primary）实时存活状态
curl -s "http://127.0.0.1:8404/;csv" | cut -d, -f1,2,18,37 | column -s, -t

# 验证本机 HAProxy :6380 Redis 主库代理端口是否可正常读写并确认指向 role:master
RP=$(sudo grep '^REDIS_PASSWORD=' /opt/paragateway-ha/.env | cut -d= -f2-)
sudo docker run --rm --network host redis:7-alpine redis-cli -h 127.0.0.1 -p 6380 -a "$RP" --no-auth-warning INFO replication | grep -E "role:|connected_slaves:"

# 查看 Redis 自动跟随 Patroni 主从切换的守护服务状态与日志
sudo systemctl status patroni-redis-sync
sudo journalctl -u patroni-redis-sync -n 30 --no-pager
```

### 3.4 Keepalived 浮动 VIP 巡检

```bash
# 查看当前哪台机器持有浮动 VIP 10.157.64.240（正常双机在线时在 .17 上，.17 故障时自动漂移到 .18）
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== $ip ==="
  ssh nd@$ip "systemctl is-active keepalived; ip -4 addr show bond0 | grep 10.157.64.240 || echo 'VIP 未挂载在本机'"
done
```

---

## 四、从零开始全新部署 / 清库重装流程（会清空历史数据）

> [!CAUTION]
> **高危操作警告：仅限新环境首次交付，或测试验收需彻底清库重来时执行！**
> 下面第 1 步中的 `--purge` 参数会**永久删除** `.17` / `.18` 上的 `/opt/paragateway-ha`（含全部数据库、Redis 与密钥）以及三节点的 `/data/pga-ha`。若线上已有业务数据，请立即停止并改用第二章！

### 4.1 前置环境要求检查

首次在新机器上执行前，请确认满足以下条件（当前环境均已配置就绪）：
1. **SSH 免密与免密 sudo**：跳板机 `nd` 用户可免密 SSH 到 `10.157.64.17`、`10.157.64.18`、`10.157.64.14`，且具备 `sudo -n` 权限。
2. **Docker 环境**：三台节点均已运行 `host-docker.service`（`/opt/host-docker/bin/docker`），且存在软链接 `/usr/bin/docker -> /opt/host-docker/bin/docker`：
   ```bash
   # 若新机器未创建 /usr/bin/docker 软链，可在目标节点执行：
   sudo ln -sf /opt/host-docker/bin/docker /usr/bin/docker
   ```
3. **Keepalived VIP**：`.17`（`MASTER`，优先级 `100`）与 `.18`（`BACKUP`，优先级 `90`）已启用 `keepalived.service`，虚拟 IP 为 `10.157.64.240/24`（网卡 `bond0`）。
4. **License 文件**：有效授权文件位于跳板机 `/home/nd/license.lic`。

### 4.2 完整三步部署命令（在跳板机 `nd@k8s-master-1` 执行）

```bash
# ════════════════════════════════════════════════════════════════════
# 第 1 步：彻底停清旧环境（如为全新空机器同样可安全执行）
#   说明：停止并移除 .17 / .18 的所有 ParaGateway 容器与服务，
#         停止并移除 .14 的 etcd-ha-ha3 容器（绝不触碰 K8s 2379），
#         并清空 /opt/paragateway-ha 与 /data/pga-ha 数据目录。
#   提示：若保留基础部署只想重跑第 3 步 upgrade.sh，去掉 --purge 即可。
# ════════════════════════════════════════════════════════════════════
/home/nd/stop-all-paragateway.sh --purge

# ════════════════════════════════════════════════════════════════════
# 第 2 步：执行基础双机离线部署包
#   参数注释：
#     --nodes 10.157.64.17,10.157.64.18 : 节点1(初始主)与节点2(初始从)
#     --user nd                         : 远端 SSH 登录账号
#     --lb-node 1                       : 初始在节点1生成基础 HAProxy 配置
#     --port 8080                       : 网关对外监听端口
#     --license /home/nd/license.lic    : 导入正式授权许可证
# ════════════════════════════════════════════════════════════════════
cd /home/nd/paragateway-ha-20261124
./deploy.sh \
  --nodes 10.157.64.17,10.157.64.18 \
  --user nd \
  --lb-node 1 \
  --port 8080 \
  --license /home/nd/license.lic

# ════════════════════════════════════════════════════════════════════
# 第 3 步：执行全链路零单点 HA 升级
#   自动完成以下改造：
#     1. 在 .17 / .18 / .14 拉起 Docker 版三节点 etcd (12379/12380)
#     2. 停用旧 watchdog 与单机 postgres，切换为双机 Patroni PG18 自动选主集群
#     3. 部署 patroni-redis-sync 守护服务，实现 Redis 主从自动随 Patroni 切换
#     4. 双机均启用 HAProxy (:8080 Web + :5433 PG主路由 + :6380 Redis主路由)
#     5. 自动识别 Keepalived VIP (10.157.64.240) 对齐 PUBLIC_BASE_URL 并做端到端验收
# ════════════════════════════════════════════════════════════════════
cd /home/nd/upgrade
./upgrade.sh \
  --nodes 10.157.64.17,10.157.64.18 \
  --etcd-third 10.157.64.14 \
  --user nd \
  --lb-node 10.157.64.17

# ════════════════════════════════════════════════════════════════════
# 第 4 步：部署后一键终验
# ════════════════════════════════════════════════════════════════════
/home/nd/ha-ctl.sh status
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
```

---

## 五、在线数据备份与恢复（已配置每日凌晨自动热备）

跳板机已部署自动在线热备脚本 `/home/nd/backup-paragateway.sh` 并写入 `nd` 用户 `crontab`，**每天凌晨 `02:30` 自动执行**（零停机、不锁表、通过 `pg_restore -l` 校验归档完整性后滚动保留最近 **3 天**备份）：

```bash
# 1. 查看定时任务配置（每日 02:30 自动运行）
crontab -l

# 2. 随时手动触发一次完整在线热备（如重大变更前）：
/home/nd/backup-paragateway.sh

# 3. 查看已生成的数据库 (.dump) 与配置密钥 (.tar.gz) 备份文件及备份日志
ls -lh /home/nd/backups/paragateway/
tail -n 30 /home/nd/backups/paragateway/backup.log
```

如需将某次备份 `.dump` 恢复至当前主库：

```bash
# 指定要恢复的备份文件路径（请替换为实际文件名）
DUMP_FILE="/home/nd/backups/paragateway/paragateway-db-YYYYMMDD-HHMMSS.dump"

# 将备份流式恢复到当前 Patroni 主库（--clean --if-exists 会覆盖同名表对象，操作前请确认！）
cat "$DUMP_FILE" | ssh nd@10.157.64.17 '
  PGPW=$(sudo grep "^PG_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-)
  sudo docker run --rm -i --network host -e PGPASSWORD="$PGPW" postgres:18 \
    pg_restore -h 127.0.0.1 -p 5433 -U paragateway -d model_dispatch_center --clean --if-exists --no-owner
'
```

---

## 六、常见故障与应急处理速查

### 6.1 登录提示「账号已被锁定，账号: admin 请 30 分钟后再试」

输错密码多次触发 ASP.NET Identity 锁定时，无需等待 30 分钟，直接在跳板机执行以下命令自动定位当前主库并立即解锁：

```bash
# 自动在当前 Patroni 主库 (pg_is_in_recovery = f) 上清空 admin 的锁定时间与失败计数
for ip in 10.157.64.17 10.157.64.18; do
  inrec=$(ssh nd@$ip "sudo docker exec paragateway-patroni psql -U paragateway -d model_dispatch_center -tAc 'SELECT pg_is_in_recovery()'" 2>/dev/null | tr -dc 'tf')
  if [ "$inrec" = "f" ]; then
    echo "在主库 $ip 上解锁 admin 账号..."
    ssh nd@$ip 'sudo docker exec paragateway-patroni psql -U paragateway -d model_dispatch_center -c "UPDATE \"AspNetUsers\" SET \"LockoutEnd\" = NULL, \"AccessFailedCount\" = 0, \"IsActive\" = true WHERE \"NormalizedUserName\" = '\''ADMIN'\'' OR \"UserName\" = '\''admin'\'' RETURNING \"UserName\", \"IsActive\", \"LockoutEnd\", \"AccessFailedCount\";"'
  fi
done
```

### 6.2 本地 SSH 端口转发报 `WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!`

- **原因**：直接对浮动 VIP `10.157.64.240` 发起了 `ssh ubuntu@10.157.64.240`，当 VIP 在 `.17` 与 `.18` 之间切换后，目标机器的 SSH 公钥改变，触发防中间人拦截。
- **解决**：不要 SSH 登录 VIP，改用本文 **1.5 节** 的跳板机直转命令：
  ```bash
  ssh -CN -p 8232 -L 8080:10.157.64.240:8080 nd@211.143.159.218
  ```

### 6.3 单台物理机意外宕机或执行 `reboot` 时的恢复时序说明

当承载当前主库的节点突发断电或 `reboot` 时，系统全自动自愈（无需人工介入），预期切换窗口如下：
1. **Keepalived VIP 漂移**：约 **3 ~ 5 秒**内，`10.157.64.240` 自动挂载到存活节点。
2. **Patroni 数据库选主 + Redis 升主**：原主库失联达到租约超时（默认 `TTL ≤ 30s`）后，存活节点自动升为 `Leader`，`patroni-redis-sync` 在 **2 秒**内将本机 Redis 升为 `role:master`，HAProxy `:5433` 与 `:6380` 自动切流至存活节点。在此约 15~30 秒选主窗口内，页面刷新可能短暂出现 `503`，选主完成后立即恢复 `200` 正常读写。
3. **故障机重启归队**：原故障机开机后，`host-docker.service` 自动拉起各容器，原节点自动以 `Replica (streaming, lag=0)` 身份追平增量数据并重新加入负载均衡池。

### 6.4 极端情况回退至基础双机模式（Rollback）

若需撤销 Patroni 高可用组件、退回至基础版的单主直连模式（保留数据目录）：

```bash
cd /home/nd/upgrade
./rollback.sh --nodes 10.157.64.17,10.157.64.18 --etcd-third 10.157.64.14 --user nd --lb-node 10.157.64.17
```
