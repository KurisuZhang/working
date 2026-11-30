#!/usr/bin/env bash
# 节点互信（被 deploy.sh source）：让两个节点用一把【集群专用】密钥互相免密 SSH。
#
# 为什么需要：rejoin-as-standby.sh 的最后一步要把渲染好的 HAProxy 配置推到 LB 节点（对端），
#   才能把恢复的节点加回负载池。没有节点互信，这一步只能人工完成。
#
# 安全边界（务必知悉）：
#   - 这是【节点之间】的互信：任一节点可以部署用户身份登录另一台，而部署用户有免密 sudo。
#     任一节点被攻破等于两台都失守。这是部署者明确选择的取舍。
#   - 每次部署生成一把【新的】专用密钥，不复用运维机的私钥；运维机的私钥从不下发。
#   - 私钥只存在于两个节点的 ~/.ssh/paragateway-ha（权限 600）；运维机上用完即删。
#   - 撤销：uninstall.sh 会自动移除；手工撤销见 README。

setup_node_trust() {
  step "2c 配置节点互信（集群专用密钥）"
  local key="$WORK/ha_cluster_key" comment="paragateway-ha-cluster" pub fp
  rm -f "$key" "$key.pub"
  ssh-keygen -q -t ed25519 -N "" -C "$comment" -f "$key" || die "生成集群密钥失败"
  pub=$(cat "$key.pub")
  fp=$(ssh-keygen -lf "$key.pub" | awk '{print $2}')

  for h in "$NODE1" "$NODE2"; do
    local my peer
    if [ "$h" = "$NODE1" ]; then my="$NODE1_IP"; peer="$NODE2_IP"; else my="$NODE2_IP"; peer="$NODE1_IP"; fi
    # 文件用 scp 传，逻辑放在独立脚本里执行：不在 shell 字符串里嵌套引号
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$key"     "$h:/tmp/.paragateway-ha.key" \
      || die "无法把集群私钥传到 $h"
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$key.pub" "$h:/tmp/.paragateway-ha.key.pub" \
      || die "无法把集群公钥传到 $h"
    scp -q -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$PKG_DIR/lib/node-install-key.sh" "$h:/tmp/.paragateway-install-key.sh" \
      || die "无法把安装脚本传到 $h"
    local out
    out=$(rroot "$h" "bash /tmp/.paragateway-install-key.sh '$SSH_USER' '$my' '$peer' '$pub'; rc=\$?; rm -f /tmp/.paragateway-install-key.sh; exit \$rc") \
      || die "在 $h 上安装集群密钥失败"
    printf '%s' "$out" | grep -q '^installed$' || die "$h 未确认安装成功"
  done
  rm -f "$key" "$key.pub"            # 运维机上不保留集群私钥

  # 验证双向连通（StrictHostKeyChecking=yes：host key 已预置，对不上就该失败）
  local ts="ssh -i \$HOME/.ssh/paragateway-ha -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes"
  rsh "$NODE1" "$ts $SSH_USER@$NODE2_IP echo peer-ok" | grep -q '^peer-ok$' || die "节点 1 无法用集群密钥登录节点 2"
  rsh "$NODE2" "$ts $SSH_USER@$NODE1_IP echo peer-ok" | grep -q '^peer-ok$' || die "节点 2 无法用集群密钥登录节点 1"
  info "集群密钥指纹 $fp（注释 $comment）"
  ok "两节点可互相免密登录"
}
