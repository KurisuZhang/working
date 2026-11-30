#!/usr/bin/env bash
# ParaGateway 故障切换：在【还活着的那一台（当前是从库）】上执行，把它提升为主库并承载全部流量。
#
# 在哪台执行？—— 在【从库】上执行。脚本会自己判断本机是不是从库，不是就拒绝。
#   不需要记哪台是「节点 1 / 节点 2」：经过切换和回切后角色可能已经对调，脚本按实际状态判断。
#
# 前提（必须人工确认）：现任主库已经不能再接受写入。
#   脚本会检查对端的 PostgreSQL：若它仍以可写主库运行，则拒绝执行（否则会出现「双主」）。
#   注意脚本只能判断「对端数据库是否还在写」，无法判断网络分区——
#   若对端只是与本机断网、自身仍在运行并接受写入，这里会误以为它已停。
#   所以执行前仍须人工确认对端确实已停机或已被隔离。
#
# 用法（在从库上，root）：
#   CONFIRM_FAILOVER=YES_I_CONFIRMED_NODE1_IS_ISOLATED ./failover.sh
#   （环境变量名沿用历史名称，与具体是哪台节点无关）
#
# 流程：
#   0 判定角色：本机必须是从库，对端是现任主库
#   1 确认现任主库已不能再接受写入（仍在写则拒绝）
#   2 提升 PostgreSQL 从库 → 主库（pg_ctl promote，以 postgres 用户执行）
#   3 提升 Redis 从库 → 主库（REPLICAOF NO ONE）
#   4 改本节点 API/Redis 的连接指向本地，重启 API + Web
#   5 在本节点启动 HAProxy，对外提供入口（LB 永远跟着主库走）
#   6 等待入口真正可用后输出汇总
#
# 数据：PostgreSQL / Redis 均为【异步复制】，主库宕机前尚未复制过来的事务会丢失（RPO 不为零）。
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "$DIR/.installed" ] || { echo "未找到 $DIR/.installed，这里不是已部署的节点" >&2; exit 1; }
# shellcheck disable=SC1091
. "$DIR/.installed"
[ "$(id -u)" -eq 0 ] || { echo "请用 root 执行：sudo $0" >&2; exit 1; }
command -v docker >/dev/null || { echo "缺少 docker" >&2; exit 1; }
[ -n "${CONFIRM_FAILOVER:-}" ] || { echo "未确认。请先人工确认【现任主库】已停机或已被隔离（不能再用它的数据库），然后执行：
  CONFIRM_FAILOVER=YES_I_CONFIRMED_NODE1_IS_ISOLATED sudo $0
（变量名里的 NODE1 是历史命名，与实际是哪台节点无关）" >&2; exit 1; }
[ "$CONFIRM_FAILOVER" = "YES_I_CONFIRMED_NODE1_IS_ISOLATED" ] || { echo "CONFIRM_FAILOVER 值不正确" >&2; exit 1; }

log()  { printf '\n\033[1;34m[%s]\033[0m %s\n' "$(date +%T)" "$*"; }
ok()   { printf '    \033[1;32m[ OK ]\033[0m %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
die()  { printf '\n\033[1;31m[FAILED]\033[0m %s\n' "$*" >&2; exit 1; }
pg()   { docker exec paragateway-postgres psql -U paragateway -d "${PGDATABASE:-postgres}" -tAc "$1"; }
getenv() { grep "^$1=" "$DIR/.env" | cut -d= -f2-; }
compose() { (cd "$DIR" && docker compose "$@"); }

# ───── 按实际状态推导角色，而不是按部署时的编号 ─────
# 经过一次「切换 + 回切」之后主从是【对调】的：.installed 里的 NODE1_IP/NODE2_IP 只代表
# 部署时的初始角色，不再可信。所以这里用两个事实来判定：
#   1) 本机是哪一个 IP（本机网卡上有哪个就是哪个）
#   2) 本机 PostgreSQL 现在是不是从库（pg_is_in_recovery）——只有从库才需要、也才能被提升
# 对端 IP = 两个已知 IP 里不是本机的那个，它就是现任主库。
ips="$(hostname -I)"
for cand in "$NODE1_IP" "$NODE2_IP"; do
  if printf '%s\n' $ips | grep -qx "$cand"; then MY_IP="$cand"; fi
done
[ -n "${MY_IP:-}" ] || die "本机（${ips// /,}）不是集群成员（$NODE1_IP / $NODE2_IP）"
if [ "$MY_IP" = "$NODE1_IP" ]; then PEER_IP="$NODE2_IP"; else PEER_IP="$NODE1_IP"; fi
pg_running() { docker inspect -f '{{.State.Running}}' paragateway-postgres 2>/dev/null | grep -q true; }
pg_running || die "本机的 PostgreSQL 容器未运行，无法判断角色。请先 docker compose up -d postgres"
[ "$(pg 'SELECT pg_is_in_recovery()')" = "t" ] \
  || die "本机（$MY_IP）的 PostgreSQL 已经是主库，不需要切换。需要切换的是另一台（$PEER_IP）——请在那台上执行本脚本"
log "角色判定：本机 $MY_IP = 从库（待提升），对端 $PEER_IP = 现任主库"

# ───── 1. 确认现任主库已【不能再接受写入】─────
# 双主的根因是「两台都以为自己是主库并各自接受写入」。所以闸门要判断的是：
#   对端的 PostgreSQL 是否还在以【可写主库】身份运行 —— 而不是「机器能不能 ping 通」。
# 判定：
#   a) 对端 5432 端口不通            → 它不可能在写，安全
#   b) 端口通，但 pg_is_in_recovery=t → 它是从库，安全
#   c) 端口通，且仍是可写主库          → 危险，拒绝
# 这样「数据库进程挂了但机器还在」（最常见的故障）也能切换；SSH 通不通与此无关。
# 注意：这里只防「对端还活着」的双主。对端若只是【网络分区】（它自己还能写、只是本机连不上），
#       这里会误判为 a)。生产环境应通过机架/电源冗余或 fencing 设备保证主库真的被隔离，
#       执行本脚本前仍须人工确认对端已停机或已隔离。
log "1/6 确认现任主库（$PEER_IP）已不能再接受写入"
peer_pg_port_open() { timeout 3 bash -c "echo > /dev/tcp/$PEER_IP/5432" 2>/dev/null; }
peer_is_writable_primary() {
  # 能连上，且不是只读从库 → 仍在接受写入
  docker run --rm --network host -e PGPASSWORD="$(getenv PG_PASSWORD)" postgres:18 \
    psql -h "$PEER_IP" -p 5432 -U paragateway -d postgres -tAc "SELECT pg_is_in_recovery()" 2>/dev/null | tr -dc 'tf'
}
if peer_pg_port_open; then
  peer_state="$(peer_is_writable_primary)"
  if [ -z "$peer_state" ]; then
    # 端口开着但连不上库（启动中/认证失败/连接数满）：状态不明，保守起见拒绝
    die "现任主库 $PEER_IP 的 PostgreSQL 端口开着，但无法确认其角色（$peer_state）。为避免双主，拒绝切换。
    若确认其数据库已不可用，请在该节点上停止数据库容器后重试:
      ssh $SSH_USER@$PEER_IP 'cd $DIR && sudo docker compose stop postgres redis'"
  elif [ "$peer_state" = "f" ]; then
    die "现任主库 $PEER_IP 的 PostgreSQL 仍在以【可写主库】运行。此时切换会出现双主。请先在其上停止数据库:
      ssh $SSH_USER@$PEER_IP 'cd $DIR && sudo docker compose stop postgres redis'
    （整机宕机或已断网隔离的情况下不会走到这里，可直接切换）"
  fi
  info "对端 $PEER_IP 的 PostgreSQL 仍在运行但已是只读从库，不会再接受写入"
else
  info "对端 $PEER_IP 的 PostgreSQL 端口不可达，它无法再接受写入"
fi
ok "可以安全提升本机"

# ───── 2. 提升 PostgreSQL ─────
log "2/6 提升 PostgreSQL 从库"
if [ "$(pg 'SELECT pg_is_in_recovery()')" = "t" ]; then
  # pg_ctl 只能由服务进程属主（postgres 用户）执行；docker exec 默认是 root，必须 -u postgres
  docker exec -u postgres paragateway-postgres pg_ctl -D /var/lib/postgresql/18/docker promote || die "PostgreSQL 提升失败"
  sleep 3
fi
[ "$(pg 'SELECT pg_is_in_recovery()')" = "f" ] || die "PostgreSQL 仍处于恢复模式"
ok "PostgreSQL 已提升为主库（可写）"

# ───── 3. 提升 Redis ─────
log "3/6 提升 Redis 从库"
RP="$(getenv REDIS_PASSWORD)"
compose exec -T redis redis-cli -a "$RP" --no-auth-warning REPLICAOF NO ONE >/dev/null || die "Redis 提升失败"
sleep 1
role=$(compose exec -T redis redis-cli -a "$RP" --no-auth-warning info replication | grep '^role:' | cut -d: -f2 | tr -d '\r')
[ "$role" = "master" ] || die "Redis 角色仍为 $role"
ok "Redis 已提升为主库"

# 持久化：改 compose 里的 redis 启动参数，去掉 replicaof，重启后不再回到从库角色
python3 - "$DIR/docker-compose.yml" <<'PY'
import sys, json, re
p = sys.argv[1]; s = open(p).read()
m = re.search(r'command: (\["redis-server".*?\])', s)
assert m, "找不到 redis command"
cmd = json.loads(m.group(1))
# --replicaof 带两个值（主库地址、端口）；--replica-read-only 带一个值。按「带几个值」精确跳过。
arity = {"--replicaof": 2, "--replica-read-only": 1}
out, skip = [], 0
for a in cmd:
    if skip > 0: skip -= 1; continue
    if a in arity: skip = arity[a]; continue
    out.append(a)
assert not any(x in ("--replicaof", "--replica-read-only") for x in out)
s = s.replace(m.group(0), "command: " + json.dumps(out))
open(p, "w").write(s)
PY
compose up -d redis >/dev/null
ok "Redis 配置已持久化为主库"

# ───── 4. 应用指向本地 ─────
log "4/6 应用改连本地数据库"
cp -a "$DIR/docker-compose.yml" "$DIR/docker-compose.yml.before-failover"
sed -i -e "s|Host=$PEER_IP;|Host=postgres;|g" \
       -e "s|ConnectionStrings__Redis: $PEER_IP:6379|ConnectionStrings__Redis: redis:6379|g" \
       -e "s|PGHOST: $PEER_IP|PGHOST: postgres|g" "$DIR/docker-compose.yml"
grep -q "Host=postgres;" "$DIR/docker-compose.yml" || die "改写数据库指向失败"
compose up -d --force-recreate api web >/dev/null || die "应用重启失败"
for i in $(seq 1 40); do curl -fsS -m 5 http://127.0.0.1:5000/health >/dev/null 2>&1 && break; sleep 3; done
curl -fsS -m 5 http://127.0.0.1:5000/health >/dev/null || die "切换后 API 不健康"
ok "API 已连本地主库并健康"

# ───── 5. 启动本节点 HAProxy ─────
log "5/6 启动本节点 HAProxy"
# 现任主库已不在服务中：把指向它的后端条目移除，只保留本节点。
# 不按 node1/node2 的名字删（角色可能已对调），而是按 IP 精确匹配那一行。
python3 - "$DIR/conf/haproxy/haproxy.cfg" "$PEER_IP" "$MY_IP" <<'PY'
import sys, re
p, peer, me = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(p).read()
s, n = re.subn(r"\n\s*server node[12] %s:8000 check cookie node[12]" % re.escape(peer), "", s)
assert n == 1, "应恰好删除 1 条指向 %s 的后端条目，实际 %d" % (peer, n)
assert "server node" in s and "%s:8000" % me in s, "本节点（%s）的后端条目不存在" % me
open(p, "w").write(s)
PY
# --force-recreate：配置是单文件 bind mount，覆盖后 HAProxy 不会自动重载
compose up -d --force-recreate haproxy >/dev/null || die "HAProxy 启动失败"
# HAProxy 刚启动时后端尚未通过健康检查（inter 3s / rise 2），入口会短暂返回 503。
# 这里必须【轮询等待】而不是只探一次：切换是在故障处理的高压场景下执行的，
# 一次过早的 503 会被当成「切换失败」，而实际上服务可能只是晚了几秒钟。
code=000; waited=0
while [ "$waited" -lt 60 ]; do
  code=$(curl -s -m 8 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${LB_PORT:-8080}/" || true)
  echo "$code" | grep -qE '^(200|30[1278])$' && break
  sleep 3; waited=$((waited+3))
done
echo "$code" | grep -qE '^(200|30[1278])$' || die "经 HAProxy 访问返回 $code（已等待 ${waited}s）。排查:
  curl -s http://127.0.0.1:8404/;csv        # 本机执行，看后端状态
  docker logs paragateway-haproxy --tail 20
  curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/    # 本机 Web 是否正常"
ok "HAProxy 已在 $MY_IP:${LB_PORT:-8080} 提供入口（返回 $code，等待 ${waited}s）"

# ───── 6. 汇总 ─────
log "6/6 切换完成"
cat <<EOF

  新入口          http://$MY_IP:${LB_PORT:-8080}
  PostgreSQL      本机（$MY_IP）已是主库
  Redis           本机（$MY_IP）已是主库
  应用            API / Web 已指向本机数据库

  ⚠ 旧主库 $PEER_IP 恢复后【不要】直接启动它的 PostgreSQL / Redis 容器：
     它们仍以为自己是主库，直接启动会造成双主。
     正确做法见 README「旧主库恢复与回切」：在 $PEER_IP 上执行 rejoin-as-standby.sh，
     它会清空其数据目录并从本机重新复制为从库。
  ⚠ PostgreSQL 为异步复制：旧主库宕机前尚未复制过来的事务会丢失。
EOF
