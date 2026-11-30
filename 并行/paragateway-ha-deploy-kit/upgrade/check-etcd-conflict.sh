#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# 64 号机（或任一目标机）旧 K8S 残留与本包 etcd 的冲突自检
# 用法：在目标机上直接 bash check-etcd-conflict.sh（无需 root，输出即结论）
# 背景：该机装过 kubeadm K8S，搬移后未起；旧 etcd 若开机自启或被手工拉起，
#       会与本包 HA etcd（host network, 12379/12380）抢端口。
# ═══════════════════════════════════════════════════════════════════
set -u
bad=0
echo "== 1. etcd/kubelet systemd 自启状态（kubeadm 残留的自启是搬移后自动抢端口的根源）=="
for u in etcd etcd.service etcd-member kubelet; do
  st=$(systemctl is-enabled "$u" 2>/dev/null) || st="not-found"
  [ "$st" = "not-found" ] && continue
  printf "  %-16s %s\n" "$u" "$st"
  [ "$st" = "enabled" ] && bad=$((bad+1))
done
[ "$bad" -eq 0 ] && echo "  无 etcd/kubelet 自启 ✔" || echo "  存在 enabled 自启 ✘（需 systemctl disable 或清理）"

echo "== 2. 12379/12380 端口当前占用 =="
ss -tln | grep -E ':(12379|12380)[[:space:]]' && bad=$((bad+1)) || echo "  12379/12380 空闲 ✔"

echo "== 3. 残留容器 / manifest =="
docker ps -a --format '{{.Names}}\t{{.Status}}\t{{.Image}}' 2>/dev/null | grep -Ei 'etcd|kube' && echo "  ↑有残留容器，若 Status 非 Exited 会抢端口" || echo "  无 etcd/kube 容器 ✔"
ls /etc/kubernetes/manifests/*.yaml 2>/dev/null && echo "  ↑有 static pod manifest，kubelet 起来就会拉起 etcd" || echo "  无 k8s static manifest ✔"

echo "== 4. 结论 =="
if [ "$bad" -eq 0 ]; then
  echo "该机与本包 etcd 无冲突，可直接作为 --etcd-third 第三仲裁节点。"
else
  echo "该机存在 $bad 处冲突风险：需先 disable/清理上述 enabled 单元与残留容器，"
  echo "或改用其他干净节点做 --etcd-third；本包 upgrade.sh 前置检查在端口被占时会暂停等待。"
fi
