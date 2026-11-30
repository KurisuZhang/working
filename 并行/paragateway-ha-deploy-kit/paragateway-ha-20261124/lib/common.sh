#!/usr/bin/env bash
# 公共函数与配置解析（被 deploy.sh / failover.sh / status.sh source，不单独执行）

set -euo pipefail

# ───────────── 输出 ─────────────
log()  { printf '\n\033[1;34m[%s]\033[0m %s\n' "$(date +%T)" "$*"; }
step() { printf '\n\033[1;36m══ %s ══\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
ok()   { printf '    \033[1;32m[ OK ]\033[0m %s\n' "$*"; }
warn() { printf '    \033[1;33m[WARN]\033[0m %s\n' "$*" >&2; }
die()  { printf '\n\033[1;31m[FAILED]\033[0m %s\n' "$*" >&2; exit 1; }

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15)
# 在远端以 root 执行（要求免密 sudo）
rsh()  { local h="$1"; shift; ssh "${SSH_OPTS[@]}" "$h" "$*"; }
rroot() { local h="$1"; shift; ssh "${SSH_OPTS[@]}" "$h" "sudo -n bash -s" <<< "$*"; }
# 在远端的项目目录里执行 compose
rcompose() { local h="$1"; shift; ssh "${SSH_OPTS[@]}" "$h" "cd $REMOTE_DIR && sudo -n docker compose $*"; }

# 随机密钥：字母数字，避免 shell / 连接串 / URL 里的特殊字符
rand_pass() { local n="${1:-32}"; tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$n"; }

# 等待条件成立：wait_for "描述" 超时秒 命令...
wait_for() {
  local what="$1" to="$2"; shift 2
  local waited=0
  while [ "$waited" -lt "$to" ]; do
    if "$@" >/dev/null 2>&1; then ok "$what"; return 0; fi
    sleep 3; waited=$((waited+3))
  done
  die "$what 超时（${to}s）"
}

# ───────────── 参数解析 ─────────────
NODES=""
SSH_USER="ubuntu"
LB_NODE=1                 # HAProxy 部署在第几个节点（1 或 2）
LB_PORT=8080
REMOTE_DIR="/opt/paragateway-ha"
PKG_DIR=""
ALLOW_EXISTING=0          # 1=允许在已有目录上继续（用于部署中断后重跑）
LICENSE_FILE=""           # 可选：license.lic 路径
LICENSE_SKIP="false"
PLATFORM_NAME="并行大模型网关平台"

usage() {
  cat <<EOF
用法: $0 --nodes IP1,IP2 [选项]

必填:
  --nodes IP1,IP2        两个节点。第 1 个为主库节点，第 2 个为从库节点
选项:
  --user USER            SSH 用户（两台相同，需免密登录 + 免密 sudo）。默认 ubuntu
  --lb-node 1|2          HAProxy 部署在哪个节点。默认 1
  --port PORT            对外入口端口。默认 8080
  --dir DIR              远端部署目录。默认 /opt/paragateway-ha
  --license FILE         license.lic（可选；不提供则网关以无许可证模式启动）
  --license-skip         跳过许可证校验
  --name NAME            平台名称。默认「并行大模型网关平台」
  --resume               允许在已有部署目录上继续（用于中途中断后重跑）
  -h, --help             本帮助
EOF
  exit "${1:-0}"
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --nodes)       NODES="$2"; shift 2 ;;
      --user)        SSH_USER="$2"; shift 2 ;;
      --lb-node)     LB_NODE="$2"; shift 2 ;;
      --port)        LB_PORT="$2"; shift 2 ;;
      --dir)         REMOTE_DIR="$2"; shift 2 ;;
      --license)     LICENSE_FILE="$2"; shift 2 ;;
      --license-skip) LICENSE_SKIP="true"; shift ;;
      --name)        PLATFORM_NAME="$2"; shift 2 ;;
      --resume)      ALLOW_EXISTING=1; shift ;;
      -h|--help)     usage 0 ;;
      *) echo "未知参数: $1" >&2; usage 1 ;;
    esac
  done
  [ -n "$NODES" ] || { echo "缺少 --nodes" >&2; usage 1; }
  IFS=',' read -r -a _n <<< "$NODES"
  [ "${#_n[@]}" -eq 2 ] || die "--nodes 必须恰好两个 IP，用逗号分隔"
  NODE1_IP="${_n[0]}"; NODE2_IP="${_n[1]}"
  [ "$NODE1_IP" != "$NODE2_IP" ] || die "两个节点 IP 不能相同"
  NODE1="$SSH_USER@$NODE1_IP"; NODE2="$SSH_USER@$NODE2_IP"
  case "$LB_NODE" in 1|2) ;; *) die "--lb-node 只能是 1 或 2" ;; esac
  LB_HOST="$NODE1"; [ "$LB_NODE" = "2" ] && LB_HOST="$NODE2"
  PKG_DIR="${PKG_DIR:-$(cd "$(dirname "${BASH_SOURCE[1]}")" && pwd)}"
}

