# ParaGateway 双机负载均衡 · 离线部署包

> 版本 20261124-1 · 网关镜像 catl-v2.5 · PostgreSQL 18 · Redis 7 · HAProxy 3.2  
> 2026-11-24 在 10.0.21.239 / 10.0.22.163 上完成部署与故障演练，实测数据见第 8 节

## 1. 架构

```text
                      客户端
                        │  http://<主库节点IP>:8080
                        ▼
                 HAProxy（运行在主库所在节点）
                   ┌─────┴─────┐
              node1:8000    node2:8000
                 │             │
            Web + API      Web + API        ← 两节点各跑一套完整应用，同时对外服务
                 │             │
                 └──────┬──────┘
                        ▼
        节点 1: PostgreSQL 主库 / Redis 主库   ◄── 流复制 ── 节点 2: PostgreSQL 从库 / Redis 从库
```

| 组件 | 说明 |
| --- | --- |
| **HAProxy** | 对外唯一入口。按来源 IP 做会话粘滞（Blazor Server 的电路状态在进程内存，同一用户必须落同一节点），并做 HTTP 健康检查，故障节点自动摘除 |
| **Web + API** | 每个节点一套。Web 容器本身是网关入口（YARP 反代 `/v1` `/api` 到本节点 API） |
| **PostgreSQL / Redis** | 主从异步复制。**两个节点的应用平时都连主库** |
| **看门狗** | 每节点一个 systemd 服务：API 不健康时停掉本节点 Web，让 HAProxy 能摘除；API 恢复后自动拉起 |

**为什么两个节点的应用都连主库**：API 启动时要执行数据库迁移和种子写入，连只读从库会直接启动失败。所以从库平时不承载流量，只是故障切换的候补。

**LB 跟着主库走**：应用必须连主库，HAProxy 也放在主库所在节点。故障切换时 LB 随之移动；对外入口地址会变。

## 2. 文件清单

```text
gateway-ha/
├── deploy.sh                      一键部署入口（在运维机上执行）
├── failover.sh                    故障切换：在【从库】上执行，提升为主库
├── rejoin-as-standby.sh           回切：在【修复的节点】上执行，重建为从库并回到负载池
├── uninstall.sh                   卸载（每节点执行；会收回集群互信密钥）
├── lib/                           deploy.sh 使用的函数库与远端辅助脚本
├── ha/                            配置模板：compose、haproxy.cfg、postgresql 主/从、pg_hba、看门狗
├── images/                        离线镜像（816M）
│   ├── modelapi-api.tar           网关 API（catl-v2.5）   119M
│   ├── modelapi-web.tar           网关 Web（catl-v2.5）   157M
│   └── infra.tar                  postgres:18 redis:7-alpine haproxy:3.2-alpine busybox:1.36  539M
├── SHA256SUMS
└── README.md                      本文件
```

许可证 `license.lic` **不在包内**（客户专属，现场保留），部署时用 `--license` 指定。

## 3. 前置条件

**节点**（两台）：Linux x86_64，Docker 20.10+ 及 compose 插件，已装 Docker 的用户免 sudo 可用。

**运维机 → 节点**：能免密 SSH 到两台节点；节点上的部署用户有免密 sudo。

> 部署脚本**只支持免密**，不接受密码参数。新节点先配好免密：
> ```bash
> ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519     # 运维机上，已有则跳过
> ssh-copy-id ubuntu@<节点IP>                            # 两台都执行
> ```

**网络**（安全组 / ACL 放行）：

| 方向 | 协议/端口 | 用途 |
| --- | --- | --- |
| 任意 → 两节点 | TCP 8000 | HAProxy 探测后端 Web |
| 节点 ↔ 节点 | TCP 5432、6379 | 数据库复制、从库节点应用连主库 |
| 任意 → 主库节点 | TCP 8080 | 对外入口 |
| 节点 → 对端 | TCP 22 | 回切时推送负载均衡配置 |

**端口**：两节点的 5000、5432、6379、8000，以及 LB 节点的 8080、8404 必须空闲。

**磁盘**：每节点预留 **3G 以上**可用。实测占用约 2GB：镜像在 Docker 中约 970MB（共享层已去重），部署目录约 900MB（其中离线镜像包 816MB，导入后可手动删除）。

