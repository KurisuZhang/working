#!/usr/bin/env bash
# ParaGateway 回切：在【修复归来的那一台（故障时是主库）】上执行，把它重建为现任主库的从库。
#
# 在哪台执行？—— 在【刚修好的那台】上执行。脚本会自己判断本机是哪台、对端是谁。
#   不需要记哪台是「节点 1 / 节点 2」：它读取 .installed 里的两个 IP，本机网卡上有哪个就是本机，
#   另一个即现任主库。
#
# 使用场景：某一台故障后在另一台执行过 failover.sh；现在故障的那台修好了，要让它回到集群。
#
# ⚠ 执行前必须保证本机的 PostgreSQL / Redis 容器处于【停止】状态。
#   它们仍认为自己是主库。若在网络已通的情况下让它们继续运行，会与现任主库形成「双主」，数据分叉。
#   本脚本第 0 步会先停掉它们，但「网络已通、容器还在跑」的那一瞬间仍有风险，
#   所以最稳妥的顺序是：先在控制台/本机停掉容器 → 再恢复网络 → 再执行本脚本。
#   （机器重启后容器会自启：重启完成的第一时间就执行本脚本，或在控制台先停掉容器。）
#
# 本脚本会【删除本机的全部数据库数据】并从现任主库重新复制。
#   本机故障后它上面不再有新数据（新写入都发生在现任主库），所以这样做是安全的；
#   但故障前未复制出去的事务本来就已经丢失，本脚本无法找回。
#
# 用法（root）：
#   sudo ./rejoin-as-standby.sh                    # 完整回切
#   sudo ./rejoin-as-standby.sh --lb-only          # 本机已是健康从库，只是没在负载池里：只做第 7 步
#   sudo ./rejoin-as-standby.sh --dir /其它/部署目录
#
# 需要：本机能用集群密钥 SSH 到对端（deploy.sh 部署时自动配置）。
set -euo pipefail

DIR=""
LB_ONLY=0        # --lb-only：节点已经是健康的从库成员，只执行第 7 步「重新加入负载均衡」
while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR="$2"; shift 2 ;;
    --lb-only) LB_ONLY=1; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done
[ "$(id -u)" -eq 0 ] || { echo "请用 root 执行：sudo $0" >&2; exit 1; }
DIR="${DIR:-/opt/paragateway-ha}"
DIR="$(cd "$DIR" 2>/dev/null && pwd -P)" || { echo "目录不存在: $DIR" >&2; exit 1; }
[ -f "$DIR/docker-compose.yml" ] && [ -f "$DIR/.env" ] && [ -f "$DIR/.installed" ] \
  || { echo "拒绝执行：$DIR 不是已部署的 ParaGateway 目录" >&2; exit 1; }
# shellcheck disable=SC1091
. "$DIR/.installed"

log()  { printf '\n\033[1;34m[%s]\033[0m %s\n' "$(date +%T)" "$*"; }
ok()   { printf '    \033[1;32m[ OK ]\033[0m %s\n' "$*"; }
die()  { printf '\n\033[1;31m[FAILED]\033[0m %s\n' "$*" >&2; exit 1; }
getenv() { grep "^$1=" "$DIR/.env" | cut -d= -f2-; }
compose() { (cd "$DIR" && docker compose "$@"); }

# ───── 按实际状态推导角色，而不是按部署时的编号 ─────
# .installed 里的 NODE1_IP/NODE2_IP 只代表部署时的初始角色；经过切换+回切后主从会对调。
# 这里用「本机网卡上有哪个 IP」判定本机，另一个就是对端（现任主库）。
ips="$(hostname -I)"
for cand in "$NODE1_IP" "$NODE2_IP"; do
  if printf '%s\n' $ips | grep -qx "$cand"; then MY_IP="$cand"; fi
