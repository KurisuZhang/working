#!/usr/bin/env bash
# HA 升级包公共函数（被 upgrade.sh / rollback.sh source）。兼容 Ubuntu 22.04 / 24.04。
#
# 24.04 适配要点：
#   - 只用 iproute2 的 ss、systemctl、docker compose 插件，不用 netstat/ifconfig 等废弃工具
#   - 组件全部容器化（PG18/Patroni/etcd），宿主机 cgroup v1/v2 均由 Docker 适配，无差异分支
#   - 远端执行统一 sudo -n（免密 sudo），与原 docker 包一致

set -euo pipefail

log()  { printf '\n\033[1;34m[%s]\033[0m %s\n' "$(date +%T)" "$*"; }
step() { printf '\n\033[1;36m══ %s ══\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
ok()   { printf '    \033[1;32m[ OK ]\033[0m %s\n' "$*"; }
warn() { printf '    \033[1;33m[WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\n\033[1;31m[FAILED]\011\033[0m %s\n' "$*" >&2; exit 1; }

# ───────────── 默认值（均可被环境变量/参数覆盖） ─────────────
REMOTE_DIR="${PARAGATEWAY_DIR:-/opt/paragateway-ha}"
DATA_DIR="${HA_DATA_DIR:-/data/pga-ha}"
SSH_USER="ubuntu"
JUMP=""
PG_TAG="${PG_TAG:-20261127}"
IMG_PATRONI="paragateway/patroni-pg18:$PG_TAG"
IMG_ETCD="etcd:3.5.12-0"
PG_CONTAINER="paragateway-postgres"
PATRONI_CONTAINER="paragateway-patroni"
ETCD_CONTAINER_PREFIX="etcd-ha"
PG_FRONT_PORT="5433"
ETCD_CLIENT_PORT="${ETCD_CLIENT_PORT:-12379}"   # 内置 etcd 客户端口（避开现场 k8s etcd 2379）
ETCD_PEER_PORT="${ETCD_PEER_PORT:-12380}"       # 内置 etcd peer 口
UPGRADE_ID="$(date +%Y%m%d-%H%M%S)"
BK="upgrade-backup-$UPGRADE_ID"
EVID=""

PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[1]}")/.." && pwd)"

# ───────────── SSH（key 认证；内网节点经 --jump） ─────────────
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15)
[ -n "$JUMP" ] && SSH_OPTS+=(-J "$JUMP")

rsh()   { local h="$1"; shift; ssh "${SSH_OPTS[@]}" "$h" "$*"; }
rroot() { local h="$1"; shift; ssh "${SSH_OPTS[@]}" "$h" "sudo -n bash -s" <<< "$*"; }
rput()  { local h="$1" src="$2" dst="$3"; scp -q "${SSH_OPTS[@]}" "$src" "$h:$dst"; }
rget()  { local h="$1" src="$2" dst="$3"; scp -q "${SSH_OPTS[@]}" "$h:$src" "$dst"; }
rcompose() { local h="$1"; shift; ssh "${SSH_OPTS[@]}" "$h" "cd $REMOTE_DIR && sudo -n docker compose $*"; }

# 从远端 .env 读值（密码不落本地文件、不进命令行参数）
rgetenv() { local h="$1" k="$2"; rsh "$h" "sudo -n grep '^$k=' $REMOTE_DIR/.env | cut -d= -f2-" 2>/dev/null; }
# 从远端标记文件读值（.installed / .ha-upgraded）
rgetmark() { local h="$1" f="$2" k="$3"; rsh "$h" "sudo -n grep -E '^$k=' $REMOTE_DIR/$f | cut -d= -f2-" 2>/dev/null; }

# ───────────── 节点参数 ─────────────
NODE1_IP=""; NODE2_IP=""; NODE1=""; NODE2=""
ETCD_THIRD=""; ETCD_EXTERNAL=""; ETCD_MODE=""; ETCD_HOSTS=""; ETCDH=""
LB_IP=""; LB_PORT=""; LBH=""
ORIGINAL_MASTER=""   # 原主库 IP（重跑前置清理恢复可写主库时用；默认节点 1，可用 --original-master 指定）

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --nodes)         NODES_ARG="$2"; shift 2 ;;
      --user)          SSH_USER="$2"; shift 2 ;;
      --dir)           REMOTE_DIR="$2"; shift 2 ;;
      --data-dir)      DATA_DIR="$2"; shift 2 ;;
      --jump)          JUMP="$2"; shift 2 ;;
      --etcd-third)    ETCD_THIRD="$2"; shift 2 ;;
      --etcd-external) ETCD_EXTERNAL="$2"; shift 2 ;;
      --lb-node)       LB_IP="$2"; shift 2 ;;
      --lb-port)       LB_PORT="$2"; shift 2 ;;
      --original-master) ORIGINAL_MASTER="$2"; shift 2 ;;
      -h|--help)       usage "${2:-0}" ;;
      *) echo "未知参数: $1" >&2; usage 1 ;;
    esac
  done
  [ -n "${NODES_ARG:-}" ] || { echo "缺少 --nodes" >&2; usage 1; }
  IFS=',' read -r -a _n <<< "$NODES_ARG"
  [ "${#_n[@]}" -eq 2 ] || die "--nodes 必须恰好两个 IP（与原 docker 部署一致的节点 1/节点 2）"
  NODE1_IP="${_n[0]}"; NODE2_IP="${_n[1]}"
  [ "$NODE1_IP" != "$NODE2_IP" ] || die "两个节点 IP 不能相同"
  NODE1="$SSH_USER@$NODE1_IP"; NODE2="$SSH_USER@$NODE2_IP"
}