**节点互信（由部署脚本自动配置，请知悉）**：`deploy.sh` 会生成一把集群专用 SSH 密钥装到两台节点，使它们可以互相以部署用户身份登录（该用户有免密 sudo）。这是为了让回切能自动把节点加回负载池。**任一节点被攻破等于两台都失守。** 如不可接受，部署后可在两台节点上删除 `~/.ssh/paragateway-ha*` 和 `authorized_keys` 里带 `paragateway-ha-cluster` 注释的那一行；之后回切的最后一步需按脚本提示手工完成。

## 4. 一键部署

```bash
cd gateway-ha
sha256sum -c SHA256SUMS                       # 可选：校验包完整性

./deploy.sh --nodes <主库节点IP>,<从库节点IP> --user ubuntu --license /path/license.lic
```

第 1 个 IP 是主库节点。完整参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--nodes IP1,IP2` | 必填 | 两台节点，逗号分隔 |
| `--user USER` | ubuntu | SSH 用户，两台相同 |
| `--license FILE` | 无 | 许可证；不提供则网关以无许可证模式启动 |
| `--lb-node 1\|2` | 1 | 初始把 HAProxy 放在哪个节点（之后始终跟随主库） |
| `--port PORT` | 8080 | 对外入口端口 |
| `--dir DIR` | /opt/paragateway-ha | 节点上的部署目录 |
| `--name NAME` | 并行大模型网关平台 | 平台名称 |
| `--license-skip` | 关 | 跳过许可证校验 |
| `--resume` | 关 | 允许在已部署的目录上继续（中断后重跑） |

实测全程 **59 秒**（镜像已导入的情况）。首次部署导入镜像每个节点最多再增加约 1 分钟。

部署脚本自动完成：前置检查 → 分发并校验包 → 导入镜像 → 生成随机密钥并写配置 → 配置节点互信 → 安装看门狗 → 主库 → 主库应用 → 从库（`pg_basebackup`）→ 从库应用 → HAProxy → 验证。

**所有密码随机生成**，保存在节点的 `<部署目录>/.env`（权限 600）：数据库、复制账号、Redis、JWT。查看：

```bash
ssh ubuntu@<节点IP> 'sudo grep -E "^(PG_PASSWORD|REDIS_PASSWORD)=" /opt/paragateway-ha/.env'
```

**首次使用**：打开入口地址 → 系统初始化页面 → 创建管理员账号。管理员账号不是部署时创建的。

## 5. 日常运维

```bash
# 负载均衡状态（在主库节点上执行；统计页只监听本机）
curl -s 'http://127.0.0.1:8404/;csv' | cut -d, -f1,2,18 | grep gateway_nodes

# 各容器状态（任一节点）
cd /opt/paragateway-ha && sudo docker compose ps

# 本机是主库还是从库（任一节点；直接输出结论）
sudo docker exec paragateway-postgres psql -U paragateway -d postgres -tAc \
  "select case when pg_is_in_recovery() then '本机是从库 (standby)' else '本机是主库 (PRIMARY)' end;"
```

## 6. 故障切换

### 6.1 应用故障 —— 自动，无需人工

某节点 API 或 Web 挂掉：看门狗在约 30 秒内停掉该节点 Web，HAProxy 自动摘除，流量全部走另一节点。恢复后约 15–25 秒自动回到负载池。**入口无中断**（实测 5/5 成功）。

### 6.2 主库所在节点故障 —— 人工切换

**在另一台（当前的从库）上**执行：

```bash
cd /opt/paragateway-ha
sudo CONFIRM_FAILOVER=YES_I_CONFIRMED_NODE1_IS_ISOLATED ./failover.sh
```

（环境变量名里的 `NODE1` 是历史命名，与实际是哪台无关。）

脚本自己判断本机是不是从库，并检查对端的数据库是否还在接受写入；**若对端 PostgreSQL 仍在以可写主库运行，脚本拒绝执行**。

| 故障形态 | 处理 |
| --- | --- |
| 整机宕机 / 断网 | 直接执行 |
| 机器还在，数据库挂了 | 直接执行（对端 5432 不通即可） |
| 数据库进程还在跑 | 先在故障节点停库再执行：`sudo docker compose stop postgres redis` |

切换后：**对外入口地址变成新主库节点的 IP**（`http://<新主库IP>:8080`）。客户端需改地址，或在 DNS 里更新。

