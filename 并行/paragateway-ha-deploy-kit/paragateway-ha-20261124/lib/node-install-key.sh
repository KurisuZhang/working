#!/usr/bin/env bash
# 在【节点】上以 root 运行：安装 ParaGateway 集群专用 SSH 密钥。由 deploy.sh 调用，不手工执行。
#
# 用法： node-install-key.sh <用户> <本机IP> <对端IP> <公钥内容>
# 前置：私钥/公钥文件已放到 /tmp/.paragateway-ha.key(.pub)（由 deploy.sh scp 过来）
#
# 做三件事：
#   1. 私钥 → ~用户/.ssh/paragateway-ha (600)，公钥 → 同目录 .pub
#   2. 公钥加入 ~用户/.ssh/authorized_keys（先删掉同注释的旧条目，保证幂等）
#   3. 把两个节点的 host key 预置进 known_hosts，避免首次连接的交互式确认
set -euo pipefail

USER_NAME="${1:?}"; MY_IP="${2:?}"; PEER_IP="${3:?}"; PUB="${4:?}"
COMMENT="paragateway-ha-cluster"
SRC_KEY=/tmp/.paragateway-ha.key
SRC_PUB=/tmp/.paragateway-ha.key.pub

HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -n "$HOME_DIR" ] && [ -d "$HOME_DIR" ] || { echo "用户 $USER_NAME 的家目录不存在" >&2; exit 1; }
[ -f "$SRC_KEY" ] && [ -f "$SRC_PUB" ] || { echo "缺少密钥文件 $SRC_KEY" >&2; exit 1; }
cleanup() { rm -f "$SRC_KEY" "$SRC_PUB"; }
trap cleanup EXIT

install -d -m 700 -o "$USER_NAME" -g "$USER_NAME" "$HOME_DIR/.ssh"
install -m 600 -o "$USER_NAME" -g "$USER_NAME" "$SRC_KEY" "$HOME_DIR/.ssh/paragateway-ha"
install -m 644 -o "$USER_NAME" -g "$USER_NAME" "$SRC_PUB" "$HOME_DIR/.ssh/paragateway-ha.pub"

AK="$HOME_DIR/.ssh/authorized_keys"
touch "$AK"; chmod 600 "$AK"; chown "$USER_NAME:$USER_NAME" "$AK"
# 去掉旧的同类条目（幂等），再加入新的（若尚不存在）
sed -i "/ ${COMMENT}\$/d" "$AK"
grep -qxF "$PUB" "$AK" || printf '%s\n' "$PUB" >> "$AK"

KH="$HOME_DIR/.ssh/known_hosts"
touch "$KH"
ssh-keyscan -T 5 -t ed25519 "$PEER_IP" "$MY_IP" 2>/dev/null >> "$KH" || true
sort -u "$KH" -o "$KH"
chown "$USER_NAME:$USER_NAME" "$KH"

echo "installed"