done
[ -n "${MY_IP:-}" ] || die "本机（${ips// /,}）不是集群成员（$NODE1_IP / $NODE2_IP）"
if [ "$MY_IP" = "$NODE1_IP" ]; then NEW_MASTER="$NODE2_IP"; else NEW_MASTER="$NODE1_IP"; fi
# 推送 HAProxy 配置到 LB 节点时用的 SSH 用户（部署时的 SSH 用户，两台相同）
REJOIN_SSH_USER="${SSH_USER:-ubuntu}"
# 连接对端用【集群专用密钥】（deploy.sh 的 setup_node_trust 装的，在部署用户的 ~/.ssh/paragateway-ha）。
# 本脚本以 root 运行，而密钥属于部署用户，所以要切换到该用户身份去连，且不允许回退到别的身份。
#
# 远端命令一律【经 stdin 传给对端的 bash -s】，不拼进 su -c 的字符串里。
# 原因：拼字符串时，命令里的 ; && | 等字符会先被本机的 su/bash 解释（例如统计页 URL 末尾的 ";csv"
# 会被当成命令分隔符，远端去执行一个叫 csv 的命令而报 127）。走 stdin 则任何字符都原样到达对端。
# su -c 运行在部署用户自己的登录环境里，所以 \$HOME 在对端展开为该用户的家目录
PEER_SSH_BASE=(ssh -i "\$HOME/.ssh/paragateway-ha" -o IdentitiesOnly=yes -o BatchMode=yes
               -o ConnectTimeout=8 -o StrictHostKeyChecking=yes "$REJOIN_SSH_USER@$NEW_MASTER")
# $1 = 要在对端执行的脚本（一段 bash），原样经 stdin 传过去
peer_ssh() { printf '%s\n' "$1" | su -s /bin/bash "$REJOIN_SSH_USER" -c "bash -c '${PEER_SSH_BASE[*]} bash -s'"; }
PEER_SSH_OK=""
peer_ssh_ready() {
  [ "$PEER_SSH_OK" = "1" ] && return 0
  peer_ssh 'true' >/dev/null 2>&1 && PEER_SSH_OK=1
}

if [ "$LB_ONLY" = "1" ]; then
  # --lb-only：跳过会停容器/清数据的第 0–6 步，直接做第 7 步。
  # 前置条件：本机已是健康的从库（复制正常、应用已启动）。这里核对一下，避免误用。
  [ "$(docker exec paragateway-postgres psql -U paragateway -d postgres -tAc 'SELECT pg_is_in_recovery()' 2>/dev/null)" = "t" ] \
    || die "--lb-only 只能在【健康的从库】上执行；本机 PostgreSQL 不是从库（或是主库/未运行）。完整回切请不带 --lb-only"
  curl -fsS -m 5 http://127.0.0.1:5000/health >/dev/null 2>&1 || die "本机 API 不健康，先排查后再执行 --lb-only"
  # Web 必须在运行，否则加回负载池后 HAProxy 也会把它判为 DOWN。
  # 回切中途失败的节点上 Web 常常是停着的，这里直接把它拉起来，而不是让人再去找原因。
  if [ "$(docker inspect -f '{{.State.Running}}' paragateway-web 2>/dev/null)" != "true" ]; then
    log "--lb-only：Web 未在运行，先启动 Web"
    compose up -d web >/dev/null || die "启动 Web 失败。排查: docker compose ps web; docker logs paragateway-web --tail 30"
  fi
  for i in $(seq 1 30); do [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/)" = "200" ] && break; sleep 3; done
  [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/)" = "200" ] \
    || die "本机 Web 未就绪。若 API 刚恢复，看门狗可能还在等待确认（最多约 30 秒），稍后重试。排查: journalctl -u paragateway-watchdog -n 10"
  # 看门狗必须处于启用状态，否则本节点的 Web 之后失去保护
  if [ ! -f "$DIR/.watchdog-enabled" ] || [ "$(systemctl is-active paragateway-watchdog)" != "active" ]; then
    touch "$DIR/.watchdog-enabled"; systemctl enable paragateway-watchdog >/dev/null 2>&1 || true; systemctl restart paragateway-watchdog
    [ "$(systemctl is-active paragateway-watchdog)" = "active" ] || die "看门狗未能启动。查看: systemctl status paragateway-watchdog"
    log "--lb-only：已启用看门狗"
  fi
  log "--lb-only：本机已是健康从库，跳过第 0–6 步，直接重新加入负载均衡"
  REJOIN_LB_ONLY_JUMP=1
