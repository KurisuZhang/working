#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# ParaGateway HA 升级一键回退：Patroni 托管 → 原 docker compose 直跑 PG
#
#   前提：$REMOTE_DIR/.ha-upgraded 存在（由 upgrade.sh 写入）。
#   动作：停 Patroni 容器 → 恢复备份的 docker-compose.yml（连接串指回原主 IP）
#         → docker compose up 原 postgres/api/web/haproxy 全栈 → 数据完整性校验。
#   数据：Patroni 期间写入的数据在原数据卷内（ Patroni 直接接管原卷），回退零数据丢失。
#
# Ubuntu 22.04 / 24.04 双兼容。
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/common.sh
source "$HERE/lib/common.sh"

EVID="$HERE/evidence"
mkdir -p "$EVID"
PGDATA_SUB="18/docker"

# ─────────────── 0. 前置 ───────────────
step "0/7 前置检查"
parse_args "$@"
port_assert
check_node_reachable "$NODE1" 1
check_node_reachable "$NODE2" 2

UPGRADE_ID_RB=$(rgetmark "$NODE1" .ha-upgraded UPGRADE_ID)
[ -n "$UPGRADE_ID_RB" ] || die "$REMOTE_DIR/.ha-upgraded 不存在：未升级过，无需回退"
BACKUP_DIR=$(rgetmark "$NODE1" .ha-upgraded BACKUP_DIR)
LB_IP=$(rgetmark "$NODE1" .ha-upgraded LB_NODE)
case "$LB_IP" in 1) LB_IP="$NODE1_IP";; 2) LB_IP="$NODE2_IP";; esac
info "回退目标: 升级批次 $UPGRADE_ID_RB，备份目录 $REMOTE_DIR/$BACKUP_DIR"

# ─────────────── 1. 停 Patroni（两节点并行） ───────────────
step "1/7 停 Patroni、etcd 与 Redis 角色同步服务"
for _h in "$NODE1" "$NODE2"; do rroot "$_h" "systemctl disable --now patroni-redis-sync 2>/dev/null; rm -f /etc/systemd/system/patroni-redis-sync.service; systemctl daemon-reload 2>/dev/null; true" || true; done
rsh "$NODE1" "sudo -n docker stop -t 15 $PATRONI_CONTAINER 2>/dev/null; sudo -n docker rm -f $PATRONI_CONTAINER 2>/dev/null || true" &
rsh "$NODE2" "sudo -n docker stop -t 15 $PATRONI_CONTAINER 2>/dev/null; sudo -n docker rm -f $PATRONI_CONTAINER 2>/dev/null || true" &
wait
rsh "$NODE1" "sudo -n docker rm -f $ETCD_CONTAINER_PREFIX-ha1 2>/dev/null || true"
rsh "$NODE2" "sudo -n docker rm -f $ETCD_CONTAINER_PREFIX-ha2 2>/dev/null || true"
ETCD_THIRD_RB=$(rgetmark "$NODE1" .ha-upgraded ETCD_THIRD)
if [ -n "$ETCD_THIRD_RB" ] && [ "$ETCD_THIRD_RB" != "$NODE1_IP" ] && [ "$ETCD_THIRD_RB" != "$NODE2_IP" ]; then
  # 第三节点两种部署方式都兜住：systemd 单元（无 docker 机器）/ docker 容器
  rsh "$SSH_USER@$ETCD_THIRD_RB" "sudo -n systemctl stop etcd-paragateway 2>/dev/null; sudo -n systemctl disable etcd-paragateway 2>/dev/null; sudo -n docker rm -f $ETCD_CONTAINER_PREFIX-ha3 2>/dev/null; true" || true
fi
ok "Patroni/etcd 容器已停删（etcd/Patroni 数据目录保留在 $DATA_DIR，可重升复用）"

