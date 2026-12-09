# ParaGateway 高可用集群 · 完整运维与故障排查手册

> **文档定位**：面向内部运维（SRE）与值班研发团队的生产实战操作手册（Runbook）。全文基于现网真实生产拓扑（`10.157.64.17` / `10.157.64.18` / `10.157.64.14` / VIP `10.157.64.240`，跳板机 `211.143.159.218:8232`）编写，所有命令均可直接复制执行；跨新集群迁移时需替换的占位参数均已显式标注。
>
> **配套原理文档**：如需了解各组件底层交互、开机自启全链路依赖、参数调优依据与代码级风险审计，请参阅 [ParaGateway-HA-架构原理与自启机制说明.md](ParaGateway-HA-架构原理与自启机制说明.md)。

> [!CAUTION]
> **生产运维四大绝对红线（操作前必读）**
> 1. **严禁触碰 `.14` 上的 Sealos K8s 及 `:2379/:2380`**：`10.157.64.14`（`k8s-master-1`）承载生产 K8s 控制面，ParaGateway 自建仲裁 etcd 仅运行在 `host-docker` 容器 `etcd-ha-ha3`（端口 `:12379/:12380`）中。
> 2. **严禁裸敲 `docker compose up -d`**：`/opt/paragateway-ha/docker-compose.yml` 仍保留旧单机 `postgres` 定义（供回退用）。手工启动容器必须显式写服务名 `docker compose up -d redis haproxy api web`，否则会拉起旧 `paragateway-postgres` 与 Patroni 争抢 `5432` 端口！
> 3. **严禁在线上执行 `stop-all-paragateway.sh --purge` 或 `deploy.sh`**：这两个操作会直接清空数据库、Redis 与 Web 登录密钥目录，仅限新机首次交付或测试清库！日常维护请一律使用本文第二章。
> 4. **严禁本地电脑直接 `ssh` 登录 VIP `10.157.64.240`**：VIP 漂移后物理机 SSH 公钥变化会触发中间人告警，请统一经跳板机端口转发访问业务入口。

---

## 一、快速接入、拓扑速查与 10 秒全局体检

### 1.1 现网拓扑与入口速查

![ParaGateway 全链路零单点高可用架构与端口拓扑图](diagrams/01-ha-architecture.jpg)

| 资产 | 现网坐标 | 关键路径 / 入口 | 新环境迁移占位符 |
| :--- | :--- | :--- | :--- |
| **跳板机 / 管理机** | `211.143.159.218` (`SSH :8232`)<br>内网 `10.157.64.14` (`nd`) | `/home/nd/ha-ctl.sh`<br>`/home/nd/backup-paragateway.sh`<br>`/home/nd/upgrade/` | `<JUMP_IP>:<PORT>` / `<SSH_USER>` |
| **网关节点 1 (`ha1`)** | `10.157.64.17` | `/opt/paragateway-ha`、`/data/pga-ha/etcd-ha1` | `<NODE1_IP>` |
| **网关节点 2 (`ha2`)** | `10.157.64.18` | `/opt/paragateway-ha`、`/data/pga-ha/etcd-ha2` | `<NODE2_IP>` |
| **etcd 仲裁节点 (`ha3`)** | `10.157.64.14` | `etcd-ha-ha3`（`:12379/:12380`）、`/data/pga-ha/etcd-ha3` | `<ETCD3_IP>` |
| **业务统一浮动 VIP** | `10.157.64.240` (`bond0:vip`) | `http://10.157.64.240:8080` | `<VIP_IP>:<LB_PORT>` |

### 1.2 本地电脑运维登录与业务端口转发

```bash
# 1. 登录跳板机（执行日常运维与排障命令）
ssh -p 8232 nd@211.143.159.218

# 2. 本地电脑建立 Web 管理台隧道（另开终端窗口保持运行，浏览器访问 http://127.0.0.1:8080）
#    -C 压缩 | -N 仅转发不执行命令 | 直接转发到内网浮动 VIP，VIP 漂移时隧道依然有效
ssh -CN -p 8232 -L 8080:10.157.64.240:8080 nd@211.143.159.218
```

### 1.3 10 秒全局体检与“健康基准”判据

登录跳板机后，第一时间执行内置巡检命令：

```bash
/home/nd/ha-ctl.sh status
```

**全集群 100% 健康时的预期判据对照表**：

| 检查区块 | 健康预期输出 | 一旦偏离说明什么 |
| :--- | :--- | :--- |
| **1. VIP 入口健康** | `VIP 首页 HTTP=200`（或 `302`）且 `Branding API HTTP=200` | 入口中断或全链路受损 → 立即转第四章分诊 |
| **2. Keepalived & VIP** | 两台均为 `active`，且**有且仅有 1 台**显示 `VIP在本机: 10.157.64.240`（正常在 `.17`） | 0 台持有=VIP 丢失；2 台同时持有=VRRP 脑裂（转 SOP-1） |
| **3. `patroni-redis-sync`** | `.17` 与 `.18` 均为 `active` | 若 `inactive/failed`，主备切换后 Redis 无法跟随提主（转 SOP-5） |
| **4. 网关节点容器** | 每台恰有 **6 个 `Up` 容器**：`etcd-ha-ha{1,2}`、`paragateway-patroni`、`paragateway-redis`、`paragateway-haproxy`、`paragateway-api`、`paragateway-web`；旧 `paragateway-postgres` 必须为 **`Exited`** | 若旧 `paragateway-postgres` 为 `Up`，说明被误拉起抢占 5432（转 SOP-4）；若大面积 `Exited (255)`，转 SOP-6 |
| **5. HAProxy 后端摘要** | 两台节点的 `gateway_nodes` (`node1`/`node2`)、`pg-primary`（1 UP + 1 DOWN）、`redis-primary`（1 UP + 1 DOWN）各自 `BACKEND` 均为 **`UP`** | 任一池 `BACKEND` 为 `DOWN` 即对应后端层故障 |
| **6. Patroni 集群** | 恰有 **1 个 `leader` (`running`) + 1 个 `replica` (`streaming`)**，`lag=0`，两节点 `timeline` 一致 | 无 leader 或 replica 非 streaming → 转 SOP-4 |
| **7. 仲裁节点 `.14`** | `etcd-ha-ha3` 为 `Up` 且 `etcd 12379 health: {"health":"true"}` | 仲裁节点异常时集群失去容灾冗余，再挂 1 台即停写 → 转 SOP-3 |

---

## 二、日常零丢数据启停、滚动重启与计划内维护

### 2.1 一键安全运维脚本（`/home/nd/ha-ctl.sh`，首选）

`/home/nd/ha-ctl.sh` 已内建服务依赖顺序、主从优雅 Checkpoint 及排除旧 `paragateway-postgres` 的保护，**100% 不删除任何数据卷或密钥**：

```bash
# 查看全集群实时健康状态
/home/nd/ha-ctl.sh status

# 滚动重启两节点前端 Web（先重建 .17 等返回 HTTP 200 后再重建 .18，业务零中断）
/home/nd/ha-ctl.sh restart-web

# 仅重启单台故障节点的 Web 容器（示例：.17）
/home/nd/ha-ctl.sh restart-web 10.157.64.17

# 滚动重启两节点 API + Web（改完配置/密钥/License 或应用假死时用，不动 PG 和 Redis）
/home/nd/ha-ctl.sh restart-app

# 仅重启单台节点的 API + Web
/home/nd/ha-ctl.sh restart-app 10.157.64.18

# 优雅停止全集群（机房断电或整机维护前执行：逆序停止，保留全部容器与数据）
/home/nd/ha-ctl.sh stop

# 按依赖正序启动全集群（维护结束后执行，自动校验 VIP 返回 200）
/home/nd/ha-ctl.sh start

# 全集群完整零丢数据重启
/home/nd/ha-ctl.sh restart
```

### 2.2 手动分步启停命令（脱离封装脚本时使用）

#### 场景 A：仅重建单台或双台无状态应用容器（零停机）