fi

if [ "${REJOIN_LB_ONLY_JUMP:-0}" != "1" ]; then
# ───── 0. 先把本机数据库停掉（防止双主）─────
log "0/8 停止本机的数据库与数据服务（防止与现任主库形成双主）"
# 先停看门狗并撤掉它的启用标记。
# 否则旧的看门狗进程仍在运行：第 4 步刚启动 Web 时 API 还没就绪，它会判定「API 不健康」而把 Web 再停掉，
# 结果回切看似成功、本节点却不在负载池里。标记要到第 6 步（复制已确认）才重新创建。
systemctl stop paragateway-watchdog >/dev/null 2>&1 || true
rm -f "$DIR/.watchdog-enabled"
compose stop postgres redis api web haproxy >/dev/null 2>&1 || true
docker rm -f paragateway-postgres paragateway-redis >/dev/null 2>&1 || true
ok "本机 PostgreSQL / Redis 容器已停止并移除"

# ───── 1. 确认现任主库（节点 2）确实是可写主库 ─────
log "1/8 确认对端（$NEW_MASTER）是现任主库"
REPPW="$(getenv REPLICATION_PASSWORD)"
PGPW="$(getenv PG_PASSWORD)"
# 用一次性容器从本机连过去查
probe() { docker run --rm --network host -e PGPASSWORD="$PGPW" postgres:18 psql -h "$NEW_MASTER" -p 5432 -U paragateway -d postgres -tAc "$1" 2>/dev/null; }
timeout 10 bash -c "echo > /dev/tcp/$NEW_MASTER/5432" 2>/dev/null || die "连不上对端的 PostgreSQL（$NEW_MASTER:5432）"
[ "$(probe "SELECT pg_is_in_recovery()")" = "f" ] || die "对端 $NEW_MASTER 不是主库（仍在恢复模式）。请先在对端上执行 failover.sh"
ok "对端 $NEW_MASTER 是可写主库"

# 复制账号与复制槽在节点 2 上是否就绪（它们是随数据目录复制过来的，通常都在）
[ "$(probe "SELECT count(*) FROM pg_roles WHERE rolname='replicator' AND rolreplication")" = "1" ] || die "对端 $NEW_MASTER 上缺少复制账号 replicator"
# 旧槽 standby_node2 是「节点 2 当从库时」用的；现在角色对调，需要为节点 1 建一个新槽
# 复制槽名按本机 IP 生成，角色对调后也不会与旧的槽冲突
SLOT="standby_$(printf '%s' "$MY_IP" | tr '.' '_')"
[ "$(probe "SELECT count(*) FROM pg_replication_slots WHERE slot_name='$SLOT'")" = "1" ] \
  || probe "SELECT pg_create_physical_replication_slot('$SLOT')" >/dev/null
ok "复制账号与复制槽 $SLOT 已就绪"

# ───── 2. 清空本机数据目录，从节点 2 重新 basebackup ─────
log "2/8 清空本机数据库数据，从对端重新复制"
# 这一步会删除本机 PostgreSQL / Redis 的全部数据
compose stop postgres redis >/dev/null 2>&1 || true
rm -rf -- "$DIR/data/postgres" "$DIR/data/redis"
mkdir -p "$DIR/data/postgres" "$DIR/data/redis"
chown 999:999 "$DIR/data/postgres"
docker run --rm --user 999:999 --network host \
  -v "$DIR/data/postgres:/var/lib/postgresql" \
  -e PGPASSWORD="$REPPW" \
  postgres:18 \
  pg_basebackup -h "$NEW_MASTER" -p 5432 -U replicator -D /var/lib/postgresql/18/docker \
    -Fp -Xs -R -S "$SLOT" -c fast
[ -f "$DIR/data/postgres/18/docker/standby.signal" ] || die "basebackup 未生成 standby.signal"
ok "已从对端 $NEW_MASTER 复制数据，standby.signal 已生成"

