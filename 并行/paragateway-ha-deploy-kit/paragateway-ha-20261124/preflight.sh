#!/usr/bin/env bash
# 部署前环境自检 —— 【只读】，不改动任何东西。
#
# 在运维机上执行，参数与 deploy.sh 相同：
#   ./preflight.sh --nodes IP1,IP2 [--user USER] [--port PORT] [--dir DIR] [--license FILE]
#
# 逐项检查并把结果打印出来。全部通过时退出码 0，可紧接着执行 deploy.sh。
# 这一步需要运维机到两台节点已经免密；若还没配免密，本脚本会在「SSH 连接」一项明确提示。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
. "$HERE/lib/common.sh"
PKG_DIR="$HERE"
parse_args "$@"

PASS=0; FAIL=0
ok()   { printf '  \033[1;32m[ 通过 ]\033[0m %s\n' "$*"; PASS=$((PASS+1)); }
bad()  { printf '  \033[1;31m[ 不通过 ]\033[0m %s\n' "$*"; FAIL=$((FAIL+1)); }
note() { printf '  \033[1;33m[ 提示 ]\033[0m %s\n' "$*"; }
head() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31m[ 不通过 ]\033[0m %s\n' "$*" >&2; FAIL=$((FAIL+1)); }

LB_IP="$NODE1_IP"; [ "$LB_NODE" = "2" ] && LB_IP="$NODE2_IP"
printf '\nParaGateway 部署前自检\n  节点 1（主库）%s   节点 2（从库）%s   用户 %s   入口端口 %s   部署目录 %s\n' "$NODE1_IP" "$NODE2_IP" "$SSH_USER" "$LB_PORT" "$REMOTE_DIR"

# ───────── 运维机 ─────────
head "一、运维机"
for c in ssh scp ssh-keygen rsync python3 sha256sum; do
  command -v "$c" >/dev/null 2>&1 && ok "已安装 $c" || bad "缺少命令 $c"
done
if [ -f "$PKG_DIR/images/infra.tar" ] && [ -f "$PKG_DIR/images/modelapi-api.tar" ] && [ -f "$PKG_DIR/images/modelapi-web.tar" ]; then
  ok "离线镜像文件齐全"
else
  bad "离线镜像缺失：$PKG_DIR/images/"
fi
if [ -f "$PKG_DIR/SHA256SUMS" ]; then
  if (cd "$PKG_DIR" && sha256sum -c SHA256SUMS --quiet) 2>/dev/null; then ok "离线包校验通过（SHA256SUMS）"
  else bad "离线包校验失败，文件可能在拷贝过程中损坏，请重新拷贝"; fi
else
  note "没有 SHA256SUMS，跳过包校验"
fi
if [ -n "$LICENSE_FILE" ]; then
  [ -f "$LICENSE_FILE" ] && ok "许可证文件存在：$LICENSE_FILE" || bad "找不到许可证文件：$LICENSE_FILE"
else
  note "未指定 --license：网关将以无许可证模式启动，功能可能受限"
fi

# ───────── 节点 ─────────
SSH_OK=1
i=0
for h in "$NODE1" "$NODE2"; do
  i=$((i+1)); role="主库"; [ "$i" = "2" ] && role="从库"
  head "二、节点 $i（$role）$h"
  if ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new "$h" true 2>/dev/null; then
    ok "SSH 免密登录"
  else
    bad "SSH 免密登录失败。请先在运维机执行：ssh-copy-id $h"
    SSH_OK=0
    continue
  fi
  R() { ssh "${SSH_OPTS[@]}" "$h" "$*" 2>/dev/null; }

  if R "sudo -n true"; then ok "免密 sudo"; else bad "用户 $SSH_USER 没有免密 sudo。在节点上执行：echo '$SSH_USER ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/$SSH_USER'"; fi

  v=$(R "docker --version | grep -oE '[0-9]+\\.[0-9]+' | head -1" || true)
  if [ -n "$v" ]; then
    major=${v%%.*}
    [ "$major" -ge 20 ] && ok "Docker $v" || bad "Docker 版本 $v 过低，需要 20.10 以上"
  else bad "未安装 Docker"; fi
  R "docker compose version" >/dev/null && ok "docker compose 插件" || bad "缺少 docker compose 插件"
  R "docker info" >/dev/null && ok "用户 $SSH_USER 可以直接使用 docker" || bad "用户 $SSH_USER 无权使用 docker。在节点上执行：sudo usermod -aG docker $SSH_USER，然后重新登录"
  R "command -v curl" >/dev/null && ok "curl" || bad "缺少 curl"
  R "command -v python3" >/dev/null && ok "python3" || bad "缺少 python3"
  arch=$(R "uname -m" || true); [ "$arch" = "x86_64" ] && ok "CPU 架构 x86_64" || bad "CPU 架构为 $arch，本包只支持 x86_64"
  mem=$(R "awk '/MemTotal/{print int(\$2/1024)}' /proc/meminfo" || true)
  [ "${mem:-0}" -ge 4000 ] 2>/dev/null && ok "内存 ${mem} MB" || note "内存 ${mem} MB，建议 8G 以上（PostgreSQL 默认配置按 8G 内存设置）"

  avail=$(R "df -Pm '$REMOTE_DIR' 2>/dev/null | awk 'NR==2{print \$4}'" || true)
  [ -z "$avail" ] && avail=$(R "df -Pm /opt | awk 'NR==2{print \$4}'" || true)
  [ "${avail:-0}" -ge 3000 ] 2>/dev/null && ok "磁盘可用 $((avail/1024)) GB（需要 3 GB 以上）" || bad "磁盘可用 ${avail:-?} MB，需要 3 GB 以上"

  if R "sudo -n test -f $REMOTE_DIR/.installed"; then
    bad "该节点已部署过 ParaGateway（$REMOTE_DIR/.installed 存在），它占用的端口会导致下面几项也不通过。
      └ 如需全新安装，先在【该节点】上执行：  sudo $REMOTE_DIR/uninstall.sh --dir $REMOTE_DIR --purge
        （会删除该节点上的全部数据）"
  else
    ok "该节点未部署过 ParaGateway"
    used=$(R "sudo -n ss -tln | grep -cE ':(5000|5432|6379|8000)\\b'" || true)
    [ "${used:-0}" = "0" ] && ok "端口 5000 / 5432 / 6379 / 8000 空闲" || bad "端口 5000 / 5432 / 6379 / 8000 中有被占用的：$(R "sudo -n ss -tlnp | grep -E ':(5000|5432|6379|8000)\\b' | awk '{print \$4, \$6}'" | tr '\n' ' ')"
    if [ "$h" = "$LB_HOST" ]; then
      lbu=$(R "sudo -n ss -tln | grep -cE ':${LB_PORT}\\b'" || true)
      [ "${lbu:-0}" = "0" ] && ok "入口端口 $LB_PORT 空闲" || bad "入口端口 $LB_PORT 已被占用"
      s8=$(R "sudo -n ss -tln | grep -cE ':8404\\b'" || true)
      [ "${s8:-0}" = "0" ] && ok "端口 8404 空闲（HAProxy 状态页）" || bad "端口 8404 已被占用"
    fi
  fi
  name=$(R "hostname" || true); printf '  \033[1;36m[ 信息 ]\033[0m 主机名 %s，系统 %s\n' "$name" "$(R "grep -oE '\"[^\"]+\"' /etc/os-release | head -1 | tr -d '\"'" || true)"
done

# ───────── 节点之间 ─────────
if [ "$SSH_OK" = "1" ]; then
  head "三、节点之间"
  for p in 22 5432 6379 8000; do
    if ssh "${SSH_OPTS[@]}" "$NODE2" "timeout 3 bash -c 'echo > /dev/tcp/$NODE1_IP/$p'" 2>/dev/null; then r=open; else
      # 端口上没有服务时 open 的端口表现为 connection refused（很快返回），被防火墙拦截则超时
      out=$(ssh "${SSH_OPTS[@]}" "$NODE2" "timeout 4 bash -c 'echo > /dev/tcp/$NODE1_IP/$p' 2>&1" || true)
      case "$out" in *"refused"*) r=open ;; *) r=blocked ;; esac
    fi
    [ "$r" = "open" ] && ok "节点 2 → 节点 1 端口 $p 可达" || bad "节点 2 → 节点 1 端口 $p 被拦截，请在安全组放行节点间 TCP $p"
  done
fi

# ───────── 结论 ─────────
head "自检结果"
if [ "$FAIL" -eq 0 ]; then
  printf '  \033[1;32m全部通过（%d 项）。可以执行：\n\n    %s/deploy.sh --nodes %s --user %s%s%s\n\033[0m\n' "$PASS" "$PKG_DIR" "$NODE1_IP,$NODE2_IP" "$SSH_USER" "${LICENSE_FILE:+ --license $LICENSE_FILE}" "$([ "$LB_PORT" != 8080 ] && echo " --port $LB_PORT")"
  exit 0
else
  printf '  \033[1;31m有 %d 项不通过，请先处理后重新运行本脚本。\033[0m\n' "$FAIL"
  exit 1
fi