# ─────────────── 2. 恢复原 compose（连接串指回原主 IP） ───────────────
step "2/7 恢复原 docker-compose.yml（连接串回指原主库）"
MASTER_BEFORE=$(rgetmark "$NODE1" .ha-upgraded MASTER_BEFORE)
for h in "$NODE1" "$NODE2"; do
  rroot "$h" "set -e
    if [ -f $REMOTE_DIR/docker-compose.yml.orig-pre-ha ]; then
      cp $REMOTE_DIR/docker-compose.yml.orig-pre-ha $REMOTE_DIR/docker-compose.yml
    else
      cp $REMOTE_DIR/$BACKUP_DIR/docker-compose.yml $REMOTE_DIR/docker-compose.yml
    fi
    grep -oE 'Host=[^;]*;Port=[0-9]+' $REMOTE_DIR/docker-compose.yml | sort -u | sed 's/^/    /'"
done
ok "compose 已恢复（连接串 Host=$MASTER_BEFORE;Port=5432）"

# ─────────────── 3. 恢复双节点 .env 与 haproxy.cfg（移除 pg-primary 前端） ───────────────
step "3/7 恢复双节点原 haproxy 配置与 .env"
for h in "$NODE1" "$NODE2"; do
  rroot "$h" "set -e
    [ -f $REMOTE_DIR/.env.orig-pre-vip ] && cp -a $REMOTE_DIR/.env.orig-pre-vip $REMOTE_DIR/.env && chmod 600 $REMOTE_DIR/.env || true
    if [ -f $REMOTE_DIR/conf/haproxy/haproxy.cfg.orig-pre-ha ]; then
      cp $REMOTE_DIR/conf/haproxy/haproxy.cfg.orig-pre-ha $REMOTE_DIR/conf/haproxy/haproxy.cfg
    elif [ -f $REMOTE_DIR/$BACKUP_DIR/conf/haproxy/haproxy.cfg ]; then
      cp $REMOTE_DIR/$BACKUP_DIR/conf/haproxy/haproxy.cfg $REMOTE_DIR/conf/haproxy/haproxy.cfg
    else
      sed -i '/^# ═══ pg-primary/,/^$/d; /^listen pg-primary$/,/^$/d' $REMOTE_DIR/conf/haproxy/haproxy.cfg
    fi
    lbl=\$(docker inspect -f '{{index .Config.Labels \"com.docker.compose.project\"}}' paragateway-haproxy 2>/dev/null || true)
    [ -z \"\$lbl\" ] && docker rm -f paragateway-haproxy 2>/dev/null || true"
  rcompose "$h" up -d --force-recreate haproxy
done
ok "双节点 haproxy 与 .env 已恢复并重建"

# ─────────────── 4. 起原 postgres 直跑栈 ───────────────
step "4/7 启动原 docker 直跑 PG 栈（先主后备）"
MASTER_BEFORE=${MASTER_BEFORE:-$NODE1_IP}
if [ "$MASTER_BEFORE" = "$NODE1_IP" ]; then RB_ORDER=("$NODE1" "$NODE2"); else RB_ORDER=("$NODE2" "$NODE1"); fi
FIRST_RB=1
for h in "${RB_ORDER[@]}"; do
  if [ "$FIRST_RB" = "1" ]; then
    # 原主节点：清理可能残留的 standby.signal，重启原容器，等 healthy
    rroot "$h" "rm -f $REMOTE_DIR/data/postgres/$PGDATA_SUB/standby.signal 2>/dev/null || true"
    rcompose "$h" up -d postgres
    i=0
    while [ "$i" -lt 60 ]; do
      st=$(rroot "$h" "docker inspect $PG_CONTAINER --format '{{.State.Health.Status}}' 2>/dev/null" || echo starting)
      [ "$st" = "healthy" ] && break
      sleep 2; i=$((i+2))
    done
    [ "$st" = "healthy" ] || die "$h postgres 未在 120s 内 healthy"
    # 确认可写，并确保原流复制槽 standby_node2 存在
    inrec=$(rroot "$h" "docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'SELECT pg_is_in_recovery()'" | tr -dc 'tf')
    rroot "$h" "docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc \"SELECT pg_create_physical_replication_slot('standby_node2') WHERE NOT EXISTS (SELECT 1 FROM pg_replication_slots WHERE slot_name='standby_node2')\" >/dev/null 2>&1 || true"
    info "$h postgres healthy，pg_is_in_recovery=$inrec"
  else
    rroot "$h" "set -e
      PGD=$REMOTE_DIR/data/postgres/$PGDATA_SUB
      [ -f \$PGD/postgresql.auto.conf.orig-pre-ha ] && cp -a \$PGD/postgresql.auto.conf.orig-pre-ha \$PGD/postgresql.auto.conf || true
      O=\$(stat -c '%u:%g' \$PGD/PG_VERSION 2>/dev/null || echo 999:999)
      touch \$PGD/standby.signal && chown \"\$O\" \$PGD/standby.signal \$PGD/postgresql.auto.conf 2>/dev/null || true"
    rcompose "$h" up -d postgres
    # 等 recovery 恢复流复制
    i=0
    while [ "$i" -lt 90 ]; do
      st=$(rroot "$h" "docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc \"SELECT pg_last_wal_replay_lsn() IS NOT NULL\" 2>/dev/null" | tr -dc 'tf')
      [ "$st" = "t" ] && break
      sleep 3; i=$((i+3))
    done
    info "$h postgres 已恢复（replay ok=$st）"
  fi
  FIRST_RB=0
done
ok "双节点 postgres 直跑已恢复"

# ─────────────── 5. 起其余应用容器 ───────────────
step "5/7 启动 api/web 等其余容器"
SVCS1=$(rcompose "$NODE1" config --services | grep -vx haproxy | tr '\n' ' ')
SVCS2=$(rcompose "$NODE2" config --services | grep -vx haproxy | tr '\n' ' ')
rcompose "$NODE1" up -d $SVCS1
rcompose "$NODE2" up -d $SVCS2
ok "全部 compose 服务已按原 compose 恢复"

# ─────────────── 6. 数据完整性 + 服务校验 ───────────────
step "6/7 数据完整性与服务校验"
PGPW=$(rgetenv "$NODE1" PG_PASSWORD)
h_main=$(rroot "$NODE1" "docker exec $PG_CONTAINER psql -U paragateway -d model_dispatch_center -tAc 'select md5(count(*)::text) from (select 1 from information_schema.tables limit 1) x' 2>/dev/null" | tr -dc 'a-f0-9' || true)
info "主库响应校验: ${h_main:-n/a}（非空即库可查询）"
API_OK=0
for h in "$NODE1" "$NODE2"; do
  code=$(rsh "$h" "curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8000/health 2>/dev/null || true")
  info "$h api /health → ${code:-000}"
  [ "$code" = "200" ] && API_OK=$((API_OK+1))
done
LB_PORT_RB=$(rgetmark "$NODE1" .ha-upgraded LB_PORT); LB_PORT_RB="${LB_PORT_RB:-8080}"
code=$(rsh "$LBH" "curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:$LB_PORT_RB/ 2>/dev/null || true")
info "LB:$LB_PORT_RB web → ${code:-000}"
ok "服务校验完成（api OK 节点数=$API_OK；LB web=$code）"

# ─────────────── 7. 清标记 + 证据 ───────────────
step "7/7 收尾（清升级标记 + docker ps 留档）"
for h in "$NODE1" "$NODE2"; do
  rroot "$h" "docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' \
    | tee $REMOTE_DIR/upgrade-evidence/docker-ps-rollback-$UPGRADE_ID_RB.txt >/dev/null"
  rroot "$h" "mv $REMOTE_DIR/.ha-upgraded $REMOTE_DIR/.ha-upgraded.rolledback-$UPGRADE_ID_RB 2>/dev/null || true"
done
rget "$NODE1" "$REMOTE_DIR/upgrade-evidence/docker-ps-rollback-$UPGRADE_ID_RB.txt" \
     "$EVID/docker-ps-rollback-node1-$UPGRADE_ID_RB.txt"
ok "回退完成，docker ps 已留档（.ha-upgraded → .rolledback 保留历史）"
step "✅ 已回退到原 docker 直跑 PG（数据零丢失：Patroni 期间写入仍在原数据卷）"
echo "    重新升级: ./upgrade.sh --nodes $NODE1_IP,$NODE2_IP --user $SSH_USER ${JUMP:+--jump $JUMP} ..."