```bash
# 仅重建 Web（--no-deps 防止触发依赖链）
ssh nd@10.157.64.17 "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate --no-deps web"
# 等待 .17 返回 200 后再动 .18
curl -sS -o /dev/null -w '%{http_code}\n' http://10.157.64.17:8000/api/system-settings/branding
ssh nd@10.157.64.18 "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate --no-deps web"

# 同时重建 API + Web（如更换了 license.lic 或修改了 .env）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate --no-deps api web"
  sleep 10
done
```

#### 场景 B：手动完整优雅【停止】全集群（严格逆序：入口 → 缓存 → 从库 → 主库 → 仲裁）

```bash
# 1. 停止双机入口代理与应用层（切断外部新写入）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose stop web api haproxy"
done

# 2. 停止 Redis 角色同步守护进程与 Redis 容器（确保 AOF 落盘）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "sudo systemctl stop patroni-redis-sync && cd /opt/paragateway-ha && sudo docker compose stop redis"
done

# 3. 先查清谁是 Replica、谁是 Leader，然后【先停 Replica，再停 Leader】（-t 30 留足 Checkpoint 落盘时间，避免触发多余选主）
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
# 示例：假设 ha2(.18) 是 Replica，ha1(.17) 是 Leader
ssh nd@10.157.64.18 "sudo docker stop -t 30 paragateway-patroni"
ssh nd@10.157.64.17 "sudo docker stop -t 30 paragateway-patroni"

# 4. 最后停止三节点 ParaGateway 自建 etcd（绝不触碰 .14 的 K8s 2379！）
ssh nd@10.157.64.17 "sudo docker stop -t 15 etcd-ha-ha1"
ssh nd@10.157.64.18 "sudo docker stop -t 15 etcd-ha-ha2"
ssh nd@10.157.64.14 "sudo docker stop -t 15 etcd-ha-ha3"
```

#### 场景 C：手动完整【启动】全集群（严格正序：仲裁 → 数据库 → 缓存 → 代理与应用）

```bash
# 1. 最先启动三节点 ParaGateway 自建 etcd
ssh nd@10.157.64.17 "sudo docker start etcd-ha-ha1"
ssh nd@10.157.64.18 "sudo docker start etcd-ha-ha2"
ssh nd@10.157.64.14 "sudo docker start etcd-ha-ha3"
sleep 3

# 2. 锁死旧单机 paragateway-postgres，启动双机 Patroni
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "sudo docker update --restart=no paragateway-postgres 2>/dev/null || true; sudo docker stop paragateway-postgres 2>/dev/null || true; sudo docker start paragateway-patroni"
done
sleep 8
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"

# 3. 启动 Redis 与 patroni-redis-sync
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d redis && sudo systemctl start patroni-redis-sync"
done
sleep 3

# 4. 显式指定服务名启动 HAProxy + API + Web 与 Keepalived（绝对不要包含 postgres！）
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d haproxy api web && sudo systemctl start keepalived"
done

# 5. 验证 VIP 入口端到端 HTTP 200
curl -i http://10.157.64.240:8080/api/system-settings/branding
```

### 2.3 计划内单台物理机重启/维护零中断 SOP

当需要对某台网关宿主机（例如 `.17`）做内核升级、硬件维护或计划内 `reboot` 时，按以下步骤可将业务影响降至接近 **0 秒**：

```bash
# 1. 维护前先做一次即时在线热备，留好安全兜底
/home/nd/backup-paragateway.sh

# 2. 检查当前 Patroni 主从分布，确认对端从库处于 streaming 且 Lag=0
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"

# 3. 若待维护机（如 ha1/.17）当前是 Leader，先做计划内无损主从切换（Switchover）到 ha2(.18)
#    按交互提示输入目标候选节点 ha2、立即切换 now、确认 y（耗时约 2~5 秒，零丢数据）
ssh -t nd@10.157.64.17 "sudo docker exec -it paragateway-patroni patronictl -c /etc/patroni/patroni.yml switchover"

# 4. 确认 ha2 已成新 Leader，且 .18 Redis 已在 2s 内自动升为 master
ssh nd@10.157.64.18 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
ssh nd@10.157.64.18 'RP=$(sudo grep "^REDIS_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-); sudo docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning INFO replication | grep -E "role:|connected_slaves:"'

# 5. 若 VIP 当前在待维护机 .17 上，平滑停掉 .17 的 keepalived 使 VIP 提前切往 .18
ssh nd@10.157.64.17 "sudo systemctl stop keepalived"
curl -sS -o /dev/null -w 'VIP HTTP=%{http_code}\n' http://10.157.64.240:8080/api/system-settings/branding

# 6. 安全停止待维护机 .17 上的容器并执行关机/重启
ssh nd@10.157.64.17 "cd /opt/paragateway-ha && sudo docker compose stop web api haproxy && sudo systemctl stop patroni-redis-sync && sudo docker compose stop redis && sudo docker stop -t 30 paragateway-patroni && sudo docker stop -t 15 etcd-ha-ha1"
# 现在可安全执行 reboot / 硬件维护

# 7. 待维护机开机后，等待约 30 秒，检查全自动自启归队状态（应看到 ha1 以 Replica streaming lag=0 归队）
/home/nd/ha-ctl.sh status
ssh nd@10.157.64.18 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
```

### 2.4 核心组件专项巡检命令速查

```bash
# ── 1. Patroni / PG18 巡检 ──
sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list
curl -i http://127.0.0.1:8008/master                         # 200=主库, 503=从库
curl -s http://127.0.0.1:8008/cluster | python3 -m json.tool # 完整集群 JSON（含 lag/timeline）
sudo docker exec paragateway-patroni psql -U paragateway -d postgres -c \
  "SELECT client_addr, state, sent_lsn, replay_lsn, replay_lag FROM pg_stat_replication;"
sudo docker exec paragateway-patroni psql -U paragateway -d postgres -c \
  "SELECT slot_name, active, pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained_wal FROM pg_replication_slots;"

# ── 2. 三节点自建 etcd (12379) 巡检 ──
for ip in 10.157.64.17 10.157.64.18 10.157.64.14; do
  echo -n "$ip -> "; curl -s --max-time 2 http://$ip:12379/health; echo ""
done
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint status -w table"

# ── 3. HAProxy 后端与配置重载 ──
curl -s "http://127.0.0.1:8404/;csv" | cut -d, -f1,2,18,37,38 | column -s, -t
# 注意：修改 haproxy.cfg 后因单文件 bind mount 必须强制重建才生效：
cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate haproxy

# ── 4. Redis 主从与同步守护进程 ──
RP=$(sudo grep '^REDIS_PASSWORD=' /opt/paragateway-ha/.env | cut -d= -f2-)
sudo docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning INFO replication | grep -E "role:|master_host:|master_link_status:|connected_slaves:"
sudo docker run --rm --network host redis:7-alpine redis-cli -h 127.0.0.1 -p 6380 -a "$RP" --no-auth-warning INFO replication | grep -E "role:|connected_slaves:"
sudo systemctl status patroni-redis-sync --no-pager
sudo journalctl -u patroni-redis-sync -n 30 --no-pager

# ── 5. Keepalived 与 VIP ──
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== $ip ==="
  ssh nd@$ip "systemctl is-active keepalived; ip -4 addr show bond0 | grep 10.157.64.240 || echo 'VIP 未在本机'; /etc/keepalived/scripts/check_web.sh && echo 'check_web=OK' || echo 'check_web=FAIL'"
done
```

---

## 三、在线数据备份与灾难恢复 SOP

### 3.1 自动热备机制与手动触发

跳板机（`10.157.64.14`）已通过 `nd` 用户 `crontab` 配置**每日凌晨 `02:30` 自动在线热备**（脚本 `/home/nd/backup-paragateway.sh`）：
- **零停机不锁表**：自动探测 `:8008/master` 找到当前 Leader，使用 `pg_dump -U paragateway -Fc model_dispatch_center` 生成自定义压缩归档；
- **双重完整性校验**：校验文件大小 `>= 4096 bytes` 且远程执行 `pg_restore -l` 确认归档目录完整可读后，才由 `.tmp` 原子重命名为正式 `.dump`；
- **配置与密钥同备**：同步打包当前主节点的 `/opt/paragateway-ha/.env`、`conf/`、`data/web-keys` 为 `paragateway-conf-keys-*.tar.gz`（权限 `600`）；
- **安全滚动保留**：仅在本次备份全部成功后，才清理超过 **3 天**的过期备份文件。