实测切换耗时约 **30 秒**。**可能丢数据**：PostgreSQL / Redis 是异步复制，主库宕机前尚未复制过去的事务会丢失。

### 6.3 故障节点修好后回切

**先确认该节点上的数据库容器是停止的**（否则会双主）：

```bash
# 在修复的节点上。机器重启后容器会自启，所以重启一完成就要执行：
cd /opt/paragateway-ha && sudo docker compose stop postgres redis api web haproxy

# 然后回切
sudo ./rejoin-as-standby.sh
```

脚本会**清空该节点的数据库数据**并从现任主库重新复制，启动应用，恢复看门狗，最后把它加回负载均衡并确认两个后端均 UP。实测约 **20–40 秒**。

如果只是节点不在负载池里、但数据库复制和应用都正常（例如回切中途失败），用：

```bash
sudo ./rejoin-as-standby.sh --lb-only      # 只做「加回负载均衡」这一步
```

### 6.4 卸载

在**每个节点**上执行：

```bash
sudo ./uninstall.sh --dir /opt/paragateway-ha            # 保留数据目录
sudo ./uninstall.sh --dir /opt/paragateway-ha --purge    # 连数据和部署目录一起删
```

必须显式给 `--dir`。脚本会校验该目录确实是部署目录，否则拒绝，避免误删系统目录。卸载会移除集群互信密钥，不影响其他 `authorized_keys` 条目。离线镜像不会被删除。

## 7. 排障

**入口返回 503**

HAProxy 认为所有后端不可用。在 LB 节点上看后端状态和日志：
```bash
# 每个后端：状态、最近一次检查结果
curl -s 'http://127.0.0.1:8404/;csv' | python3 -c "
import csv,sys
rows=list(csv.reader(sys.stdin)); h=[c.lstrip('# ').strip() for c in rows[0]]
for r in rows[1:]:
    d=dict(zip(h,r))
    if d.get('pxname')=='gateway_nodes' and d.get('svname')!='BACKEND': print(d['svname'], d['status'], d.get('check_status',''))"

sudo docker logs paragateway-haproxy --tail 30
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/     # 本机 Web 是否正常
```
`L7STS` + 500：后端 Web 进程在但渲染出错，看 `docker logs paragateway-web`。`L4CON`：Web 容器没在监听（看门狗停掉了它，说明本机 API 不健康）。

注意：HAProxy 刚启动的几秒内后端会短暂显示 DOWN（健康检查需要连续 2 次通过），这不是故障。

**节点被摘除了**

```bash
sudo journalctl -u paragateway-watchdog -n 20        # 看门狗为什么停 Web
curl -s http://127.0.0.1:5000/health                  # API 自检：哪个依赖不健康
```

**HAProxy 的健康检查说明**：Web 容器没有 `/health` 端点，HAProxy 用 `GET /` 探活。但 Web 在 API 不可达时**仍返回 200**，所以单靠 HAProxy 分辨不出「页面能开、功能全报错」的节点——这就是需要看门狗的原因。

**看门狗显示「待命」**

节点上没有 `<部署目录>/.watchdog-enabled`。全新部署的节点由 `deploy.sh` 创建；回切的节点由 `rejoin-as-standby.sh` 在复制确认后才创建。这是有意的保护：防止一台还没回切的旧主库被拉回负载池。

**改了 HAProxy 配置但不生效**

配置是单文件 bind mount，覆盖后 HAProxy 不会自动重载，`docker compose up -d` 也会认为无需重建。必须：
```bash
sudo docker compose up -d --force-recreate haproxy
```

**复制中断**

```bash
# 主库上看有没有从库连接
sudo docker exec paragateway-postgres psql -U paragateway -d postgres -c "select state, replay_lag from pg_stat_replication"
# 从库上看原因
sudo docker logs paragateway-postgres --tail 30
```
`replay_lag` 为 NULL 表示已完全追平，不是异常。

