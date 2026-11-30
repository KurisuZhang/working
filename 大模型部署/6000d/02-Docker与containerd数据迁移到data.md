# Docker 与 containerd 数据迁移到 /data

适用当前 6000D 服务器：Docker 已可运行，`DockerRootDir=/var/lib/docker`、`Driver=overlayfs`；镜像、容器、卷和构建缓存均为 0，原目录仅约 184K / 96K。现在调整可以避免以后搬运大型镜像。

**下面是待在服务器执行的步骤，尚未收到迁移成功的结果。** 当前尚未提供 `/data` 的挂载及 containerd 配置，先完成第 1 步；任一步失败就停止，不连续粘贴余下命令。

## 1. 确认 /data 是独立、持久挂载的数据盘

```bash
findmnt --mountpoint /data -o SOURCE,TARGET,FSTYPE,OPTIONS
findmnt --fstab --mountpoint /data
df -hT / /data
sudo systemctl cat docker.service containerd.service
sudo containerd --version
sudo containerd config dump | head -n 25
```

要求：`/data` 确为独立的本地数据盘，具有足够空间且可写，已配置开机挂载。不要只在根分区建立一个叫 `/data` 的目录；若仍在根分区，移动后不会减轻根分区空间压力。

本步骤按常规 Ubuntu `docker.io` 服务、containerd 使用 `/etc/containerd/config.toml`、当前有效根目录为 `/var/lib/containerd` 编写。若 `ExecStart` 有自定义 `--config` / `--root` / `--data-root`，或 containerd 的有效 root 不是该路径，先按实际服务配置调整，不直接照写默认文件。若配置使用 imports，还应检查对应的导入文件。

`findmnt --fstab --mountpoint /data` 没有结果时，先确认是否另有持久的 mount unit；两者都没有时，先根据真实数据盘 UUID 配置开机挂载，不猜测设备名或直接格式化磁盘。文件系统需支持所选 overlayfs snapshotter，常用 ext4 或正确配置的 XFS；不要将本流程直接用于 NFS 目录。

## 2. 备份配置，停止服务并复制当前小目录

请在同一个 SSH 会话中操作，并保持没有新的镜像下载、构建或容器任务。如果 containerd 另被 Kubernetes 等服务使用，先处理这些服务的停机安排；`docker ps` 为空只能证明 Docker 没有运行中的容器。

先记录备份目录变量，后面回退时还要用：

```bash
MIGRATION_BACKUP="/root/docker-data-config-backup-$(date +%Y%m%d-%H%M%S)"
sudo mkdir -p "$MIGRATION_BACKUP"
printf 'Backup directory: %s\n' "$MIGRATION_BACKUP"
```

下面这段会检查挂载、备份配置并停止服务。若 `/data/docker` 或 `/data/containerd` 已存在，先停下查看其中内容，不往未知目录合并：

```bash
(
set -eu
: "${MIGRATION_BACKUP:?先执行上一段设置备份目录}"
mountpoint -q /data
test "$(stat -c %d /data)" != "$(stat -c %d /)"
sudo test ! -e /data/docker
sudo test ! -e /data/containerd
if [ -f /etc/docker/daemon.json ]; then
  sudo cp -a /etc/docker/daemon.json "$MIGRATION_BACKUP/daemon.json"
fi
if [ -f /etc/containerd/config.toml ]; then
  sudo cp -a /etc/containerd/config.toml "$MIGRATION_BACKUP/config.toml"
fi
for task_service in docker containerd; do
  task_dropin="/etc/systemd/system/$task_service.service.d/60-data-storage.conf"
  if sudo test -f "$task_dropin"; then
    sudo cp -a "$task_dropin" "$MIGRATION_BACKUP/$task_service-data-storage.conf"
  fi
done
sudo systemctl stop docker.service docker.socket
sudo systemctl stop containerd.service
sudo install -d -m 0711 /data/docker /data/containerd
sudo cp -a /var/lib/docker/. /data/docker/
sudo cp -a /var/lib/containerd/. /data/containerd/
)
```

保留原 `/var/lib/docker` 与 `/var/lib/containerd`，不删除或覆盖它们。这两个目录目前很小，不必为回收这点空间增加风险。

## 3. Docker 设置 data-root

修改 `/etc/docker/daemon.json` 中的 `data-root`，保留已有 registry、代理、NVIDIA runtime 等配置。下面用 Python 合并，JSON 原有格式若有错误会先报错，不继续写入：

```bash
sudo mkdir -p /etc/docker
sudo python3 - <<'PY'
import json
from pathlib import Path
p = Path('/etc/docker/daemon.json')
config = json.loads(p.read_text()) if p.exists() else {}
if not isinstance(config, dict):
    raise ValueError('daemon.json must be a JSON object')
config['data-root'] = '/data/docker'
p.write_text(json.dumps(config, indent=2) + '\n')
PY
sudo dockerd --validate --config-file=/etc/docker/daemon.json
```

Docker 配置中的相关项应为：

```json
{
  "data-root": "/data/docker"
}
```

这只是相关字段示意，不要用这个两行配置覆盖现有其他设置。

## 4. containerd 单独设置 root