# ───────────── 校验 ─────────────
preflight() {
  step "1/8 前置检查"
  [ -f "$PKG_DIR/images/infra.tar" ] && [ -f "$PKG_DIR/images/modelapi-api.tar" ] && [ -f "$PKG_DIR/images/modelapi-web.tar" ] \
    || die "离线包不完整：$PKG_DIR/images/ 缺少镜像"
  [ -f "$PKG_DIR/SHA256SUMS" ] && (cd "$PKG_DIR" && sha256sum -c SHA256SUMS --quiet) && ok "离线包校验通过" \
    || die "离线包校验失败，文件可能损坏"

  local i=0
  for h in "$NODE1" "$NODE2"; do
    i=$((i+1))
    rsh "$h" true || die "无法免密 SSH 到 $h（请先 ssh-copy-id $h）"
    rsh "$h" "sudo -n true" || die "$h 上的 $SSH_USER 没有免密 sudo"
    local v; v=$(rsh "$h" "docker --version 2>/dev/null | grep -oE '[0-9]+\\.[0-9]+' | head -1")
    [ -n "$v" ] || die "节点 $i ($h) 未安装 Docker"
    rsh "$h" "docker compose version" >/dev/null 2>&1 || die "节点 $i ($h) 缺少 docker compose 插件"
    rsh "$h" "docker info" >/dev/null 2>&1 || die "节点 $i ($h) 的 $SSH_USER 无权访问 Docker（需加入 docker 组）"
    local used; used=$(rsh "$h" "sudo -n ss -tln | grep -cE ':(8000|5000|5432|6379)\\b'" || true)
    [ "${used:-0}" = "0" ] || die "节点 $i ($h) 上 8000/5000/5432/6379 端口已被占用"
    ok "节点 $i $h：Docker $v，Compose 可用，端口空闲"
  done

  # LB 节点检查对外端口
  local lb_used; lb_used=$(rsh "$LB_HOST" "sudo -n ss -tln | grep -cE ':${LB_PORT}\\b'" || true)
  [ "${lb_used:-0}" = "0" ] || die "LB 节点 $LB_HOST 上端口 $LB_PORT 已被占用"

  # 全新安装检查
  for h in "$NODE1" "$NODE2"; do
    local installed; installed=$(rsh "$h" "sudo -n test -f $REMOTE_DIR/.installed && echo yes || echo no")
    if [ "$installed" = "yes" ]; then
      if [ "$ALLOW_EXISTING" = "1" ]; then warn "$h 已有部署，--resume 模式下继续"; else
        die "$h 上 $REMOTE_DIR 已存在部署。如需重新部署请先执行卸载，或加 --resume 继续"
      fi
    fi
  done

  # 节点间连通性（复制需要 5432、6379；LB 需要到对端的 8000）
  info "检查节点间连通性…"
  rsh "$NODE2" "timeout 3 bash -c 'echo > /dev/tcp/$NODE1_IP/22'" >/dev/null 2>&1 || die "节点 2 无法访问节点 1（$NODE1_IP）"
  info "  节点 2 → 节点 1 可达（部署后会再验证 5432/6379/8000）"

  if [ -n "$LICENSE_FILE" ]; then
    [ -f "$LICENSE_FILE" ] || die "找不到许可证文件 $LICENSE_FILE"
    ok "将安装许可证 $(basename "$LICENSE_FILE")"
  else
    warn "未提供 --license，网关将以无许可证模式启动（功能可能受限）"
  fi
}