**想确认数据是否一致**：在主库写一行测试数据，到从库查。

## 8. 实测记录（2026-11-24，10.0.21.239 主 / 10.0.22.163 从）

| 场景 | 操作 | 结果 |
| --- | --- | --- |
| 一键部署 | 干净环境 `deploy.sh` | 通过，59 秒，一次完成 |
| 负载分发 | 8 个不同来源 IP | 4 / 4 |
| 应用故障摘除 | 停从库节点 API | 30 秒标记 DOWN，流量全走另一节点，入口 5/5 成功 |
| 自愈 | 启动该 API | 24 秒回到池中，分发恢复 4/4 |
| 故障切换 #1 | 节点 1 断网 → 在节点 2 执行 `failover.sh` | 29 秒；切换前写入的数据全部保留 |
| 回切 #1 | 节点 1 重启 → `rejoin-as-standby.sh` | 24 秒（复制部分）；数据一致 |
| 故障切换 #2 | 角色已对调，停节点 2 全部容器 → 在节点 1 执行 | 通过；故障前写在节点 2 的数据保留 |
| 回切 #2 | 节点 2 `rejoin-as-standby.sh`，`--lb-only` 补完负载均衡 | 通过；最终 4/4 |
| 节点互信 | `deploy.sh` 自动配置 | 双向可登录；卸载后密钥收回 |
| 卸载 | `uninstall.sh --purge` | 容器、目录、看门狗、密钥全部清除；其他 `authorized_keys` 条目未受影响 |

数据完整性验证方式：每次切换前在现任主库写入一行标记，切换后在另一台查询。两轮切换共 5 行标记全部保留。

**未验证**：真实业务流量下的故障切换；带存量数据（非空库）的部署；超过两个节点；`--lb-node 2`、自定义 `--port` / `--dir`；许可证缺失时的实际功能表现；节点重启后的自动恢复（节点 1 重启过一次，但当时处于故障演练中，未作为正式验证）。

## 9. 已知限制

1. **HAProxy 是单点。** 它运行在主库所在节点。该节点整体故障时入口随之中断，直到人工在另一台执行切换，且**入口 IP 会变**。需要入口不变或自动漂移，需加 Keepalived VIP（要求网络放行 VRRP），本包未包含。
2. **数据库故障切换是人工操作**，无自动切换、无自动回切、无仲裁。异步复制，RPO 不为零。
3. **切换脚本无法识别网络分区。** 它判断的是「对端数据库是否还在接受写入」。若对端只是与本机断网、自身仍在运行并接受写入，脚本会以为它已停。执行前仍须人工确认对端确实已停机或已隔离。
4. **旧主库恢复后不能直接启动数据库**，否则双主。必须先停容器再回切。
5. **PostgreSQL 内存参数是写死的**，未按机器规格自动调整：`shared_buffers=1GB`、`effective_cache_size=3GB`、`max_connections=200`。在 8G 内存的节点上 `shared_buffers` 占比偏高。内存更大或更小的机器，请在部署前修改 `ha/postgresql_master.conf` 和 `ha/postgresql_standby.conf`（两份要保持一致）。
6. **备用通道激活状态是进程内状态**（`LoadBalancer.cs` 的 `_activatedStandbyChannels`），两副本间不共享。负载高时启用备用通道的逻辑在两个副本上可能不一致。
7. **令牌/登录相关**：两节点的 Web 各自持有 DataProtection 密钥目录，节点间不共享。用户被切换到另一节点时需要重新登录。
8. **系统初始化需人工完成**：部署后要打开页面创建管理员账号。
9. 部署包内的网关镜像固定为 catl-v2.5，PostgreSQL / Redis / HAProxy 版本固定；升级需重新打包。

## 10. 演练注意

- **模拟应用故障用「停容器」**：`sudo docker stop paragateway-api`。安全、可逆、足以验证摘除和自愈。
- **模拟整机故障不要在只有一张网卡的机器上 `ip link set … down`**：机器会立刻失联，没有带外通道就无法恢复，只能去云控制台。2026-11-24 的演练中这样做过一次，最终靠重启机器才恢复。
- 做故障切换演练前，先在主库写一行标记数据，切换后到新主库核对，以确认数据是否完整。