# ───── 3. 改本节点的配置，回到「从库」角色 ─────
log "3/8 配置改回从库角色"
# 如果执行过 failover.sh，本机 docker-compose.yml 里的 redis 已被改成主库、api 已指向本地。
# 统一按「从库节点」的规则重写这三处。
python3 - "$DIR/docker-compose.yml" "$NEW_MASTER" <<'PY'
import sys, json, re
p, master = sys.argv[1], sys.argv[2]
s = open(p).read()
m = re.search(r'command: (\["redis-server".*?\])', s); assert m, "找不到 redis command"
cmd = json.loads(m.group(1))
# 去掉已有的复制相关参数，再按从库加上
out, skip = [], 0
arity = {"--replicaof": 2, "--replica-read-only": 1}
for a in cmd:
    if skip > 0: skip -= 1; continue
    if a in arity: skip = arity[a]; continue
    out.append(a)
out += ["--replica-read-only", "yes", "--replicaof", master, "6379"]
s = s.replace(m.group(0), "command: " + json.dumps(out))
# API 改连现任主库
s = re.sub(r"Host=[^;]+;", "Host=%s;" % master, s)
s = re.sub(r"(ConnectionStrings__Redis: )\S+?:6379", r"\g<1>%s:6379" % master, s)
s = re.sub(r"(PGHOST: )\S+", r"\g<1>%s" % master, s)
open(p, "w").write(s)
PY
grep -q "Host=$NEW_MASTER;" "$DIR/docker-compose.yml" || die "改写数据库指向失败"
# postgresql 配置换成从库版
if [ -f "$DIR/ha/postgresql_standby.conf" ]; then
  cp -f "$DIR/ha/postgresql_standby.conf" "$DIR/conf/postgresql/postgresql.conf"
fi
ok "本节点已配置为连对端 $NEW_MASTER 的从库"

# ───── 4. 启动本节点数据库（从库）与应用 ─────
log "4/8 启动本节点数据库与应用"
compose up -d postgres redis >/dev/null || die "数据库启动失败"
for i in $(seq 1 40); do
  [ "$(compose ps --format '{{.Service}} {{.Health}}' 2>/dev/null | grep -c 'postgres healthy')" = "1" ] && break; sleep 3
done
[ "$(compose ps --format '{{.Service}} {{.Health}}' | grep -c 'postgres healthy')" = "1" ] || die "本节点 PostgreSQL 未就绪"
[ "$(docker exec paragateway-postgres psql -U paragateway -d postgres -tAc 'SELECT pg_is_in_recovery()')" = "t" ] || die "本节点 PostgreSQL 未处于从库恢复模式"
ok "本节点 PostgreSQL 已作为从库运行"

compose up -d api web >/dev/null || die "应用启动失败"
for i in $(seq 1 40); do curl -fsS -m 5 http://127.0.0.1:5000/health >/dev/null 2>&1 && break; sleep 3; done
curl -fsS -m 5 http://127.0.0.1:5000/health >/dev/null || die "本节点 API 不健康"
# Web 也要确认在运行：HAProxy 的后端是 Web:8000，Web 没起来本节点就进不了负载池。
for i in $(seq 1 30); do curl -s -m 5 -o /dev/null http://127.0.0.1:8000/ && break; sleep 3; done
web_code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/)
[ "$web_code" = "200" ] || die "本节点 Web 未就绪（HTTP $web_code）。排查: docker compose ps web; docker logs paragateway-web --tail 30"
ok "本节点 API + Web 已启动（连对端主库 $NEW_MASTER）"

# ───── 5. 确认复制已建立 ─────
log "5/8 确认复制"
RP="$(getenv REDIS_PASSWORD)"
# PostgreSQL：从节点 2 查它有没有收到本节点的流复制连接
n=$(probe "SELECT count(*) FROM pg_stat_replication WHERE state='streaming'")
[ "${n:-0}" -ge 1 ] || die "对端 $NEW_MASTER 未看到来自本节点的流复制。排查: docker logs paragateway-postgres"
ok "PostgreSQL 流复制已建立（本机 $MY_IP ← 对端 $NEW_MASTER）"
role=$(docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning info replication | grep '^role:' | cut -d: -f2 | tr -d '\r')
link=$(docker exec paragateway-redis redis-cli -a "$RP" --no-auth-warning info replication | grep '^master_link_status:' | cut -d: -f2 | tr -d '\r')
[ "$role" = "slave" ] && [ "$link" = "up" ] || die "Redis 复制未建立（role=$role link=$link）"
ok "Redis 复制已建立（本机是 $NEW_MASTER 的从库）"

