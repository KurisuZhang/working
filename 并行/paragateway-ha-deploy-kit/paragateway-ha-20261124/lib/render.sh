#!/usr/bin/env bash
# 分发离线包、渲染各节点配置、生成密钥（被 deploy.sh source）

RS="rsync -a -e 'ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new'"

# 把本机的离线包推到远端节点并校验
distribute() {
  step "2/8 分发离线包"
  local i=0 n
  for h in "$NODE1" "$NODE2"; do
    i=$((i+1))
    log "推送到节点 $i $h"
    rroot "$h" "mkdir -p $REMOTE_DIR && chown $SSH_USER:$SSH_USER $REMOTE_DIR"
    eval "$RS \"\$PKG_DIR/\" \"$h:$REMOTE_DIR/\""
    n=$(rsh "$h" "ls $REMOTE_DIR/images/*.tar 2>/dev/null | wc -l")
    [ "$n" = "3" ] || die "镜像未完整传到 $h（应有 3 个 tar，实际 $n）"
    rsh "$h" "cd $REMOTE_DIR && sha256sum -c SHA256SUMS --quiet" || die "$h 上的离线包校验失败"
    ok "节点 $i 收到离线包并校验通过"
  done
}

# 导入镜像到节点的 Docker（已存在的镜像跳过）
load_images() {
  local h t first
  for h in "$NODE1" "$NODE2"; do
    log "导入镜像到 $h"
    for t in infra modelapi-api modelapi-web; do
      first=$(rsh "$h" "tar -xOf $REMOTE_DIR/images/$t.tar manifest.json | python3 -c 'import sys,json;print(json.load(sys.stdin)[0][\"RepoTags\"][0])'")
      if rsh "$h" "docker image inspect '$first' >/dev/null 2>&1"; then
        info "$t.tar 已导入，跳过"
      else
        rroot "$h" "docker load -q -i $REMOTE_DIR/images/$t.tar" >/dev/null
        info "$t.tar 已导入"
      fi
    done
    ok "$h 镜像就绪（$(rsh "$h" "docker images --format '{{.Repository}}:{{.Tag}}' | grep -cE '^(postgres:18|redis:7-alpine|haproxy:3.2-alpine|busybox:1.36|modelapi-(api|web):catl-v2.5)$'")/6）"
  done
}

# ───────────── 配置渲染 ─────────────
# 所有节点渲染同一份完整 compose，只替换变量；非 LB 节点只是不启动 haproxy 服务。
# 这样模板只有「变量替换」，没有「结构改写」，不会因正则删段落而出错。
#
# API / Web 的数据库指向：两个节点都连【节点 1 的主库】。
#   master  → 用 docker 网络内的容器名 postgres / redis
#   standby → 用节点 1 的宿主机 IP（经映射端口）
# 原因：API 启动时要执行迁移和种子写入（Program.cs: MigrateAsync + Seed），连只读从库会启动失败。
render_compose() {
  local role="$1" pg_host redis_host redis_cmd
  if [ "$role" = "master" ]; then
    pg_host="postgres"; redis_host="redis"
    redis_cmd='["redis-server","--appendonly","yes","--requirepass","${REDIS_PASSWORD}","--masterauth","${REDIS_PASSWORD}"]'
  else
    pg_host="$NODE1_IP"; redis_host="$NODE1_IP"
    redis_cmd='["redis-server","--appendonly","yes","--requirepass","${REDIS_PASSWORD}","--masterauth","${REDIS_PASSWORD}","--replica-read-only","yes","--replicaof","'"$NODE1_IP"'","6379"]'
  fi
  python3 - "$PKG_DIR/ha/docker-compose.template.yml" "$pg_host" "$redis_host" "$redis_cmd" <<'PY'
import sys
tpl, pg_host, redis_host, redis_cmd = sys.argv[1:5]
s = open(tpl).read()
# 占位符在注释里也会出现，所以不按精确数量断言；只要求「代码行里确实被替换过」且「替换后无残留」
for ph in ("__PG_HOST__", "__REDIS_HOST__", "__REDIS_COMMAND__"):
    assert ph in s, "模板缺少占位符 " + ph
s = s.replace("__PG_HOST__", pg_host).replace("__REDIS_HOST__", redis_host).replace("__REDIS_COMMAND__", redis_cmd)
assert "__PG_HOST__" not in s and "__REDIS_" not in s, "仍有未替换占位符"
sys.stdout.write(s)
PY
}

