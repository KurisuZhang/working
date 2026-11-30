#!/usr/bin/env bash
# ParaGateway 卸载：停止并移除本节点上的全部 HA 组件
#
# 在【每个节点】上执行（两台都要跑）。部署目录必须显式给出，脚本不会猜测：
#   sudo ./uninstall.sh --dir /opt/paragateway-ha            # 保留数据目录（数据库、Redis、密钥）
#   sudo ./uninstall.sh --dir /opt/paragateway-ha --purge    # 连数据目录和部署目录一起删除
#
# 只处理本机，不碰另一个节点。
# --dir 指向的目录必须「看起来像」一个部署目录（含 docker-compose.yml 和 .env），否则拒绝执行。
# 这样即使把脚本放在别处、或参数填错，也不会误删系统目录。
set -euo pipefail

DIR=""
PURGE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dir)   DIR="$2"; shift 2 ;;
    --purge) PURGE=1; shift ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "请用 root 执行：sudo $0 $*" >&2; exit 1; }
[ -n "$DIR" ] || { echo "必须用 --dir 指明部署目录，例如: sudo $0 --dir /opt/paragateway-ha --purge" >&2; exit 1; }

# 安全闸：只允许对「确认为本产品部署目录」的路径操作
DIR="$(cd "$DIR" 2>/dev/null && pwd -P)" || { echo "目录不存在: $DIR" >&2; exit 1; }
[ -f "$DIR/docker-compose.yml" ] && [ -f "$DIR/.env" ] \
  || { echo "拒绝执行：$DIR 不像部署目录（缺少 docker-compose.yml 或 .env）" >&2; exit 1; }
grep -q "paragateway" "$DIR/docker-compose.yml" \
  || { echo "拒绝执行：$DIR/docker-compose.yml 不是 ParaGateway 的配置" >&2; exit 1; }
case "$DIR" in
  /|/tmp|/usr|/etc|/var|/opt|/home|/root|/bin|/sbin|/lib|/boot|/dev|/proc|/sys|/run|/data|/mnt|/media)
    echo "拒绝执行：$DIR 是系统/顶层目录，不允许作为部署目录" >&2; exit 1 ;;
esac
[ "$(basename "$DIR")" = "paragateway-ha" ] || echo "警告：目录名不是 paragateway-ha（$DIR），仍按部署目录处理" >&2

echo "=== 停止看门狗 ==="
systemctl disable --now paragateway-watchdog.service >/dev/null 2>&1 || true
rm -f /etc/systemd/system/paragateway-watchdog.service
systemctl daemon-reload

echo "=== 停止并移除容器、网络 ==="
(cd "$DIR" && docker compose down --remove-orphans) || true
# 兜底清理任何同名容器（例如部署中途失败遗留的）
docker rm -f paragateway-haproxy paragateway-web paragateway-api paragateway-postgres paragateway-redis >/dev/null 2>&1 || true
docker network rm paragateway >/dev/null 2>&1 || true

echo "=== 移除集群互信密钥 ==="
# deploy.sh 在两台节点之间装了一把集群专用密钥（可互相以部署用户身份登录，而该用户有免密 sudo）。
# 卸载时必须收回：删除私钥文件，并从 authorized_keys 里去掉带集群注释的那一行。
# 注意：这里对所有用户的家目录都扫一遍，因为卸载脚本可能不是以原部署用户身份留下来执行的。
for hd in $(getent passwd | cut -d: -f6 | sort -u); do
  [ -d "$hd/.ssh" ] || continue
  rm -f "$hd/.ssh/paragateway-ha" "$hd/.ssh/paragateway-ha.pub"
  if [ -f "$hd/.ssh/authorized_keys" ]; then
    sed -i '/ paragateway-ha-cluster$/d' "$hd/.ssh/authorized_keys"
  fi
done
rm -f "$DIR/.watchdog-enabled"
echo "已移除本机的集群密钥；【另一台节点】执行本脚本时会移除它那边的。"

if [ "$PURGE" = "1" ]; then
  echo "=== 删除数据与部署目录：$DIR ==="
  # 注意：这会删除 PostgreSQL / Redis 的全部数据，不可恢复。
  # 上面的安全闸已确认 $DIR 是部署目录；删除前再确认它是规范化后的绝对路径且不是根。
  [ "$DIR" != "/" ] && [ "$DIR" = "$(cd "$DIR" && pwd -P)" ] || { echo "路径校验失败，放弃删除" >&2; exit 1; }
  rm -rf -- "$DIR"
  echo "已删除 $DIR"
else
  echo "=== 保留数据目录 ==="
  echo "  $DIR/data（PostgreSQL、Redis、Web 密钥）与 .env 已保留。"
  echo "  重新部署前必须清空从库数据目录，主库数据目录若保留则沿用原有数据。"
  echo "  如需彻底删除：sudo $0 --purge"
fi

echo
echo "卸载完成。离线镜像（postgres:18 / redis:7-alpine / haproxy:3.2-alpine / modelapi-*）未删除，"
echo "如需释放磁盘：docker rmi postgres:18 redis:7-alpine haproxy:3.2-alpine busybox:1.36 modelapi-api:catl-v2.5 modelapi-web:catl-v2.5"