**只改 Docker 的 data-root，会漏掉当前后端存放镜像层和容器快照的位置。** Docker 官方明确说明，containerd 的数据目录需要单独设置，见 [Docker 数据目录配置](https://docs.docker.com/engine/daemon/#configure-the-data-directory-location)。

如果默认配置文件不存在，先用本机 containerd 生成匹配本机版本的默认配置；已经有文件时不执行覆盖：

```bash
(
set -eu
set -o pipefail
sudo mkdir -p /etc/containerd
if ! sudo test -e /etc/containerd/config.toml; then
  sudo containerd config default | sudo tee /etc/containerd/config.toml >/dev/null
fi
)
sudo nano /etc/containerd/config.toml
```

用本机已有编辑器即可。在文件顶部、任何 `[plugins...]` 等节之前，将唯一的顶层 `root` 改成：

```toml
root = "/data/containerd"
```

如果原来没有 `root`，就在第一个节之前添加。**保留现有 version、imports、插件及 registry 配置；state 仍使用 `/run/containerd`，不要迁移运行时 socket。** 顶层 root 和 state 的含义见 [containerd 配置说明](https://github.com/containerd/containerd/blob/v2.2.1/docs/man/containerd-config.toml.5.md)。

保存后检查解析后的有效配置：

```bash
sudo containerd --config /etc/containerd/config.toml config dump | head -n 25
```

要求有效的顶层 `root` 为 `/data/containerd`。`version` 由本机版本及现有配置决定，不强行照抄其他教程的版本号；若 imports 又覆盖了 root，应修正实际生效的配置后再继续。

## 5. 服务依赖 /data 挂载后再启动

为两项服务增加独立的 systemd drop-in，保留服务原有配置：

```bash
(
set -eu
: "${MIGRATION_BACKUP:?使用同一 SSH 会话中的备份目录变量}"
for task_service in docker containerd; do
  task_dropin="/etc/systemd/system/$task_service.service.d/60-data-storage.conf"
  sudo mkdir -p "/etc/systemd/system/$task_service.service.d"
  if sudo test -e "$task_dropin"; then
    printf 'STOP: 配置已存在，请先核对 %s\n' "$task_dropin"
    exit 1
  fi
done
for task_service in docker containerd; do
  printf '%s\n' '[Unit]' 'RequiresMountsFor=/data' 'ConditionPathIsMountPoint=/data' \
    | sudo tee "/etc/systemd/system/$task_service.service.d/60-data-storage.conf" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl start containerd.service
sudo systemctl start docker.service
)
```

`RequiresMountsFor` 安排挂载依赖，`ConditionPathIsMountPoint` 在 `/data` 未挂载时阻止服务使用根分区上的空目录。它们不能替代第 1 步的数据盘持久挂载配置。见 [systemd unit 依赖与条件](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html)。

若服务启动失败，先查看日志，不删除旧数据：

```bash
sudo systemctl status containerd.service docker.service --no-pager
sudo journalctl -u containerd.service -u docker.service -n 100 --no-pager
```

## 6. 检查并拉一个小镜像确认实际落盘

```bash
sudo docker info --format 'DockerRootDir={{.DockerRootDir}} Driver={{.Driver}}'
sudo containerd --config /etc/containerd/config.toml config dump | head -n 25
findmnt --target /data/docker
findmnt --target /data/containerd
sudo docker ps -a
sudo docker pull hello-world
sudo docker run --rm hello-world
sudo du -sh /data/docker /data/containerd /var/lib/docker /var/lib/containerd
```

预期：

- DockerRootDir 为 `/data/docker`，Driver 仍为本机当前的 `overlayfs`。
- containerd 有效 root 为 `/data/containerd`，启动参数没有另一项 root 覆盖。
- 两个新目录都位于 `/data` 数据盘文件系统。
- 小镜像可以拉取和运行，新镜像数据写入 `/data/containerd`；原目录保留的小文件不是迁移失败。

`hello-world` 很小，`du` 的增长可能不明显；不必为测试下载多 GB 镜像。网络拉取失败时，先用配置与文件系统检查判断迁移状态，不把网络错误当作存储失败。维护重启后再复查 `/data` 挂载、两项服务及上述路径，才能确认开机流程也正常。

以后普通 Docker 镜像层、容器快照，以及 Docker 管理的本地卷等持久数据按这两个 root 放在 `/data`。自定义 bind mount、外部卷驱动、单独配置的远程 BuildKit 和系统日志有自己的位置，不会被这两个设置自动搬迁。

## 7. 配置失败时回退

如果迁移后已经创建镜像、容器或卷，回退会切回旧存储视图；先保留新增数据，不能将这段当作带新业务数据的自动回迁。本机当前空环境、迁移尚未投入使用时，可在同一会话用原备份回退：

```bash
(
set -eu
: "${MIGRATION_BACKUP:?设置为第 2 步记录的真实备份目录}"
sudo test -d "$MIGRATION_BACKUP"
sudo systemctl stop docker.service docker.socket
sudo systemctl stop containerd.service
if sudo test -f "$MIGRATION_BACKUP/daemon.json"; then
  sudo cp -a "$MIGRATION_BACKUP/daemon.json" /etc/docker/daemon.json
else
  sudo rm -f /etc/docker/daemon.json
fi
if sudo test -f "$MIGRATION_BACKUP/config.toml"; then
  sudo cp -a "$MIGRATION_BACKUP/config.toml" /etc/containerd/config.toml
else
  sudo rm -f /etc/containerd/config.toml
fi
for task_service in docker containerd; do
  task_dropin="/etc/systemd/system/$task_service.service.d/60-data-storage.conf"
  if sudo test -f "$MIGRATION_BACKUP/$task_service-data-storage.conf"; then
    sudo cp -a "$MIGRATION_BACKUP/$task_service-data-storage.conf" "$task_dropin"
  else
    sudo rm -f "$task_dropin"
  fi
done
sudo systemctl daemon-reload
sudo systemctl start containerd.service
sudo systemctl start docker.service
)
```

回退只恢复本次涉及的默认配置文件，以及恢复原有或移除本流程新建的两个同名 drop-in；不会删除 `/data` 中的数据，原 `/var/lib` 目录仍在。仅在第 2 步完整备份成功后使用这条回退路径。