# HAProxy 配置：替换节点 IP、端口与监听地址
render_haproxy() {
  python3 - "$PKG_DIR/ha/haproxy.cfg" "$NODE1_IP" "$NODE2_IP" "$LB_PORT" <<'PY'
import sys
tpl, n1, n2, port = sys.argv[1:5]
s = open(tpl).read()
# 占位符在注释里也会出现，所以不按精确数量断言；替换后统一检查残留
for ph, val in (("__NODE1_IP__", n1), ("__NODE2_IP__", n2), ("__VIP_PORT__", port), ("__BIND__", "*")):
    assert ph in s, "模板缺少占位符 " + ph
    s = s.replace(ph, val)
assert "__" not in s, "仍有未替换占位符"
sys.stdout.write(s)
PY
}

# 生成两节点共用的 .env（内容写入调用方给的临时文件）
# 用 python 生成，避免 bash heredoc 里 $ 与密码字符的转义问题
render_env() {
  local out="$1"
  python3 - "$out" "$REMOTE_DIR" "$LB_IP" "$LB_PORT" "$PLATFORM_NAME" "$LICENSE_SKIP" \
    "$(rand_pass 32)" "$(rand_pass 32)" "$(rand_pass 32)" "$(rand_pass 64)" <<'PY'
import sys, os
out, rdir, lb_ip, lb_port, name, lic_skip, pg_pw, rep_pw, redis_pw, jwt = sys.argv[1:11]
content = f"""# ParaGateway HA 运行时密钥 —— 由 deploy.sh 自动生成，两节点共用。权限 600，勿外传、勿入库。
PG_USER=paragateway
PG_DATABASE=model_dispatch_center
PG_PASSWORD={pg_pw}
REPLICATION_PASSWORD={rep_pw}
REDIS_PASSWORD={redis_pw}
JWT_KEY={jwt}
APP_TAG=catl-v2.5
DATA_DIR={rdir}/data
CONF_DIR={rdir}/conf
PUBLIC_BASE_URL=http://{lb_ip}:{lb_port}
PLATFORM_NAME={name}
LICENSE_SKIP_VALIDATION={lic_skip}
NODE_BIND=0.0.0.0
LB_BIND=0.0.0.0
LB_PORT={lb_port}
"""
fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(content)
PY
}

# 把渲染好的配置写到节点上
# $1=host  $2=role(master|standby)  $3=本地 .env  $4=本地 compose  $5=本地 haproxy.cfg(可空)
write_node_config() {
  local h="$1" role="$2" envf="$3" composef="$4" hacf="$5"
  log "写入配置到 $h（角色：$role）"
  rroot "$h" "set -e
    mkdir -p $REMOTE_DIR/conf/postgresql/init $REMOTE_DIR/conf/haproxy $REMOTE_DIR/conf/app $REMOTE_DIR/data/postgres $REMOTE_DIR/data/redis
    chown -R $SSH_USER:$SSH_USER $REMOTE_DIR/conf $REMOTE_DIR/data"
  scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$envf" "$h:$REMOTE_DIR/.env"
  scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$composef" "$h:$REMOTE_DIR/docker-compose.yml"
  # postgresql 配置按角色区分
  scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$PKG_DIR/ha/postgresql_$role.conf" "$h:$REMOTE_DIR/conf/postgresql/postgresql.conf"
  scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$PKG_DIR/ha/pg_hba_master.conf" "$h:$REMOTE_DIR/conf/postgresql/pg_hba.conf"
  scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$PKG_DIR/ha/postgres/master.init.sh" "$h:$REMOTE_DIR/conf/postgresql/init/00-init.sh"
  if [ -n "$hacf" ]; then
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$hacf" "$h:$REMOTE_DIR/conf/haproxy/haproxy.cfg"
  fi
  if [ -n "$LICENSE_FILE" ]; then
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$LICENSE_FILE" "$h:$REMOTE_DIR/conf/app/license.lic"
  fi
  rsh "$h" "chmod 600 $REMOTE_DIR/.env"
  # 从库的数据目录要由 uid 999 写入（pg_basebackup 以该用户运行），属主须预先设好
  if [ "$role" = "standby" ]; then
    rroot "$h" "chown -R 999:999 $REMOTE_DIR/data/postgres"
  fi
  ok "配置已写入（postgresql_$role.conf）"
}