# ───── 6. 恢复看门狗 ─────
# 看门狗负责「API 不健康时停掉 Web，恢复后再拉起」。
# 它只有在节点【确实已完成回切、是集群的正式成员】后才能启用：在一台还没回切的旧主库上，
# 看门狗会因为 API 恢复而把 Web 拉起来，让 HAProxy 把流量送到一个连着过期数据库的节点。
# 所以用标记文件 .watchdog-enabled 作为开关：到这里（复制已确认）才创建，并启动服务。
log "6/8 恢复看门狗"
touch "$DIR/.watchdog-enabled"
systemctl daemon-reload
systemctl enable paragateway-watchdog >/dev/null 2>&1 || true
systemctl restart paragateway-watchdog
sleep 1
[ "$(systemctl is-active paragateway-watchdog)" = "active" ] || die "看门狗未能启动。查看: systemctl status paragateway-watchdog"
ok "看门狗已启动（本机已是正式成员）"
fi   # end of steps 0-6 (skipped by --lb-only)

# ───── 7. 重新加入负载均衡 ─────
# failover.sh 当时把本机从 HAProxy 后端里删掉了（那时本机确实不可用）。
# 这一步必须把它加回去，否则回切后只剩一台在服务：数据库有冗余了，应用层却没有。
#
# LB 在哪台？规则是【LB 永远跟着主库走】（应用必须连主库，HAProxy 也放在主库那台）。
# failover.sh 在哪台执行就把 LB 带到哪台，所以本脚本里 LB 一定在【对端】（现任主库）。
# 不要用 .installed 的 LB_NODE 来判断：它只记录部署时的初始位置，切换后就过时了。
log "7/8 重新加入负载均衡（LB 在现任主库 $NEW_MASTER 上）"
[ -f "$DIR/ha/haproxy.cfg" ] || die "找不到 HAProxy 模板 $DIR/ha/haproxy.cfg，无法重新渲染后端"
LB_IP="$NEW_MASTER"
rend=/tmp/haproxy.rejoin.$$.cfg
python3 - "$DIR/ha/haproxy.cfg" "$NODE1_IP" "$NODE2_IP" "${LB_PORT:-8080}" "$rend" <<'PY'
import sys
tpl, n1, n2, port, out = sys.argv[1:6]
s = open(tpl).read()
for ph, val in (("__NODE1_IP__", n1), ("__NODE2_IP__", n2), ("__VIP_PORT__", port), ("__BIND__", "*")):
    assert ph in s, "模板缺少占位符 " + ph
    s = s.replace(ph, val)
assert "__" not in s, "仍有未替换占位符"
open(out, "w").write(s)
PY
grep -q "server node1 $NODE1_IP:8000" "$rend" && grep -q "server node2 $NODE2_IP:8000" "$rend" \
  || { rm -f "$rend"; die "渲染结果缺少后端条目"; }