```bash
# 查看定时任务
crontab -l

# 重大变更前随时手动触发一次完整热备
/home/nd/backup-paragateway.sh

# 查看备份文件列表与日志
ls -lh /home/nd/backups/paragateway/
tail -n 30 /home/nd/backups/paragateway/backup.log
```

### 3.2 数据库完整恢复标准 SOP（防止写入冲突）

> [!WARNING]
> `pg_restore --clean --if-exists` 会删除并重建同名数据库表对象！执行前**必须先备份当前现场并暂停业务写入**，且恢复会自动通过流复制同步到从库。

```bash
# 第 1 步：确认要恢复的备份文件完整可读
DUMP_FILE="/home/nd/backups/paragateway/paragateway-db-YYYYMMDD-HHMMSS.dump"
ssh nd@10.157.64.17 "sudo docker exec -i paragateway-patroni pg_restore -l | head -n 20" < "$DUMP_FILE"

# 第 2 步：恢复前先给当前数据库留一份应急快照（防止误恢复无法反悔）
/home/nd/backup-paragateway.sh

# 第 3 步：暂停两台节点的 Web 与 API，避免恢复期间产生并发写入或锁表冲突
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose stop web api"
done

# 第 4 步：流式恢复至当前 Patroni 主库（通过 .17 本机 HAProxy :5433 自动路由到唯一真主库）
cat "$DUMP_FILE" | ssh nd@10.157.64.17 '
  PGPW=$(sudo grep "^PG_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-)
  sudo docker run --rm -i --network host -e PGPASSWORD="$PGPW" postgres:18 \
    pg_restore -h 127.0.0.1 -p 5433 -U paragateway -d model_dispatch_center --clean --if-exists --no-owner
'

# 第 5 步：重新拉起双节点 API 与 Web（显式指定服务名！）并验证 VIP 与从库复制
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d api web"
done
/home/nd/ha-ctl.sh status
```

### 3.3 配置与 Web 登录密钥恢复

```bash
# 如需恢复某节点被误删的 .env、conf 或 web-keys（替换目标节点 IP 与归档名）
CONF_TAR="/home/nd/backups/paragateway/paragateway-conf-keys-YYYYMMDD-HHMMSS.tar.gz"
cat "$CONF_TAR" | ssh nd@10.157.64.17 "sudo tar xzf - -C /opt/paragateway-ha && sudo chmod 600 /opt/paragateway-ha/.env && sudo chown -R 999:999 /opt/paragateway-ha/data/web-keys"
# 恢复后滚动重建受影响节点应用
/home/nd/ha-ctl.sh restart-app 10.157.64.17
```

---

## 四、5 分钟黄金故障分诊与一步一步排障 SOP

### 4.1 5 分钟黄金分诊决策树与症状快速索引

当接到业务告警或用户反馈异常时，**切忌盲目重启容器或直接重启服务器**。严格按照下方决策树从入口层逐层向下钻取，通常 **3 分钟内即可精准锁定根因层**。

![ParaGateway 高可用集群 · 5 分钟黄金故障分诊决策树](diagrams/04-troubleshooting-decision-tree.jpg)

#### 第 0 步：一条组合命令采集全集群诊断快照（跳板机执行）

```bash
# 1. 全局体检（VIP / Keepalived / 容器 / HAProxy / Patroni / etcd）
/home/nd/ha-ctl.sh status

# 2. 补充采集：三机磁盘容量 + etcd Raft 详情 + 双机 Redis 角色 + 系统错误日志摘要
for ip in 10.157.64.17 10.157.64.18 10.157.64.14; do
  echo "====== [$ip] 磁盘与 host-docker ======"
  ssh nd@$ip "df -h / /opt /data 2>/dev/null | sort -u; systemctl is-active containerd host-docker"
done
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint status -w table" 2>/dev/null || echo "etcdctl 不可达"
```

#### 常见外部症状 → 专项 SOP 快速跳转表

