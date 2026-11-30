#!/usr/bin/env bash
# 部署主流程（被 deploy.sh source）：按顺序拉起两节点与 LB

# 安装看门狗（systemd 服务，随机器自启）。两节点都装。
# 作用：API 不健康时停掉本节点 Web，让 HAProxy 能摘除；API 恢复后自动拉起 Web。
install_watchdog() {
  local svc="$WORK/paragateway-watchdog.service"
  sed "s|__PARAGATEWAY_DIR__|$REMOTE_DIR|g" "$PKG_DIR/ha/paragateway-watchdog.service" > "$svc"
  grep -q "__" "$svc" && die "watchdog service 仍有未替换占位符"
  for h in "$NODE1" "$NODE2"; do
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$PKG_DIR/ha/watchdog.sh" "$h:$REMOTE_DIR/conf/watchdog.sh"
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$svc" "$h:/tmp/paragateway-watchdog.service"
    # 全新部署的节点本身就是集群成员，直接创建看门狗启用标记（看门狗没有标记时只待命）
    rroot "$h" "install -m 0644 /tmp/paragateway-watchdog.service /etc/systemd/system/paragateway-watchdog.service && rm -f /tmp/paragateway-watchdog.service && chmod 755 $REMOTE_DIR/conf/watchdog.sh && touch $REMOTE_DIR/.watchdog-enabled && systemctl daemon-reload && systemctl enable paragateway-watchdog >/dev/null 2>&1 && systemctl restart paragateway-watchdog"
    systemctl_state=$(rsh "$h" "systemctl is-active paragateway-watchdog")
    [ "$systemctl_state" = "active" ] || die "$h 上看门狗未运行（$systemctl_state）"
    ok "$h 看门狗已启动"
  done
}

# 节点 1：数据库主库 → 等 healthy → API（执行迁移/种子）→ Web
deploy_master() {
  step "3/8 节点 1 $NODE1_IP：PostgreSQL 主库 + Redis 主库"
  rcompose "$NODE1" "up -d postgres redis" || die "节点 1 数据库启动失败"
  wait_for "节点 1 PostgreSQL 就绪" 120 rcompose "$NODE1" "ps --format '{{.Service}} {{.Health}}' | grep -q 'postgres healthy'"
  wait_for "节点 1 Redis 就绪"       90 rcompose "$NODE1" "ps --format '{{.Service}} {{.Health}}' | grep -q 'redis healthy'"

  # 复制账号由 init 脚本在首次初始化时创建，确认它存在
  local n; n=$(rroot "$NODE1" "docker exec paragateway-postgres psql -U paragateway -d model_dispatch_center -tAc \"SELECT count(*) FROM pg_roles WHERE rolname='replicator' AND rolreplication\"" | tr -dc '0-9')
  [ "$n" = "1" ] || die "复制账号 replicator 未创建（init 脚本是否执行？）"
  ok "复制账号 replicator 已就绪"
  # 复制槽：保证从库断连期间主库保留 WAL
  rroot "$NODE1" "docker exec paragateway-postgres psql -U paragateway -d model_dispatch_center -tAc \"SELECT pg_create_physical_replication_slot('standby_node2')\"" >/dev/null 2>&1 || true
  ok "复制槽 standby_node2 已创建"

  step "4/8 节点 1：API + Web"
  # API 首次启动会执行 EF 迁移 + 种子数据 + 分区脚本，耗时较长；必须等它完成后再起节点 2 的 API，
  # 否则两个副本并发执行 DDL 会冲突。
  rcompose "$NODE1" "up -d api web" || die "节点 1 应用启动失败"
  wait_for "节点 1 API 健康（含首次数据库迁移）" 300 rsh "$NODE1" "curl -fsS -m 5 http://127.0.0.1:5000/health"
  wait_for "节点 1 Web 响应" 120 rsh "$NODE1" "curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/ | grep -qE '^(200|30[1278])\$'"
}