port_assert() { # 升级涉及端口全部避开 80/443
  local p
  for p in "$ETCD_CLIENT_PORT" "$ETCD_PEER_PORT" 5432 "$PG_FRONT_PORT" 8008; do
    [ "$p" != "80" ] && [ "$p" != "443" ] || die "端口 $p 落在 80/443"
  done
  ok "端口安全断言通过（$ETCD_CLIENT_PORT/$ETCD_PEER_PORT/5432/$PG_FRONT_PORT/8008 均避开 80/443）"
}

usage() {
  cat <<EOF
用法: $0 --nodes IP1,IP2 [选项]

必填:
  --nodes IP1,IP2        原双节点 IP（与原 docker 版部署一致）
选项:
  --user USER            SSH 用户（key 免密 + 免密 sudo）。默认 ubuntu
  --dir DIR              原部署目录。默认 /opt/paragateway-ha
  --data-dir DIR         Patroni/etcd 数据目录（建议云盘挂载点）。默认 /data/pga-ha
  --jump USER@IP         跳板（访问仅内网可达的节点，如节点 2）
  --etcd-third IP        第三仲裁节点（在上面跑 etcd 容器）
  --etcd-external HOSTS  直接复用外部 etcd（如客户 k8s 集群 etcd，host:2379 逗号分隔）
                         （--etcd-third 与 --etcd-external 二选一；防脑裂必须 3 副本）
  --lb-node IP           LB/HAProxy 所在节点（默认从 .installed 读取）
  --lb-port PORT         对外入口端口（默认从 .installed 读取）
  -h, --help             本帮助

前置检查暂停等待（默认开启）:
  条件不满足时脚本停住，每 PF_INTERVAL 秒自动复查，环境补齐后自动继续。
  PF_WAIT=0              改为条件不满足直接退出（旧行为）
  PF_INTERVAL=30         复查间隔秒数
  PF_TIMEOUT=0           等待上限秒数（0=不限，超时才退出）
EOF
  exit "${1:-0}"
}

# ───────────── 通用检查 ─────────────
check_node_reachable() {
  local h="$1" i="$2"
  rsh "$h" true || die "无法 SSH 到 $h（请先配置 key 免密）"
  rsh "$h" "sudo -n true" || die "$h 上 $SSH_USER 无免密 sudo"
  rsh "$h" "docker --version >/dev/null" || die "$h 缺少 docker"
  rsh "$h" "docker compose version >/dev/null 2>&1" || die "$h 缺少 docker compose 插件"
  ok "节点 $i ($h) 可达（docker + compose 插件在位）"
}

ensure_data_dir() {
  local h="$1"
  rroot "$h" "set -e
    mkdir -p $DATA_DIR
    if ! touch $DATA_DIR/.wtest 2>/dev/null; then chown $SSH_USER:$SSH_USER $DATA_DIR; fi
    rm -f $DATA_DIR/.wtest"
  local avail
  avail=$(rsh "$h" "df -BG --output=avail $DATA_DIR | tail -1 | tr -dc '0-9'")
  [ "${avail:-0}" -gt 10 ] || die "$h 的 $DATA_DIR 可用空间仅 ${avail}G（需 >10G）"
  ok "$h 数据目录 $DATA_DIR 就绪（可用 ${avail}G）"
}

# 当前 PG 主库判定（原 postgres 容器仍在运行时有效）
current_master_ip() {
  local i h node_ip in_recovery
  for i in 1 2; do
    if [ "$i" = "1" ]; then h="$NODE1"; node_ip="$NODE1_IP"; else h="$NODE2"; node_ip="$NODE2_IP"; fi
    in_recovery=$(rroot "$h" "docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'SELECT pg_is_in_recovery()' 2>/dev/null" | tr -dc 'tf')
    if [ "$in_recovery" = "f" ]; then echo "$node_ip"; return 0; fi
  done
  return 1
}

