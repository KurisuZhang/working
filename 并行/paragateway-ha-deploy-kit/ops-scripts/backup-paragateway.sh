#!/usr/bin/env bash
# ParaGateway 每日在线逻辑热备脚本（零停机、不锁表、成功后再滚动清理 3 天前旧备份）
set -euo pipefail

BACKUP_DIR="/home/nd/backups/paragateway"
RETENTION_DAYS=3
NODES=("10.157.64.17" "10.157.64.18")
SSH_OPTS=(-o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new -o BatchMode=yes)
TS="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

echo "[$(date '+%F %T')] === 开始执行 ParaGateway 在线热备 ==="

# 优先选择当前 Patroni Leader 节点，若均未匹配则选任一在线节点
TARGET_IP=""
for ip in "${NODES[@]}"; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 3 "http://${ip}:8008/master" 2>/dev/null || true)
  if [ "$code" = "200" ]; then
    TARGET_IP="$ip"
    break
  fi
done
if [ -z "$TARGET_IP" ]; then
  for ip in "${NODES[@]}"; do
    if ssh "${SSH_OPTS[@]}" "nd@${ip}" "sudo -n docker ps --format '{{.Names}}' | grep -qx paragateway-patroni" 2>/dev/null; then
      TARGET_IP="$ip"
      break
    fi
  done
fi

if [ -z "$TARGET_IP" ]; then
  echo "[$(date '+%F %T')] [ERROR] 未找到任何在线的 paragateway-patroni 节点，本次备份中止！" >&2
  exit 1
fi

DB_TMP="${BACKUP_DIR}/.paragateway-db-${TS}.dump.tmp"
DB_FINAL="${BACKUP_DIR}/paragateway-db-${TS}.dump"
CONF_FINAL="${BACKUP_DIR}/paragateway-conf-keys-${TS}.tar.gz"

echo "[$(date '+%F %T')] 正在从节点 ${TARGET_IP} 在线导出 model_dispatch_center 数据库..."
ssh "${SSH_OPTS[@]}" "nd@${TARGET_IP}"  "sudo -n docker exec paragateway-patroni pg_dump -U paragateway -Fc model_dispatch_center" > "$DB_TMP"

# 校验 dump 归档目录头完整可读且大小正常
SIZE_BYTES=$(stat -c '%s' "$DB_TMP")
if [ "$SIZE_BYTES" -lt 4096 ]; then
  rm -f "$DB_TMP"
  echo "[$(date '+%F %T')] [ERROR] 备份文件异常偏小 (${SIZE_BYTES} bytes)，已丢弃！" >&2
  exit 1
fi
ssh "${SSH_OPTS[@]}" "nd@${TARGET_IP}"  "sudo -n docker exec -i paragateway-patroni pg_restore -l >/dev/null" < "$DB_TMP"

chmod 600 "$DB_TMP"
mv "$DB_TMP" "$DB_FINAL"

echo "[$(date '+%F %T')] 正在备份节点 ${TARGET_IP} 的 .env、conf 与 Web 登录密钥..."
ssh "${SSH_OPTS[@]}" "nd@${TARGET_IP}"  "sudo -n tar czf - -C /opt/paragateway-ha .env conf data/web-keys" > "$CONF_FINAL"
chmod 600 "$CONF_FINAL"

# 仅当本次备份完整成功后，才清理超过 3 天的历史备份
DELETED_COUNT=$(find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'paragateway-db-*.dump' -o -name 'paragateway-conf-keys-*.tar.gz' \) -mtime +$((RETENTION_DAYS - 1)) -print -delete | wc -l)

echo "[$(date '+%F %T')] [OK] 备份完成: $(ls -lh "$DB_FINAL" "$CONF_FINAL" | awk '{print $9"("$5")"}' | tr '\n' ' ') | 清理过期文件: ${DELETED_COUNT} 个"