# 节点 2：pg_basebackup 建从库 → 启动从库 + Redis 从库 → API + Web
deploy_standby() {
  step "5/8 节点 2 $NODE2_IP：PostgreSQL 从库 + Redis 从库"
  local rdir="$REMOTE_DIR"
  # 从库数据目录必须为空才能 basebackup；属主必须是容器内 postgres 用户（uid 999）
  rroot "$NODE2" "set -e
    if [ -n \"\$(ls -A $rdir/data/postgres 2>/dev/null)\" ]; then
      echo '从库数据目录非空，跳过 basebackup'
      exit 0
    fi
    rm -rf $rdir/data/postgres/* $rdir/data/postgres/.[!.]* 2>/dev/null || true
    mkdir -p $rdir/data/postgres
    # 以容器内 postgres 用户（uid 999）运行，产物属主一次到位；该目录须预先 chown 999:999
    docker run --rm --user 999:999 --network host \\
      -v $rdir/data/postgres:/var/lib/postgresql \\
      -e PGPASSWORD=\"\$(grep '^REPLICATION_PASSWORD=' $rdir/.env | cut -d= -f2-)\" \\
      postgres:18 \\
      pg_basebackup -h $NODE1_IP -p 5432 -U replicator -D /var/lib/postgresql/18/docker \\
        -Fp -Xs -P -R -S standby_node2 -c fast
    chown -R 999:999 $rdir/data/postgres
    echo basebackup-done"
  rroot "$NODE2" "ls $rdir/data/postgres/18/docker/standby.signal >/dev/null 2>&1" || die "basebackup 未生成 standby.signal"
  ok "pg_basebackup 完成，standby.signal 已生成"

  rcompose "$NODE2" "up -d postgres redis" || die "节点 2 数据库启动失败"
  wait_for "节点 2 PostgreSQL 从库就绪" 120 rcompose "$NODE2" "ps --format '{{.Service}} {{.Health}}' | grep -q 'postgres healthy'"
  wait_for "节点 2 Redis 从库就绪"       90 rcompose "$NODE2" "ps --format '{{.Service}} {{.Health}}' | grep -q 'redis healthy'"
  # 确认流复制已建立
  wait_for "PostgreSQL 流复制已建立" 90 rroot "$NODE1" "docker exec paragateway-postgres psql -U paragateway -d postgres -tAc \"SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'\" | grep -qv '^0\$'"
  wait_for "Redis 复制已建立" 60 rroot "$NODE2" "docker exec paragateway-redis redis-cli -a \"\$(grep '^REDIS_PASSWORD=' $REMOTE_DIR/.env | cut -d= -f2-)\" --no-auth-warning info replication | grep -q 'master_link_status:up'"

  step "5b 节点 2：API + Web（连节点 1 主库）"
  rcompose "$NODE2" "up -d api web" || die "节点 2 应用启动失败"
  wait_for "节点 2 API 健康" 240 rsh "$NODE2" "curl -fsS -m 5 http://127.0.0.1:5000/health"
  wait_for "节点 2 Web 响应" 120 rsh "$NODE2" "curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/ | grep -qE '^(200|30[1278])\$'"
}

# LB 节点：启动 HAProxy
deploy_lb() {
  step "6/8 LB 节点 $LB_IP：HAProxy"
  # --force-recreate：配置是单文件 bind mount，覆盖后 HAProxy 不会自动重载，
  # 而 compose 因定义未变会判定「无需重建」。强制重建保证用的一定是当前配置。
  rcompose "$LB_HOST" "up -d --force-recreate haproxy" || die "HAProxy 启动失败"
  wait_for "HAProxy 监听 $LB_PORT" 60 rsh "$LB_HOST" "timeout 3 bash -c 'echo > /dev/tcp/127.0.0.1/$LB_PORT'"
}

# 最终验证
verify() {
  step "7/8 验证"
  # 读 HAProxy 统计页的 CSV（只监听 LB 节点本机 127.0.0.1:8404）。
  # 健康检查是 inter 3s / rise 2，HAProxy 刚启动时后端还没被检查够次数，所以要轮询等待，
  # 不能只读一次就下结论。按表头名取列：CSV 第一列表头带 "# " 前缀，按列号硬编码容易错位。
  local waited=0 up=0
  while [ "$waited" -lt 60 ]; do
    up=$(rroot "$LB_HOST" "curl -sf -m 5 'http://127.0.0.1:8404/;csv'" 2>/dev/null | python3 -c '
import csv, sys
rows = list(csv.reader(sys.stdin))
h = [c.lstrip("# ").strip() for c in rows[0]]
n = 0
for r in rows[1:]:
    d = dict(zip(h, r))
    if d.get("pxname") == "gateway_nodes" and d.get("svname") != "BACKEND" and d.get("status") == "UP": n += 1
print(n)
' 2>/dev/null | tail -1)
    [ "$up" = "2" ] && break
    sleep 3; waited=$((waited+3))
  done
  rroot "$LB_HOST" "curl -sf -m 5 'http://127.0.0.1:8404/;csv'" | python3 -c '
import csv, sys
rows = list(csv.reader(sys.stdin)); h = [c.lstrip("# ").strip() for c in rows[0]]
for r in rows[1:]:
    d = dict(zip(h, r))
    if d.get("pxname") == "gateway_nodes" and d.get("svname") != "BACKEND":
        print("    后端 %s 状态 %s（检查 %s）" % (d["svname"], d["status"], d.get("check_status", "")))
'
  [ "$up" = "2" ] || die "HAProxy 后端未全部 UP（${up:-0}/2，已等 ${waited}s）。查看: ssh $LB_HOST 'curl -s http://127.0.0.1:8404/;csv'"
  ok "HAProxy 两个后端均 UP"

  # 经 LB 入口访问，确认能拿到页面
  wait_for "经 LB 入口访问 Web" 60 rsh "$LB_HOST" "curl -s -m 8 -o /dev/null -w '%{http_code}' http://127.0.0.1:$LB_PORT/ | grep -qE '^(200|30[1278])\$'"

  # PG 复制状态。注意 replay_lag 为 NULL 表示从库【已完全追平】（不是没有连接），
  # 所以要按「有没有复制连接」先分情况，再把 interval 换算成毫秒。
  local lag
  lag=$(rroot "$NODE1" "docker exec paragateway-postgres psql -U paragateway -d postgres -tAc \"SELECT CASE WHEN count(*) = 0 THEN '无复制连接（从库未连上，请排查）' WHEN max(replay_lag) IS NULL THEN '0 ms（已追平），1 个从库' ELSE round(extract(epoch FROM max(replay_lag))*1000)::text || ' ms，' || count(*)::text || ' 个从库' END FROM pg_stat_replication\"" | tr -d '\r')
  info "PostgreSQL 从库复制：${lag}"
  case "$lag" in 无复制连接*) die "主库上看不到任何流复制连接，从库未在复制。排查: docker logs paragateway-postgres（从库节点）" ;; esac
  ok "部署验证通过"
}

# 写入安装标记，保存部署信息
mark_installed() {
  local i=0
  for h in "$NODE1" "$NODE2"; do
    i=$((i+1))
    rroot "$h" "cat > $REMOTE_DIR/.installed <<EOF
NODE1_IP=$NODE1_IP
NODE2_IP=$NODE2_IP
LB_NODE=$LB_NODE
LB_PORT=$LB_PORT
SSH_USER=$SSH_USER
DEPLOYED_AT=\$(date -Iseconds)
EOF
chown $SSH_USER:$SSH_USER $REMOTE_DIR/.installed"
  done
  rroot "$LB_HOST" "true"   # no-op; keeps structure explicit
}

summary() {
  step "8/8 部署完成"
  cat <<EOF

  ┌──────────────────────────────────────────────────────────────┐
  │  访问入口   http://$LB_IP:$LB_PORT
  │  HAProxy 统计页（仅 LB 节点本机）  http://127.0.0.1:8404/
  │
  │  节点 1（主库）  $NODE1_IP   PostgreSQL 主 / Redis 主 / API / Web / 入口(HAProxy)
  │  节点 2（从库）  $NODE2_IP   PostgreSQL 从 / Redis 从 / API / Web
  │  （以上为部署时的初始角色；故障切换后主从可能对调，脚本按实际状态判断）
  │
  │  数据库账号   paragateway / （见 $REMOTE_DIR/.env 的 PG_PASSWORD）
  │  部署目录     $REMOTE_DIR（两节点相同）
  │
  │  首次使用：打开入口地址 → 系统初始化页面创建管理员账号
  │  故障切换：主库所在节点故障时，在【另一台】上执行
  │              sudo $REMOTE_DIR/failover.sh
  │  回切：      故障节点修好后，在【它上面】执行
  │              sudo $REMOTE_DIR/rejoin-as-standby.sh
  └──────────────────────────────────────────────────────────────┘

EOF
}