| 外部现象 / 用户反馈 | 第一步先看什么 | 跳转章节 |
| :--- | :--- | :--- |
| 浏览器访问 `10.157.64.240:8080` **完全连不上 / Connection refused / 超时** | 两台节点谁持有 `bond0:vip`、Keepalived 与 `check_web.sh` | **[SOP-1](#42-sop-1接入层-vip-故障vip-丢失--双-vip-脑裂--频繁抖动)** |
| 页面返回 **HTTP 503 / 502 / 500** | HAProxy `:8404/;csv` 三个后端池谁 `DOWN` | **[SOP-2](#43-sop-2代理与应用层故障503502webapi-异常admin-锁定license)** |
| 登录报 **「账号已被锁定，请 30 分钟后再试」** 或登录态频繁失效 | `AspNetUsers` 表 / `data/web-keys` 属主 / VIP 是否抖动 | **[SOP-2](#43-sop-2代理与应用层故障503502webapi-异常admin-锁定license)** |
| 接口大面积报错 **数据库不可用 / 只读**，且 `pg-primary` 全 `DOWN` | 先查 3 节点 etcd `:12379/health` 存活数，再查 `patronictl list` | **[SOP-3](#44-sop-3etcd-仲裁集群故障失多数派--12379-端口冲突--k8s-隔离)** / **[SOP-4](#45-sop-4patroni-与-postgresql-18-故障无主--拒切--抢-5432--复制断--磁盘满)** |
| 接口报 **Redis `READONLY` / 超时**，`redis-primary` 全 `DOWN` | 先确认 Patroni 是否有 Leader，再查 `patroni-redis-sync` 与 Redis 角色 | **[SOP-5](#46-sop-5redis-7-主从异常与双从死锁)** |
| 物理机重启后大批容器 **`Exited (255)`**，或同机 Sealos K8s Pod 网络断连 | 查 `host-docker.service`、`containerd.service` 与 `DOCKER-USER` iptables | **[SOP-6](#47-sop-6宿主机重启后容器-exited-255-与-sealos-k8s-混部冲突)** |
| **整机房断电 / 双网关机同时宕机**后拉起 | 严格按依赖正序冷启并防旧 PG 抢端口 | **[SOP-7](#48-sop-7双网关机同时宕机--机房整体断电恢复-sop)** |

---

### 4.2 SOP-1：接入层 VIP 故障（VIP 丢失 / 双 VIP 脑裂 / 频繁抖动）

#### 1. 现象
- 访问 `http://10.157.64.240:8080` 超时或 `Connection refused`，但直接访问 `http://10.157.64.17:8080` 或 `.18:8080` 正常；
- 页面隔几分钟突然断流重连（VIP 在 `.17` 和 `.18` 间来回抖动）；
- 本地执行 SSH 隧道报 `WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!`。

#### 2. 分步诊断命令
```bash
# 第 1 步：核查两台节点的 VIP 绑定、Keepalived 状态与近期漂移日志
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== $ip ==="
  ssh nd@$ip "
    systemctl is-active keepalived
    ip -4 addr show bond0 | grep 10.157.64.240 || echo '未挂载 VIP'
    sudo journalctl -u keepalived -n 20 --no-pager
  "
done

# 第 2 步：手工跑一次穿透探活脚本，测量实际耗时与返回码
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== $ip check_web.sh ==="
  ssh nd@$ip "
    curl -sS -o /dev/null -w '8080 -> code=%{http_code} time=%{time_total}s\n' http://127.0.0.1:8080/api/system-settings/branding
    curl -sS -o /dev/null -w '8000 -> code=%{http_code} time=%{time_total}s\n' http://127.0.0.1:8000/api/system-settings/branding
    sudo /etc/keepalived/scripts/check_web.sh && echo '脚本退出码: 0 (健康)' || echo '脚本退出码: 1 (失败)'
  "
done

# 第 3 步：若怀疑双机同时持有 VIP（脑裂），在两台同时抓 VRRP 协议包（IP protocol 112）
ssh nd@10.157.64.17 "sudo timeout 5 tcpdump -nn -i bond0 vrrp"
```

#### 3. 判据与根因定位
- **两台都无 VIP**：两台 `keepalived` 都停了，或网卡名不是 `bond0`。
- **两台同时持有 VIP（脑裂）**：`tcpdump` 看不到对端 VRRP 包，通常是宿主机防火墙/iptables 或交换机禁用了组播 `224.0.0.18` / IP 协议 `112`。
- **VIP 频繁来回漂移**：`curl` 看到 `time_total` 接近或超过 `0.8s`（`check_web.sh` 的 `--max-time 0.8` 触发超时扣 30 分），或 `.17` 短暂抖动恢复后因未配 `nopreempt` 主动抢回 VIP。
- **SSH 报 `REMOTE HOST IDENTIFICATION HAS CHANGED`**：误对浮动 VIP `10.157.64.240` 执行了 `ssh` 登录。

#### 4. 分步修复
- **情况 A（Keepalived 停止）**：
  ```bash
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "sudo systemctl enable --now keepalived"
  done
  ```
- **情况 B（`check_web.sh` 权限或内容异常，Keepalived 报错拒跑脚本）**：
  ```bash
  # Keepalived 开启了 enable_script_security，脚本属主必须为 root 且非 group/other 可写
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "sudo chown root:root /etc/keepalived/scripts/check_web.sh && sudo chmod 755 /etc/keepalived/scripts/check_web.sh && sudo systemctl restart keepalived"
  done
  ```
- **情况 C（高负载下 `0.8s` 探活超时导致 VIP 抖动）**：
  先按 SOP-2/SOP-4 排查数据库或 API 慢查询；若属正常负载峰值，可将两节点 `/etc/keepalived/scripts/check_web.sh` 中 `--max-time 0.8` 放宽至 `1.8`、`--connect-timeout 0.5` 放宽至 `1.0`，并在 `keepalived.conf` 中同步把 `timeout 2` 调为 `3`、`fall 2` 调为 `3`，再逐台 `sudo systemctl reload keepalived`。
- **情况 D（双 VIP 脑裂，组播 VRRP 被拦）**：
  在两台宿主机放行 VRRP：`sudo iptables -I INPUT -i bond0 -p vrrp -j ACCEPT`；若物理交换机彻底禁组播，可在 `keepalived.conf` 的 `vrrp_instance VI_1` 中改用单播（`unicast_src_ip` + `unicast_peer`）。
- **情况 E（SSH 主机密钥变化告警）**：
  不要 SSH 登录 `.240`，改用本地端口转发命令 `ssh -CN -p 8232 -L 8080:10.157.64.240:8080 nd@211.143.159.218`。

#### 5. 恢复校验
```bash
# 确认全集群恰好只有 1 台节点挂载 VIP，且 VIP 端到端返回 200
for ip in 10.157.64.17 10.157.64.18; do
  echo -n "$ip: "; ssh nd@$ip "ip -4 addr show bond0 | grep -o '10\.157\.64\.240' || echo '无'"
done
curl -i http://10.157.64.240:8080/api/system-settings/branding
```

---

### 4.3 SOP-2：代理与应用层故障（503/502、Web/API 异常、admin 锁定、License）

#### 1. 现象
- VIP 返回 `503 Service Unavailable`、`502 Bad Gateway` 或 `500 Internal Server Error`；
- HAProxy 监控页中 `gateway_nodes` 单边或双边 `DOWN`；
- 管理员登录提示「账号已被锁定，账号: admin 请 30 分钟后再试」；
- 提示未授权/License 异常，或用户频繁被踢出要求重新登录。

#### 2. 分步诊断命令
```bash
# 第 1 步：查看两台 HAProxy 全部后端状态与精确健康检查码（第 37 列 check_status，第 38 列 check_code）
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== HAProxy [$ip] ==="
  ssh nd@$ip "curl -s 'http://127.0.0.1:8404/;csv' | cut -d, -f1,2,18,37,38 | column -s, -t"
done

# 第 2 步：绕过 HAProxy，逐层直连每台节点的 Web (:8000) 和 API (:5000/health)
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== App Direct [$ip] ==="
  ssh nd@$ip "
    echo -n 'API /health: '; curl -sS -w ' (HTTP %{http_code})\n' --max-time 3 http://127.0.0.1:5000/health
    echo -n 'Web /branding: '; curl -sS -o /dev/null -w 'HTTP %{http_code}\n' --max-time 3 http://127.0.0.1:8000/api/system-settings/branding
    echo -n 'Web /: '; curl -sS -o /dev/null -w 'HTTP %{http_code}\n' --max-time 3 -H 'Host: localhost' http://127.0.0.1:8000/
  "
done

# 第 3 步：查看故障节点的容器日志（将 IP 替换为异常节点）
ssh nd@10.157.64.17 "sudo docker logs --tail 60 paragateway-api"
ssh nd@10.157.64.17 "sudo docker logs --tail 60 paragateway-web"
ssh nd@10.157.64.17 "sudo docker logs --tail 40 paragateway-haproxy"
```

#### 3. 判据解码表（HAProxy `check_status`）

| HAProxy 状态码 | 含义 | 精准根因方向 |
| :--- | :--- | :--- |
| `L7OK` + `200` | 应用全链路健康 | 正常 |
| `L4CON` | TCP 连接被拒（Connection Refused） | 目标 `paragateway-web` 容器停机、崩溃重启中，或被未停用的旧 `watchdog` 停掉了 |
| `L4TOUT` / `L7TOUT` | 连接或响应超时 | 对端网络不通（防火墙拦 8000）、Web/API 进程假死或数据库连接池打满 |
| `L7STS` + `502` | Web 活着，但 YARP 连不上本机 `api:5000` | 查本机 `paragateway-api` 容器状态与日志 |
| `L7STS` + `503` / `500` | API 收到请求但报错 | 立即看上文 `pg-primary` 与 `redis-primary` 是否 `DOWN`（若是则转 SOP-3/4/5），否则看 `docker logs paragateway-api` 异常堆栈 |

#### 4. 分步修复（按具体子场景）

- **子场景 A：单节点 Web/API 进程偶发异常或配置刚改完未生效**
  ```bash
  # 零停机滚动重建受影响节点的 API + Web
  /home/nd/ha-ctl.sh restart-app 10.157.64.17
  ```
- **子场景 B：修改了 `/opt/paragateway-ha/conf/haproxy/haproxy.cfg` 但不生效**
  ```bash
  # 单文件 bind mount 覆盖后 HAProxy 不会自动重载，必须 --force-recreate
  ssh nd@10.157.64.17 "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate haproxy"
  ```
- **子场景 C：管理员登录报「账号已被锁定，请 30 分钟后再试」**
  ```bash
  # 自动定位当前 Patroni 主库 (pg_is_in_recovery = f) 并立即解锁 admin 账号
  for ip in 10.157.64.17 10.157.64.18; do
    inrec=$(ssh nd@$ip "sudo docker exec paragateway-patroni psql -U paragateway -d model_dispatch_center -tAc 'SELECT pg_is_in_recovery()'" 2>/dev/null | tr -dc 'tf')
    if [ "$inrec" = "f" ]; then
      echo "在当前主库 $ip 上解锁 admin..."
      ssh nd@$ip 'sudo docker exec paragateway-patroni psql -U paragateway -d model_dispatch_center -c "UPDATE \"AspNetUsers\" SET \"LockoutEnd\" = NULL, \"AccessFailedCount\" = 0, \"IsActive\" = true WHERE \"NormalizedUserName\" = '\''ADMIN'\'' OR \"UserName\" = '\''admin'\'' RETURNING \"UserName\", \"IsActive\", \"LockoutEnd\", \"AccessFailedCount\";"'
    fi
  done
  ```
- **子场景 D：License 校验失败 / 换机后机器码不匹配**
  ```bash
  # 1. 检查两节点 license 文件是否存在且一致
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "ls -lh /opt/paragateway-ha/conf/app/license.lic; grep LICENSE_SKIP_VALIDATION /opt/paragateway-ha/.env"
  done
  # 2. 更新新 license.lic 到两节点并滚动重启 API + Web
  for ip in 10.157.64.17 10.157.64.18; do
    scp /home/nd/license.lic nd@$ip:/tmp/license.lic
    ssh nd@$ip "sudo install -m 644 /tmp/license.lic /opt/paragateway-ha/conf/app/license.lic && rm -f /tmp/license.lic"
  done
  /home/nd/ha-ctl.sh restart-app
  ```
- **子场景 E：用户频繁掉登录态 / DataProtection 报权限错误**
  ```bash
  # 检查 data/web-keys 目录属主是否为 uid 999（非 999 会导致 Web 无法持久化密钥）
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "ls -ld /opt/paragateway-ha/data/web-keys && sudo chown -R 999:999 /opt/paragateway-ha/data/web-keys"
  done
  # 同时排查 SOP-1 确认 VIP 没有频繁漂移（双机 web-keys 独立，切节点会要求重新登录）
  ```

#### 5. 恢复校验
```bash
/home/nd/ha-ctl.sh status
# 确认两台 HAProxy 上 gateway_nodes 的 node1 和 node2 均为 UP，VIP 返回 HTTP 200
```

---

### 4.4 SOP-3：etcd 仲裁集群故障（失多数派 / 12379 端口冲突 / K8s 隔离）

#### 1. 现象
- `etcdctl endpoint health --cluster` 出现超时或报 `etcdserver: request timed out` / `no leader`；
- **最致命表现（≥2 台 etcd 宕机）**：3 节点集群丧失多数派（存活 `< 2`）→ 两台 Patroni 同时降为只读 → `pg-primary` 全 `DOWN` → 两台 Redis 同时降为从库进入“双从死锁” → `redis-primary` 全 `DOWN` → 全业务 `503`！
- **单节点异常（1 台 etcd 宕机）**：业务目前仍正常读写，但已**失去高可用冗余**，必须立即修复。

#### 2. 分步诊断命令
```bash
# 第 1 步：逐台探测 3 节点自建 etcd (:12379) 存活与容器状态
for pair in "10.157.64.17:etcd-ha-ha1" "10.157.64.18:etcd-ha-ha2" "10.157.64.14:etcd-ha-ha3"; do
  ip="${pair%%:*}"; cname="${pair##*:}"
  echo "=== $ip ($cname) ==="
  ssh nd@$ip "
    sudo docker ps -a --filter name=$cname --format '容器: {{.Names}} | {{.Status}}'
    systemctl is-active etcd-paragateway 2>/dev/null && echo 'systemd etcd-paragateway: active' || true
    curl -s --max-time 2 http://127.0.0.1:12379/health || echo '12379 不可达'
    echo ''
    sudo ss -tlnp | grep -E ':(12379|12380)[[:space:]]' || echo '12379/12380 未监听'
  "
done

# 第 2 步：查看集群成员与 Raft Leader、DB Size、告警（如 NOSPACE）
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint status -w table"
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 alarm list"

# 第 3 步：查看异常 etcd 容器日志（替换目标 IP 和容器名）
ssh nd@10.157.64.14 "sudo docker logs --tail 60 etcd-ha-ha3"
```

#### 3. 判据与根因定位
- **容器处于 `Exited` / `Created`**：被手动停掉或宿主机重启时 `host-docker` 异常（先核查 SOP-6）。
- **`12379/12380` 端口被陌生进程占用**：运行 `/home/nd/upgrade/check-etcd-conflict.sh` 排查冲突进程（**严禁动 `:2379/:2380` 上的 K8s 进程！**）。
- **`alarm list` 出现 `NOSPACE`**：etcd 后端数据库空间配额打满导致集群只读。
- **单节点磁盘故障导致 `/data/pga-ha/etcd-haX` 损坏，或 2/3 节点同时丢失数据目录**：无法直接重启加入原 Raft 集群。

#### 4. 分步修复

- **场景 A：etcd 容器只是停止了（数据完好）**
  ```bash
  # 按需拉起停止的节点（至少保证 2 台在线即可恢复多数派）
  ssh nd@10.157.64.17 "sudo docker start etcd-ha-ha1"
  ssh nd@10.157.64.18 "sudo docker start etcd-ha-ha2"
  ssh nd@10.157.64.14 "sudo docker start etcd-ha-ha3"
  # 恢复多数派后，Patroni 将在 10~30s 内自动选主，Redis 在其后 2s 自动解锁恢复！
  ```
- **场景 B：etcd 触发 `NOSPACE` 配额告警（集群只读）**
  ```bash
  # 在 .17 上执行压缩 + 碎片整理 + 解除告警（仅针对 12379 专属集群！）
  ssh nd@10.157.64.17 '
    EP="http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379"
    REV=$(sudo docker exec etcd-ha-ha1 etcdctl --endpoints=$EP endpoint status --write-out="json" | python3 -c "import sys,json; print(json.load(sys.stdin)[0][\"Status\"][\"header\"][\"revision\"])")
    sudo docker exec etcd-ha-ha1 etcdctl --endpoints=$EP compact "$REV"
    sudo docker exec etcd-ha-ha1 etcdctl --endpoints=$EP defrag
    sudo docker exec etcd-ha-ha1 etcdctl --endpoints=$EP alarm disarm
  '
  ```
- **场景 C（极端灾难恢复）：≥2 个 etcd 数据目录永久损坏，需重建全新 3 节点 etcd 集群（不丢失任何 PG 业务数据！）**
  > [!IMPORTANT]
  > **原理定心丸**：etcd 仅存储 Patroni 选主租约和集群元数据（`/db/paragateway/`），**PostgreSQL 的全部业务表都在 `/opt/paragateway-ha/data/postgres/18/docker` 中，重建 etcd 不会丢失业务数据！**
  ```bash
  # 1. 先优雅停止双机应用与 Patroni（保留 PG 数据卷不动！）
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose stop web api haproxy && sudo systemctl stop patroni-redis-sync && sudo docker stop -t 30 paragateway-patroni"
  done

  # 2. 清理三节点损坏的 etcd 容器与 /data/pga-ha/etcd-ha*，重建干净的 3 节点 etcd 集群（绝不动 .14 的 2379！）
  CLUSTER="ha1=http://10.157.64.17:12380,ha2=http://10.157.64.18:12380,ha3=http://10.157.64.14:12380"
  for spec in "10.157.64.17:ha1" "10.157.64.18:ha2" "10.157.64.14:ha3"; do
    ip="${spec%%:*}"; name="${spec##*:}"
    ssh nd@$ip "
      sudo docker rm -f etcd-ha-$name 2>/dev/null || true
      sudo rm -rf /data/pga-ha/etcd-$name && sudo mkdir -p /data/pga-ha/etcd-$name
      sudo docker run -d --name etcd-ha-$name --restart unless-stopped --network host \
        -v /data/pga-ha/etcd-$name:/var/lib/etcd \
        etcd:3.5.12-0 etcd --name $name --data-dir=/var/lib/etcd \
        --listen-client-urls=http://0.0.0.0:12379 --advertise-client-urls=http://$ip:12379 \
        --listen-peer-urls=http://0.0.0.0:12380 --initial-advertise-peer-urls=http://$ip:12380 \
        --initial-cluster=\"$CLUSTER\" --initial-cluster-state=new \
        --initial-cluster-token=paragateway-ha-3n --auto-compaction-retention=1
    "
  done
  sleep 4

  # 3. 验证新 etcd 集群全部健康
  ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint health --cluster"

  # 4. 核对两台 PG 谁是原主库（没有 standby.signal 的那台即为原主库），【先起原主 Patroni，待成 Leader 后再起原备 Patroni】
  for ip in 10.157.64.17 10.157.64.18; do
    echo -n "$ip standby.signal: "; ssh nd@$ip "sudo test -f /opt/paragateway-ha/data/postgres/18/docker/standby.signal && echo '存在(原备)' || echo '无(原主)'"
  done
  # 假设 .17 是原主、.18 是原备：
  ssh nd@10.157.64.17 "sudo docker start paragateway-patroni"
  sleep 10   # 等待 .17 接管成为 Leader
  ssh nd@10.157.64.18 "sudo docker start paragateway-patroni"
  sleep 10

  # 5. 拉起其余服务并校验
  /home/nd/ha-ctl.sh start
  ```

#### 5. 恢复校验
```bash
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint status -w table"
/home/nd/ha-ctl.sh status
```

---

### 4.5 SOP-4：Patroni 与 PostgreSQL 18 故障（无主 / 拒切 / 抢 5432 / 复制断 / 磁盘满）

#### 1. 现象
- `pg-primary` 后端池 `DOWN`，API 报无法连接数据库或 `cannot execute INSERT/UPDATE in a read-only transaction`；
- `patronictl list` 显示没有 `Leader`，或者某个成员状态为 `stopped` / `start failed` / `Lag in MB` 持续攀升；
- `paragateway-patroni` 容器不断重启。

#### 2. 分步诊断命令
```bash
# 第 1 步：查看 Patroni 集群全景状态
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== Patroni [$ip] ==="
  ssh nd@$ip "
    sudo docker ps -a --format '{{.Names}}\t{{.Status}}' | grep -E 'patroni|postgres'
    sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list 2>/dev/null || echo 'patronictl 不可用'
  "
done

# 第 2 步：检查 5432 / 8008 端口占用者与 Patroni 日志
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== Port & Logs [$ip] ==="
  ssh nd@$ip "
    sudo ss -tlnp | grep -E ':(5432|8008)[[:space:]]' || echo '5432/8008 未监听'
    sudo docker logs --tail 50 paragateway-patroni
  "
done

# 第 3 步：检查磁盘空间、pg_wal 占用与复制槽积压
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== Disk & WAL [$ip] ==="
  ssh nd@$ip "
    df -h /opt/paragateway-ha/data/postgres /data
    sudo du -sh /opt/paragateway-ha/data/postgres/18/docker/pg_wal 2>/dev/null || true
    sudo docker exec paragateway-patroni psql -U paragateway -d postgres -c 'SELECT slot_name, active, wal_status, pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) AS retained FROM pg_replication_slots;' 2>/dev/null || true
  "
done
```

#### 3. 常见 5 类根因与分步修复

##### 子场景 4.5.1：旧单机 `paragateway-postgres` 被误拉起，抢占 `5432` 端口
- **判据**：`docker ps` 中 `paragateway-postgres` 为 `Up`，且 `paragateway-patroni` 日志报 `could not bind IPv4 address "0.0.0.0": Address already in use`（端口 5432）。
- **修复**：
  ```bash
  # 在冲突节点执行（示例 .17）
  ssh nd@10.157.64.17 "
    sudo docker update --restart=no paragateway-postgres
    sudo docker stop -t 30 paragateway-postgres
    sudo docker restart paragateway-patroni
  "
  sleep 8
  ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
  ```

##### 子场景 4.5.2：主库已宕机，但从库因 `Lag > 1MB` 拒绝自动升主
- **判据**：etcd 多数派（2/3）健康，但日志显示 `does not have lock` 且 `not healthy enough for leader race` / `lag exceeds maximum_lag_on_failover (1048576)`。
- **修复**：
  1. 首先确认原主库确实无法在短时间内恢复（如果原主很快能起，先起原主可实现零丢数据）。
  2. 若确认原主物理损坏必须立即恢复业务，在存活从库节点执行**人工强制提升**（知悉会有 >1MB 异步事务丢失）：
     ```bash
     # 在存活的备节点执行（示例 ha2/.18）
     ssh -t nd@10.157.64.18 "sudo docker exec -it paragateway-patroni patronictl -c /etc/patroni/patroni.yml failover --candidate ha2 --force"
     ```
  3. 提升完成后检查 `:8008/master` 返回 `200`，`patroni-redis-sync` 将在 2 秒内自动跟进提主。

##### 子场景 4.5.3：从库流复制中断、`pg_rewind` 失败或 WAL 已被主库清理
- **判据**：主库 `Leader running` 正常，但从库停留在 `stopped` / `start failed`，日志出现 `requested WAL segment ... has already been removed` 或 `pg_rewind failed`。
- **修复**（在线重建从库，**主库业务全程零中断**）：
  ```bash
  # 确认主库健康后，在主库或从库上使用 patronictl reinit 重做故障从库（示例：重做 ha1，按提示确认 y）
  ssh -t nd@10.157.64.18 "sudo docker exec -it paragateway-patroni patronictl -c /etc/patroni/patroni.yml reinit paragateway ha1"

  # 持续观察进度直至状态变为 streaming 且 Lag in MB 归 0
  watch -n 2 "ssh nd@10.157.64.18 'sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list'"
  ```
- 若 `reinit` 因目录权限卡住，检查并修正数据目录属主为 `999:999`：
  ```bash
  ssh nd@10.157.64.17 "sudo chown -R 999:999 /opt/paragateway-ha/data/postgres"
  ```

##### 子场景 4.5.4：磁盘空间写满或 WAL 异常暴涨
- **判据**：`df -h` 显示 `/opt` 或 `/data` 使用率达到 `95%~100%`，PG 日志报 `No space left on device`。
- **修复**：
  1. 先清理无风险空间止血（Docker 悬空镜像/临时文件、过旧日志，**绝不可手工 `rm` 删除 `pg_wal` 内文件！**）：
     ```bash
     # 检查大文件分布
     sudo du -h --max-depth=2 /opt/paragateway-ha /data | sort -hr | head -n 20
     # 清理未使用的容器构建缓存/悬空对象（不加 -a，避免误删离线基础镜像！）
     sudo docker system df
     ```
  2. 检查是否存在**废弃的不活跃复制槽**（`active = f` 且 `retained` 很大），尤其是升级前遗留的旧槽 `standby_node2`：
     ```bash
     # 仅删除确认不再使用的僵尸槽（先确认 slot_name，绝不删当前存活备库的槽！）
     sudo docker exec paragateway-patroni psql -U paragateway -d postgres -c \
       "SELECT slot_name, active, wal_status FROM pg_replication_slots;"
     # 如发现历史残留且 active=f 的旧槽（如 standby_node2）：
     sudo docker exec paragateway-patroni psql -U paragateway -d postgres -c \
       "SELECT pg_drop_replication_slot('standby_node2');"
     # 触发一次 Checkpoint 让 PostgreSQL 安全自动回收不再需要的 WAL
     sudo docker exec paragateway-patroni psql -U paragateway -d postgres -c "CHECKPOINT;"
     ```
  3. 排查 `/dev/shm`：若并行查询报错 `could not resize shared memory segment "/PostgreSQL.xxx": No space left on device`，说明复杂 SQL 触发了 `--shm-size=2g` 上限，需排查慢 SQL 或在维护窗口调大 Patroni 容器 `--shm-size=4g`。

##### 子场景 4.5.5：PG 启动报内存不足 OOM（多见于新部署的低配测试机）
- **判据**：`dmesg -T | grep -i oom` 命中 `postgres`，或日志报 `Cannot allocate memory`（因模板默认 `shared_buffers: 10GB`）。
- **修复**：使用 `patronictl edit-config` 动态下调 DCS 配置或调低 `/opt/paragateway-ha/conf/patroni/patroni.yml` 中的 `shared_buffers`（约物理内存 25%）与 `effective_cache_size`（约物理内存 50%~60%），滚动重启 Patroni。

#### 4. 恢复校验
```bash
# 确认 1 Leader running + 1 Replica streaming + Lag=0 + 两节点 :5433 均可写
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
for ip in 10.157.64.17 10.157.64.18; do
  echo -n "$ip :5433 pg_is_in_recovery="
  ssh nd@$ip 'PGPW=$(sudo grep "^PG_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-); sudo docker run --rm --network host -e PGPASSWORD="$PGPW" postgres:18 psql -h 127.0.0.1 -p 5433 -U paragateway -d model_dispatch_center -tAc "SELECT pg_is_in_recovery()"'
done
```

---

### 4.6 SOP-5：Redis 7 主从异常与“双从死锁”

#### 1. 现象
- HAProxy `:8404/;csv` 中 `redis-primary` 的 `node1` 与 `node2` **全部为 `DOWN`**；
- API 日志报 `RedisConnectionException` 或 `READONLY You can't write against a read only replica`。

#### 2. 分步诊断命令
```bash
# 第 1 步：核查两节点的 Patroni 角色、Redis 实际主从角色与 patroni-redis-sync 守护状态
for ip in 10.157.64.17 10.157.64.18; do
  echo "=== Redis & Sync [$ip] ==="
  ssh nd@$ip '
    echo "Patroni /master HTTP: $(curl -s -o /dev/null -w "%{http_code}" --max-time 2 http://127.0.0.1:8008/master)"
    echo "patroni-redis-sync: $(systemctl is-active patroni-redis-sync)"
    RP=$(sudo grep "^REDIS_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-)
    sudo docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning INFO replication | grep -E "role:|master_host:|master_link_status:|connected_slaves:"
    sudo journalctl -u patroni-redis-sync -n 10 --no-pager
  '
done
```

#### 3. 判据与根因定位
- **双节点 Redis 均显示 `role:slave` 且互指对方，同时双节点 `Patroni /master` 均非 `200`**：典型的联动“双从死锁”——根因在 **etcd 失多数派或 Patroni 无主**，不要强行手工提 Redis，**直接转 SOP-3 / SOP-4 修复数据库主库**，一旦 Patroni 选出 Leader，Redis 会在 2 秒内自动恢复！
- **某节点 `Patroni /master = 200`，但其 Redis 仍是 `role:slave`**：`patroni-redis-sync.service` 停止、脚本权限损坏或 `.env` 中 `REDIS_PASSWORD` 不一致。
- **Redis 主节点为 `role:master`，但 HAProxy `redis-primary` 仍为 `DOWN`**：`paragateway-haproxy` 容器内的 `REDIS_PASSWORD` 环境变量与 `.env` 不一致，或 `6379` 防火墙不通。

#### 4. 分步修复
- **场景 A：`patroni-redis-sync.service` 异常停止**
  ```bash
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "sudo chmod 755 /opt/paragateway-ha/conf/redis-ha-sync.sh && sudo systemctl enable --now patroni-redis-sync"
  done
  sleep 4
  ```
- **场景 B：守护进程恢复前需紧急手动解除 Redis 只读（前提：已确认哪台是当前 Patroni Leader！）**
  ```bash
  # 仅在当前 Patroni Leader 节点（示例 .17）执行提升：
  ssh nd@10.157.64.17 'RP=$(sudo grep "^REDIS_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-); sudo docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning REPLICAOF NO ONE'
  ```
- **场景 C：HAProxy `REDIS_PASSWORD` 与当前 `.env` 不同步**
  ```bash
  for ip in 10.157.64.17 10.157.64.18; do
    ssh nd@$ip "cd /opt/paragateway-ha && sudo docker compose up -d --force-recreate haproxy"
  done
  ```

#### 5. 恢复校验
```bash
for ip in 10.157.64.17 10.157.64.18; do
  echo -n "$ip :6380 -> "
  ssh nd@$ip 'RP=$(sudo grep "^REDIS_PASSWORD=" /opt/paragateway-ha/.env | cut -d= -f2-); sudo docker run --rm --network host redis:7-alpine redis-cli -h 127.0.0.1 -p 6380 -a "$RP" --no-auth-warning INFO replication | grep -E "role:|connected_slaves:" | tr "\r\n" " "; echo ""'
done
```

---

### 4.7 SOP-6：宿主机重启后容器 `Exited (255)` 与 Sealos K8s 混部冲突

#### 1. 现象
- 宿主机意外重启或 `reboot` 后，`docker ps -a` 看到所有 ParaGateway 容器（含 `etcd-ha`、`patroni`、`haproxy` 等）全部停在 **`Exited (255)`**，未能自启；
- 或者重启后宿主机上的 Sealos Kubernetes Pod 跨节点网络突然不通。

#### 2. 分步诊断命令
```bash
# 在故障宿主机执行（例如 .17 / .18 / .14）
# 1. 检查 containerd 与 host-docker 服务状态及启动时间顺序
systemctl status containerd.service host-docker.service --no-pager

# 2. 检查 host-docker.service 单元配置是否包含防竞态参数与 DOCKER-USER 放行规则
cat /etc/systemd/system/host-docker.service

# 3. 检查 /usr/bin/docker 软链与 Docker 根目录状态
ls -l /usr/bin/docker /run/containerd/containerd.sock
sudo docker info 2>&1 | grep -E "Docker Root Dir|containerd|Cgroup"

# 4. 检查 iptables DOCKER-USER 链是否将 100.64.0.0/10 放在顶部放行
sudo iptables -L DOCKER-USER -n -v --line-numbers
```

#### 3. 判据与根因定位
- `host-docker.service` 缺少 `After=network-online.target containerd.service` 或 `ExecStart` 缺少 `--containerd=/run/containerd/containerd.sock` → 开机瞬间 `dockerd` 抢跑在 `containerd` 之前，落入空私有 containerd 导致全部容器 `Exited (255)`。
- `iptables -L DOCKER-USER` 中没有 `100.64.0.0/10 ACCEPT` 规则（且 `FORWARD` 默认策略为 `DROP`）→ 阻断了 Sealos K8s Pod 网络。
- `/usr/bin/docker` 软链丢失 → 定时脚本与远程 SSH 非交互环境找不到 `docker` 命令。

#### 4. 分步修复
```bash
# 1. 核对并修复 /etc/systemd/system/host-docker.service（对照套件内 host-docker/host-docker.service）
#    确保包含以下核心行：
#      After=network-online.target containerd.service
#      Wants=network-online.target containerd.service
#      ExecStart=/opt/host-docker/bin/dockerd --containerd=/run/containerd/containerd.sock
#      ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -s 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -s 100.64.0.0/10 -j ACCEPT'
#      ExecStartPost=-/bin/sh -c '/sbin/iptables -C DOCKER-USER -d 100.64.0.0/10 -j ACCEPT 2>/dev/null || /sbin/iptables -I DOCKER-USER 1 -d 100.64.0.0/10 -j ACCEPT'

# 2. 补建软链、重载并重启 host-docker（不影响 K8s containerd 运行中的 Pod）
sudo ln -sf /opt/host-docker/bin/docker /usr/bin/docker
sudo systemctl daemon-reload
sudo systemctl enable --now containerd.service
sudo systemctl restart host-docker.service

# 3. 回到跳板机，按依赖顺序安全拉起并校验全集群
/home/nd/ha-ctl.sh start
/home/nd/ha-ctl.sh status
```

---

### 4.8 SOP-7：双网关机同时宕机 / 机房整体断电恢复 SOP

当机房意外停电导致 `.17`、`.18`、`.14` 三台服务器全部关机再上电时，虽然每台机器都配置了开机自启，但为防止并发冷启动引起偶发退避卡滞或旧 `paragateway-postgres` 异常，恢复通电后务必执行以下核查与拉齐步骤：

```bash
# 第 1 步：确认三台服务器 SSH 均已恢复在线，且 containerd / host-docker 均已 active
for ip in 10.157.64.17 10.157.64.18 10.157.64.14; do
  echo -n "$ip -> "
  ssh nd@$ip "systemctl is-active containerd host-docker | tr '\n' ' '; echo ''"
done

# 第 2 步：等待 20 秒观察自动自愈结果
/home/nd/ha-ctl.sh status

# 第 3 步：若部分服务未自动收敛（例如 API 重试退避中、或某节点容器未拉起），直接执行零丢数据顺序拉起：
/home/nd/ha-ctl.sh start

# 第 4 步：终验 Patroni 主从、etcd 3 副本与 VIP 业务读写
ssh nd@10.157.64.17 "sudo docker exec paragateway-patroni patronictl -c /etc/patroni/patroni.yml list"
ssh nd@10.157.64.17 "sudo docker exec etcd-ha-ha1 etcdctl --endpoints=http://10.157.64.17:12379,http://10.157.64.18:12379,http://10.157.64.14:12379 endpoint health --cluster"
curl -i http://10.157.64.240:8080/api/system-settings/branding
```

---

## 五、新环境从零部署、清库重装与极端回退（Rollback）

### 5.1 新机器交付前置准备与参数替换清单

将 `paragateway-ha-deploy-kit/` 部署至一套全新服务器时，需依次完成以下准备：

1. **补齐 5 个离线镜像包**（从原跳板机 `/home/nd/` 拷贝至套件对应空目录）：
   - `paragateway-ha-20261124/images/`：`infra.tar`（540MB）、`modelapi-api.tar`（120MB）、`modelapi-web.tar`（157MB）
   - `upgrade/images/`：`etcd-3.5.12.tar.gz`（55MB）、`patroni-pg18-20261127.tar.gz`（194MB）
2. **校验物理内存并按需调整 PG18 参数**：
   - `upgrade/ha-patroni/patroni.yml.template` 默认配置 `shared_buffers: 10GB`、`effective_cache_size: 40GB`（适合 ≥64GB 内存生产机）。若新机内存为 16GB/32GB，部署前先调整该模板（推荐 `shared_buffers` 取内存 25%、`effective_cache_size` 取 60%）。
3. **准备 Docker 与 Keepalived**：
   - 若新机与 K8s 混部，按 `host-docker/host-docker.service` 与 `daemon.json` 部署隔离 Docker，建软链 `sudo ln -sf /opt/host-docker/bin/docker /usr/bin/docker`；
   - 按 `keepalived/node1-master/` 与 `node2-backup/` 配置两台节点，**务必替换**：网卡名（`bond0` → 实际网卡）、VIP（`10.157.64.240/24` → `<VIP_IP>/24`）、`virtual_router_id`（避开同网段冲突），并建议把节点 2 的 `router_id` 修正为 `web_backup`；部署 `/etc/keepalived/scripts/check_web.sh`（`chmod 755`, `root:root`）并 `systemctl enable --now keepalived`。
4. **放通安全组/防火墙端口**：
   - 节点 ↔ 节点：TCP `22`、`5432`、`6379`、`8000`、`8008`、`12379`、`12380` + IP 协议 `112`（VRRP）
   - 仲裁节点 ↔ 网关节点：TCP `12379`、`12380`
   - 外部/客户端 → VIP：TCP `8080`
5. **准备 License 与 SSH 免密**：有效 `license.lic`（若机器码变更需重新签发），管理机到三节点配置免密 SSH 及免密 `sudo -n`。
6. **替换运维脚本 IP 变量**：把 `ops-scripts/` 下 `ha-ctl.sh`、`stop-all-paragateway.sh`、`backup-paragateway.sh` 拷到管理机后，修改脚本顶部的 `NODE1`、`NODE2`、`ETCD3`、`VIP`、`SSH_USER` 变量，并添加每日 `02:30` 热备 `crontab`。

### 5.2 全新部署 / 彻底清库重装命令（仅限空环境或测试清库！）

> [!CAUTION]
> 以下第 1 步 `--purge` 会**永久删除全部业务数据库、Redis 与密钥**！**严禁在有线上数据的集群执行！**

```bash
# 1. [仅测试清库/全新环境] 清理残留环境（若保留原基础部署仅重跑 upgrade.sh，去掉 --purge）
/home/nd/stop-all-paragateway.sh --purge

# 2. 执行基础双机离线部署（先跑 ./preflight.sh 只读自检通过后再执行 deploy.sh）
cd /home/nd/paragateway-ha-20261124
./preflight.sh --nodes 10.157.64.17,10.157.64.18 --user nd --port 8080 --license /home/nd/license.lic
./deploy.sh \
  --nodes 10.157.64.17,10.157.64.18 \
  --user nd \
  --lb-node 1 \
  --port 8080 \
  --license /home/nd/license.lic

# 3. 执行全链路零单点 HA 原地升级（自动拉起 3 节点 etcd + Patroni + Redis HA + 双机 HAProxy + VIP 对齐）
cd /home/nd/upgrade
./upgrade.sh \
  --nodes 10.157.64.17,10.157.64.18 \
  --etcd-third 10.157.64.14 \
  --user nd \
  --lb-node 10.157.64.17

# 4. 验收并添加每日 02:30 自动在线热备
/home/nd/ha-ctl.sh status
(crontab -l 2>/dev/null; echo "30 2 * * * /home/nd/backup-paragateway.sh >> /home/nd/backups/paragateway/backup.log 2>&1") | crontab -
```

### 5.3 极端情况一键回退至基础双机模式（Rollback）

若需撤销 Patroni / etcd / Redis HA 组件、退回至基础版的单主直连模式（保留全部数据卷，零丢数据）：

```bash
# 1. 回退前先做一次热备
/home/nd/backup-paragateway.sh

# 2. 执行一键回退脚本
cd /home/nd/upgrade
./rollback.sh \
  --nodes 10.157.64.17,10.157.64.18 \
  --etcd-third 10.157.64.14 \
  --user nd \
  --lb-node 10.157.64.17

# 3. 【必做补丁】rollback.sh 未自动重启基础态看门狗，回退完成后必须手动在两台节点重新启用：
for ip in 10.157.64.17 10.157.64.18; do
  ssh nd@$ip "sudo touch /opt/paragateway-ha/.watchdog-enabled && sudo systemctl enable --now paragateway-watchdog"
done
```

> [!NOTE]
> **回退至基础态后的运维差异提醒**：
> - 数据库变回直跑 `paragateway-postgres`（不再有 Patroni/etcd 自动选主），入口退回单节点 HAProxy；
> - 如基础态下主库节点宕机，需人工确认旧主已停机隔离后，在**从库节点**执行：
>   `cd /opt/paragateway-ha && sudo CONFIRM_FAILOVER=YES_I_CONFIRMED_NODE1_IS_ISOLATED ./failover.sh`
> - 故障机修好后必须第一时间停掉其容器（防双主），再在其上执行 `sudo ./rejoin-as-standby.sh` 清库重建从库并加回负载池。

---

## 六、周期巡检计划与故障恢复签收清单

### 6.1 推荐例行巡检周期表

| 周期 | 巡检内容 | 执行命令 | 告警 / 处理阈值 |
| :--- | :--- | :--- | :--- |
| **每日** | 全集群健康体检 + 凌晨热备核查 | `/home/nd/ha-ctl.sh status`<br>`tail -n 10 /home/nd/backups/paragateway/backup.log` | VIP 非 200、任一后端池 `DOWN`、当日备份缺失或报错 |
| **每周** | Patroni 复制延迟/时间线、etcd DB 体积与告警、宿主机磁盘 | `patronictl list`<br>`etcdctl endpoint status -w table`<br>`df -h / /opt /data` | `Lag in MB > 0` 持续不降、etcd DB `> 1GB`、磁盘使用率 `> 80%` |
| **每月** | 备份文件可恢复性校验 + 复制槽 WAL 积压检查 + License 到期检查 | `pg_restore -l <最新dump> >/dev/null`<br>`SELECT slot_name, active, wal_status FROM pg_replication_slots;` | `pg_restore -l` 报错、出现 `active=f` 僵尸槽、License 距到期 `< 30 天` |
| **每季度** | 计划内无损主备演练（`patronictl switchover`）验证全链路切换 | 见第二章 2.3 节 | 切换后 Redis 未自动跟进升主或业务校验失败 |

### 6.2 重大故障处理完成后的 6 项签收清单

每次故障修复结束后，值班人员须逐条核对以下 6 项全部打勾方可宣告恢复：

- [ ] **VIP 入口正常**：`curl -i http://10.157.64.240:8080/api/system-settings/branding` 返回 `HTTP 200`，且 `.17`/`.18` 中**恰有 1 台**挂载 `10.157.64.240`。
- [ ] **双机应用与代理全活**：两台 HAProxy `:8404/;csv` 中 `gateway_nodes` 双节点均 `UP`，`pg-primary` 与 `redis-primary` 各恰有 1 个 `UP`。
- [ ] **数据库主从对称**：`patronictl list` 呈 **1 Leader (`running`) + 1 Replica (`streaming`)**，`TL` 一致，`Lag in MB = 0`，旧 `paragateway-postgres` 处于 `Exited`。
- [ ] **Redis 角色与守护正常**：Patroni Leader 机 Redis 为 `role:master` 且 `connected_slaves:1`，对端为 `role:slave` 且 `master_link_status:up`，两机 `patroni-redis-sync` 均 `active`。
- [ ] **仲裁集群三副本全绿**：`.17` / `.18` / `.14` 三个 `12379/health` 均返回 `{"health":"true"}`，且 `.14` 的 Sealos K8s 业务未受影响。
- [ ] **业务端到端读写确认**：通过 SSH 隧道登录管理台完成一次实际查询/配置读写验证，并在重大修复后补做一次 `/home/nd/backup-paragateway.sh`。