# 探测并停用原部署 watchdog（systemd），输出单元名（空格分隔或 none）
stop_watchdog() { # <host>
  local h="$1"
  rroot "$h" "set -e
    UNITS=\$(systemctl list-units --all --type=service --no-legend 2>/dev/null | awk '{print \$1}' | grep -Ei 'paragateway.*(watch|ha)' || true)
    for u in \$UNITS; do systemctl stop \"\$u\" 2>/dev/null || true; systemctl disable \"\$u\" 2>/dev/null || true; done
    echo \"\${UNITS:-none}\""
}

# 重新启用 watchdog（回退收尾用）
start_watchdog() { # <host> <unit...>
  local h="$1"; shift
  local u
  for u in "$@"; do
    [ "$u" = "none" ] && return 0
    rroot "$h" "systemctl enable --now $u 2>/dev/null || true"
  done
}

# ───────────── 前置检查·暂停等待模式 ─────────────
# 需求（2026-11-27 谢国勇/冯开拓）：升级时判断条件不满足部署需求时「暂停」——
# 停下来等环境齐了再继续，而不是直接退出。PF_WAIT=0 恢复旧的直接退出行为。
PF_WAIT="${PF_WAIT:-1}"          # 1=条件不满足时暂停等待；0=直接退出
PF_INTERVAL="${PF_INTERVAL:-30}" # 等待复查间隔（秒）
PF_TIMEOUT="${PF_TIMEOUT:-0}"    # 等待上限（秒）；0=不限，超时才退出
PF_FUNCS=(); PF_DESCS=()

pf_register() { # <描述> <检查函数名>
  PF_DESCS+=("$1"); PF_FUNCS+=("$2")
}

pf_run_all() { # 执行全部注册检查，返回不满足项数（每项打印 OK/WARN）
  local i n=0
  for i in "${!PF_FUNCS[@]}"; do
    if "${PF_FUNCS[$i]}"; then
      ok "${PF_DESCS[$i]}"
    else
      warn "${PF_DESCS[$i]} —— 未满足"; n=$((n+1))
    fi
  done
  return "$n"
}

pf_wait_loop() {
  if pf_run_all; then return 0; fi
  if [ "$PF_WAIT" != "1" ]; then
    die "前置条件不满足（见上 WARN 项）。设 PF_WAIT=1 可改为暂停等待环境补齐后自动继续"
  fi
  warn "前置条件未全部满足 → 暂停等待：每 ${PF_INTERVAL}s 自动复查，环境补齐后自动继续升级（Ctrl-C 可中止）"
  local waited=0
  while :; do
    sleep "$PF_INTERVAL"; waited=$((waited+PF_INTERVAL))
    if pf_run_all; then ok "前置条件已齐（共等待 ${waited}s），继续升级"; return 0; fi
    if [ "$PF_TIMEOUT" -gt 0 ] && [ "$waited" -ge "$PF_TIMEOUT" ]; then
      die "等待 ${waited}s 后前置条件仍未齐，退出（PF_TIMEOUT=$PF_TIMEOUT，0=不限）"
    fi
  done
}

# 非致命探测（供 pf 检查函数复用；失败返回非零，不退出）
pf_node_ok() { # <host>  SSH 可达 + 免密 sudo + docker + compose 插件
  rsh "$1" true && rsh "$1" "sudo -n true" \
    && rsh "$1" "docker --version >/dev/null" \
    && rsh "$1" "docker compose version >/dev/null 2>&1"
}
pf_data_dir_ok() { # <host>  数据目录可建可写 + 可用空间 >10G
  rroot "$1" "mkdir -p $DATA_DIR && { touch $DATA_DIR/.wtest 2>/dev/null || chown $SSH_USER:$SSH_USER $DATA_DIR; } && rm -f $DATA_DIR/.wtest" \
    && { local avail; avail=$(rsh "$1" "df -BG --output=avail $DATA_DIR | tail -1 | tr -dc '0-9'" 2>/dev/null || echo 0)
         [ "${avail:-0}" -gt 10 ]; }
}
pf_port_free() { # <host> <port...>  etcd 容器走 host network，端口必须空闲
  local h="$1"; shift; local p
  for p in "$@"; do
    rsh "$h" "ss -tln | grep -qE '[:.]$p[[:space:]]'" && return 1
  done
  return 0
}

wait_http() { # wait_http <host> <url> <timeout_s> <egrep_pattern>
  local h="$1" url="$2" t="$3" pat="$4" i=0 out=""
  while [ "$i" -lt "$t" ]; do
    out=$(rsh "$h" "curl -s --max-time 5 $url 2>/dev/null" || true)
    echo "$out" | grep -Eq "$pat" && return 0
    sleep 2; i=$((i+2))
  done
  echo "$out" | tail -3 >&2 || true
  return 1
}
