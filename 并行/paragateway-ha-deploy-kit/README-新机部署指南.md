# ParaGateway 全链路高可用离线部署套件（不含大镜像）

本目录已完整打包并包含线上全部已修复与生产调优后的脚本、模板与配置（总计约 `310 KB`，仅排除了 5 个大型 Docker 镜像包）。

---

## 一、目录结构清单

```text
paragateway-ha-deploy-kit/
├── README-新机部署指南.md              # 本说明文档
├── license.lic                         # 当前环境许可证样本（新机器若机器码变更需替换对应新 license）
├── paragateway-ha-20261124/            # 基础双机离线部署包（已含修复后的 watchdog unit 与最新 SHA256SUMS）
│   └── images/                         # [空目录] 部署前需放入 3 个基础镜像 tar 包
├── upgrade/                            # 全链路零单点 HA 升级包（含所有修复：10GB PG18/WAL、etcd 自动压缩、双机 8080/5433/6380、Redis HA、host-docker 竞态修复）
│   ├── upgrade.sh
│   ├── rollback.sh
│   ├── check-etcd-conflict.sh
│   ├── lib/common.sh
│   ├── ha-patroni/
│   │   ├── patroni.yml.template        # 已调优 10GB shared_buffers / 10GB WAL / 20GB slot 上限
│   │   ├── haproxy-pg.inc
│   │   └── configure-ha-node.py
│   └── images/                         # [空目录] 部署前需放入 2 个 HA 镜像 tar.gz 包
├── keepalived/                         # Keepalived 双机浮动 VIP 实网配置与端到端穿透探活脚本
│   ├── node1-master/keepalived.conf
│   ├── node2-backup/keepalived.conf
│   └── scripts/check_web.sh
├── host-docker/                        # 若新机与 Sealos K8s 混部，参考此已修复开机竞态的 host-docker 配置
│   ├── host-docker.service
│   └── daemon.json
└── ops-scripts/                        # 跳板机零丢数据日常运维、清场与每日热备脚本
    ├── ha-ctl.sh                       # 零丢数据启停/滚动重启/巡检脚本
    ├── stop-all-paragateway.sh         # 停清重置脚本（--purge 会删库，仅首次清场用）
    ├── backup-paragateway.sh           # 每日凌晨在线热备脚本（默认保留最近 3 天）
    └── ParaGateway-HA-运维手册.md       # 完整运维手册
```

---

## 二、部署到新机器前，需要补齐的 5 个镜像文件

本套件为控制体积排除了以下 5 个镜像文件，部署前请从原离线包拷入对应目录（文件名须保持一致）：

| 存放目录（相对本套件根目录） | 文件名 | 原文件大小 | 说明 |
| :--- | :--- | :---: | :--- |
| `paragateway-ha-20261124/images/` | `infra.tar` | `540 MB` | PostgreSQL 18 / Redis 7 / HAProxy 3.2 |
| `paragateway-ha-20261124/images/` | `modelapi-api.tar` | `120 MB` | ParaGateway 后端 API 镜像 |
| `paragateway-ha-20261124/images/` | `modelapi-web.tar` | `157 MB` | ParaGateway 前端 Web + YARP 镜像 |
| `upgrade/images/` | `etcd-3.5.12.tar.gz` | `55 MB` | 3 节点仲裁 etcd 镜像 |
| `upgrade/images/` | `patroni-pg18-20261127.tar.gz` | `194 MB` | Patroni + PG18 托管高可用镜像 |

> **提示**：原跳板机上的存放路径为 `/home/nd/paragateway-ha-20261124/images/*.tar` 与 `/home/nd/upgrade/images/*.tar.gz`。

---

## 三、在新机器上从零完整部署步骤

假设新集群的三台机器规划如下（请按实际替换）：
- 节点 1（主网关）：`<NODE1_IP>`，节点 2（备网关）：`<NODE2_IP>`，节点 3（etcd 仲裁）：`<ETCD3_IP>`
- 浮动 VIP：`<VIP_IP>`，SSH 管理用户：`<USER>`（需已配置免密 SSH 及免密 `sudo -n`）

### 第 1 步：准备 Docker 与 Keepalived 浮动 VIP
1. 三台机器确保 Docker（含 Compose v2）可用；若与 K8s 混部采用 `host-docker`，请参考 `host-docker/host-docker.service`（注意保留 `After=network-online.target containerd.service` 与 `--containerd=/run/containerd/containerd.sock`）并建好软链 `/usr/bin/docker -> /opt/host-docker/bin/docker`。
2. 在节点 1 和节点 2 安装 `keepalived`，分别部署 `keepalived/node1-master/keepalived.conf`（`MASTER / priority 100`）、`keepalived/node2-backup/keepalived.conf`（`BACKUP / priority 90`）与 `/etc/keepalived/scripts/check_web.sh`（`chmod 755`）：
   - 按新机实际修改配置中的 **网卡名**（如 `bond0` → 实际网卡）、**VIP 地址**（`10.157.64.240/24` → `<VIP_IP>/24`）以及 `virtual_router_id`（同网段若有其他 Keepalived 需避免冲突）。
   - 启动并设为开机自启：`sudo systemctl enable --now keepalived`。

### 第 2 步：运行基础离线部署包
```bash
cd paragateway-ha-20261124
./deploy.sh \
  --nodes <NODE1_IP>,<NODE2_IP> \
  --user <USER> \
  --lb-node 1 \
  --port 8080 \
  --license /path/to/license.lic
```

### 第 3 步：运行全链路 HA 升级（自动识别 VIP、拉起三节点 etcd + Patroni + Redis HA + 双机 HAProxy）
```bash
cd ../upgrade
./upgrade.sh \
  --nodes <NODE1_IP>,<NODE2_IP> \
  --etcd-third <ETCD3_IP> \
  --user <USER> \
  --lb-node <NODE1_IP>
```

### 第 4 步：部署日常运维与每日自动热备脚本
将 `ops-scripts/` 下的脚本拷贝到管理机（如 `/home/<USER>/`），修改脚本头部写死的 IP 变量（`NODE1`、`NODE2`、`ETCD3`、`VIP`、`SSH_USER`）为新机器 IP，并写入每日凌晨定时备份任务：
```bash
# 添加每天凌晨 02:30 自动在线热备（保留最近 3 天）
(crontab -l 2>/dev/null; echo "30 2 * * * /home/<USER>/backup-paragateway.sh >> /home/<USER>/backups/paragateway/backup.log 2>&1") | crontab -

# 验收全集群状态
/home/<USER>/ha-ctl.sh status
```
