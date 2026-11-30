#!/usr/bin/env bash
# 停止并清理 ParaGateway 在 10.157.64.17 / 10.157.64.18 / 10.157.64.14 上的全部组件（绝不触碰 K8s 及 K8s etcd 2379）
#
# 用法:
#   ./stop-all-paragateway.sh          # 仅停止并移除容器与服务，保留 /opt/paragateway-ha（用于直接重跑 upgrade.sh）
#   ./stop-all-paragateway.sh --purge  # 彻底清理容器、服务、/opt/paragateway-ha 与 /data/pga-ha（用于从零重跑 deploy.sh + upgrade.sh）
set -euo pipefail

PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1

NODE1="nd@10.157.64.17"
NODE2="nd@10.157.64.18"
ETCD3="nd@10.157.64.14"

echo "=== 1/3 停止并移除 .17 / .18 上的 ParaGateway 服务与容器 ==="
for h in "$NODE1" "$NODE2"; do
  echo "  -> $h"
  ssh -o StrictHostKeyChecking=accept-new "$h" "sudo -n bash -s" <<EOF
set -e
systemctl disable --now patroni-redis-sync 2>/dev/null || true
rm -f /etc/systemd/system/patroni-redis-sync.service
systemctl disable --now paragateway-watchdog.service 2>/dev/null || true
rm -f /etc/systemd/system/paragateway-watchdog.service
systemctl daemon-reload

docker stop -t 15 paragateway-patroni 2>/dev/null || true
docker rm -f paragateway-patroni etcd-ha-ha1 etcd-ha-ha2 2>/dev/null || true

if [ -d /opt/paragateway-ha ] && [ -f /opt/paragateway-ha/docker-compose.yml ]; then
  (cd /opt/paragateway-ha && docker compose down --remove-orphans) 2>/dev/null || true
fi
docker rm -f paragateway-haproxy paragateway-web paragateway-api paragateway-postgres paragateway-redis 2>/dev/null || true
docker network rm paragateway 2>/dev/null || true

if [ "$PURGE" = "1" ]; then
  rm -rf /opt/paragateway-ha /data/pga-ha
  echo "     已清空 /opt/paragateway-ha 与 /data/pga-ha"
else
  rm -f /opt/paragateway-ha/.ha-upgraded
  echo "     已停删全部容器（保留 /opt/paragateway-ha 数据与配置）"
fi
EOF
done

echo "=== 2/3 停止并移除 .14 上的 ParaGateway 自建 etcd (12379/12380，不动 K8s 2379) ==="
ssh -o StrictHostKeyChecking=accept-new "$ETCD3" "sudo -n bash -s" <<EOF
set -e
systemctl disable --now etcd-paragateway.service 2>/dev/null || true
rm -f /etc/systemd/system/etcd-paragateway.service
systemctl daemon-reload
docker rm -f etcd-ha-ha3 2>/dev/null || true
if [ "$PURGE" = "1" ]; then
  rm -rf /data/pga-ha
  echo "     已清空 .14 上的 /data/pga-ha"
else
  echo "     已停删 .14 上的 etcd-ha-ha3 容器与自启单元"
fi
EOF

echo "=== 3/3 状态确认 ==="
for ip in 10.157.64.17 10.157.64.18 10.157.64.14; do
  echo "  [$ip] docker ps:"
  ssh -o StrictHostKeyChecking=accept-new "nd@$ip" "sudo -n docker ps --format '    {{.Names}}\t{{.Status}}' || true"
done
echo "✅ 全部 ParaGateway 组件已停清完成。"
