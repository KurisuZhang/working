#!/usr/bin/env bash
# ParaGateway（ModelApiDispatchCenter）双机 HA 一键离线部署
#
# 用法（在运维机上执行；需能免密 SSH 到两个节点，且两端账户有免密 sudo）：
#   ./deploy.sh --nodes <节点1的IP>,<节点2的IP> --user ubuntu
#   ./deploy.sh --nodes IP1,IP2 --user ubuntu --lb-node 1 --port 8080 --license /path/license.lic
#
# 第 1 个 IP 是主库节点，第 2 个是从库节点。详见 --help 或 README.md。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/common.sh
. "$HERE/lib/common.sh"
# shellcheck source=lib/render.sh
. "$HERE/lib/render.sh"
# shellcheck source=lib/deploy.sh
. "$HERE/lib/deploy.sh"
# shellcheck source=lib/trust.sh
. "$HERE/lib/trust.sh"

PKG_DIR="$HERE"          # 包根目录 = 入口脚本所在目录
parse_args "$@"
LB_IP="$NODE1_IP"; [ "$LB_NODE" = "2" ] && LB_IP="$NODE2_IP"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

cat <<EOF
╔══════════════════════════════════════════════════════════════════╗
║        ParaGateway 双机 HA 离线部署                              ║
╚══════════════════════════════════════════════════════════════════╝
  节点 1（主库 / LB）  $NODE1_IP
  节点 2（从库）       $NODE2_IP
  入口                http://$LB_IP:$LB_PORT
  远端目录            $REMOTE_DIR
  SSH 用户            $SSH_USER

EOF

preflight
distribute
load_images

step "2b 写入配置与密钥"
# 一次性生成密钥，两节点共用同一份 .env
render_env "$WORK/env"
render_compose master  > "$WORK/compose-master.yml"
render_compose standby > "$WORK/compose-standby.yml"
render_haproxy         > "$WORK/haproxy.cfg"

write_node_config "$NODE1" master  "$WORK/env" "$WORK/compose-master.yml"  "$WORK/haproxy.cfg"
write_node_config "$NODE2" standby "$WORK/env" "$WORK/compose-standby.yml" "$WORK/haproxy.cfg"

# Web 的 DataProtection 密钥目录：容器以 uid 999 运行，目录必须预先建好并归属 999
for h in "$NODE1" "$NODE2"; do
  rroot "$h" "mkdir -p $REMOTE_DIR/data/web-keys && chown 999:999 $REMOTE_DIR/data/web-keys"
done
ok "配置与密钥已写入两节点"

# 节点互信：集群专用密钥，使 rejoin-as-standby.sh 能把恢复的节点自动加回负载池
setup_node_trust

# 安装看门狗（systemd）：API 不健康时停掉本节点 Web，让 HAProxy 能摘除
install_watchdog

deploy_master
deploy_standby
deploy_lb
verify
mark_installed
summary