# 本机此时不是主库，绝不能在本机跑 HAProxy（否则会出现第二个入口）
compose stop haproxy >/dev/null 2>&1 || true
docker rm -f paragateway-haproxy >/dev/null 2>&1 || true
# 先确认能用集群密钥连到对端，再动配置；不通就停下来并给出手工步骤，不做半截操作。
if ! peer_ssh_ready; then
  cp -f "$rend" "$DIR/haproxy.rejoin.rendered.cfg"; chmod 644 "$DIR/haproxy.rejoin.rendered.cfg"; rm -f "$rend"
  die "本机无法用集群密钥 SSH 到 LB 节点 $REJOIN_SSH_USER@$LB_IP，无法自动把本机加回负载均衡。
    数据库复制和应用都已恢复，只差这一步。
    (a) 这把密钥由 deploy.sh 的「节点互信」步骤安装。若本机是重装过系统的节点，密钥可能已丢失；
        在【对端】上重新分发即可（对端的密钥仍然有效）:
        scp ~$REJOIN_SSH_USER/.ssh/paragateway-ha* $REJOIN_SSH_USER@$MY_IP:.ssh/
    (b) 或手工完成（渲染好的配置已存到 $DIR/haproxy.rejoin.rendered.cfg）:
        scp $DIR/haproxy.rejoin.rendered.cfg $REJOIN_SSH_USER@$LB_IP:/tmp/haproxy.cfg
        ssh $REJOIN_SSH_USER@$LB_IP 'sudo install -m 0644 /tmp/haproxy.cfg $DIR/conf/haproxy/haproxy.cfg && rm /tmp/haproxy.cfg && (cd $DIR && sudo docker compose up -d --force-recreate haproxy)'"
fi
# 配置文件用 scp 传（同样走集群密钥），命令用 peer_ssh（经 stdin 传 bash）。两者各走各的通道。
install -m 644 -o "$REJOIN_SSH_USER" -g "$REJOIN_SSH_USER" "$rend" "$DIR/haproxy.rejoin.rendered.cfg"
rm -f "$rend"
su -s /bin/bash "$REJOIN_SSH_USER" -c "scp -q -i \$HOME/.ssh/paragateway-ha -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes $DIR/haproxy.rejoin.rendered.cfg $REJOIN_SSH_USER@$LB_IP:/tmp/haproxy.rejoin.in" \
  || die "把 HAProxy 配置推送到 LB 节点 $LB_IP 失败"
peer_ssh "sudo -n install -m 0644 /tmp/haproxy.rejoin.in $DIR/conf/haproxy/haproxy.cfg && rm -f /tmp/haproxy.rejoin.in && cd $DIR && sudo -n docker compose up -d --force-recreate haproxy >/dev/null" \
  || die "在 LB 节点 $LB_IP 重建 HAProxy 失败"
# 验证：LB 上必须同时有两条后端且都是 UP（统计页只监听 LB 本机，经 SSH 去读）
waited=0; n=0
while [ "$waited" -lt 60 ]; do
  n=$(peer_ssh "curl -sf -m 5 'http://127.0.0.1:8404/;csv'" 2>/dev/null | python3 -c '
import csv, sys
rows = list(csv.reader(sys.stdin)); h = [c.lstrip("# ").strip() for c in rows[0]]
up = [dict(zip(h, r)) for r in rows[1:]]
print(sum(1 for d in up if d.get("pxname") == "gateway_nodes" and d.get("svname") != "BACKEND" and d.get("status") == "UP"))
' 2>/dev/null | tail -1)
  [ "${n:-0}" = "2" ] && break
  sleep 3; waited=$((waited+3))
done
[ "${n:-0}" = "2" ] || die "LB（$LB_IP）上未出现两个 UP 的后端（当前 ${n:-0}/2，已等 ${waited}s）。在 LB 节点执行查看: curl -s http://127.0.0.1:8404/;csv"
ok "本机已重新加入负载均衡：LB $LB_IP:${LB_PORT:-8080} 上两个后端均为 UP"

# ───── 8. 汇总 ─────
log "8/8 回切完成"
cat <<EOF

  现任主库      $NEW_MASTER   （对外入口 http://$NEW_MASTER:${LB_PORT:-8080}）
  本节点        $MY_IP   已重建为从库，承载应用流量并参与负载均衡

  说明：failover.sh 与 rejoin-as-standby.sh 都按【实际角色】判断，不依赖节点编号。
        · 哪一台故障：在【另一台】上执行 failover.sh
        · 故障节点修复后：在【它上面】执行 rejoin-as-standby.sh
        角色可能在多次切换后与最初部署时不同（哪台是主库以上面的「现任主库」为准）。

  查看负载均衡状态（在 LB 节点 $LB_IP 上执行）: curl -s http://127.0.0.1:8404/;csv
EOF
