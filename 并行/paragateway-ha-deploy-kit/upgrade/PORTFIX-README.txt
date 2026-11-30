etcd 端口修改补丁（2026-11-27 v2）
====================================

背景：现场 10.157.64.14 客户 K8S etcd 占用 2379/2380 且不可清理，
本包内置 etcd 改用 12379（客户端口）/ 12380（peer 口）。

v2 新增：10.157.64.14（k8s-master-1）不装 docker —— 第三台 etcd 成员
自动改走「二进制 + systemd」部署，不需要客户装 docker，不需要外网：
  - 从包内 images/etcd-3.5.12.tar.gz 直接抽出 etcd/etcdctl 二进制，
    装到 /usr/local/bin/etcd、/usr/local/bin/etcdctl
  - 写 /etc/systemd/system/etcd-paragateway.service 并 enable --now
  - 节点 1/2（有 docker）仍走原 docker 容器方式，行为不变
  - 预检自动探测：第三节点有 docker → docker 方式；无 docker 有 systemctl → systemd 方式

改动文件（4 个，直接覆盖到包目录）：
  upgrade.sh               —— etcd 启动参数、集群地址、preflight 端口检查、etcdctl 端点
                              + 第三节点无 docker 时的 systemd 部署分支
  lib/common.sh            —— 端口默认值（可用环境变量 ETCD_CLIENT_PORT/ETCD_PEER_PORT 覆盖）、安全断言
  check-etcd-conflict.sh   —— 冲突自检改为检查 12379/12380
  rollback.sh              —— 第三节点停止时兼容 systemd 单元与 docker 容器两种方式

现场操作（在放 upgrade.sh 的那台机器上）：
  1. cd <包目录>
  2. 备份: cp -a upgrade.sh upgrade.sh.bak-2379
  3. 解压本补丁覆盖（tar -xzf paragateway-ha-portfix-20261127.tar.gz -C <包目录>）
  4. 核对: grep -n '12379\|12380' upgrade.sh | head
     upgrade.sh 内不应再有裸的 2379/2380
  5. 三台机器确认新端口空闲: ss -tln | grep -E ':(12379|12380)[[:space:]]'
  6. 若之前试跑过升级，先清残留：
     - 节点1/2（有 docker）:
       docker ps -a --filter name=etcd-ha
       docker rm -f etcd-ha-ha1 etcd-ha-ha2 2>/dev/null
     - 10.157.64.14（无 docker，跳过 docker 命令，直接）:
       systemctl stop etcd-paragateway 2>/dev/null; systemctl disable etcd-paragateway 2>/dev/null
     - 任意一台（清数据）: rm -rf /data/pga-ha/etcd-ha-*
  7. 按原参数重跑 upgrade.sh（无需手动重启 etcd，脚本会自行删旧建新；
     节点1/2 由 docker 重建，.14 由 systemd 重建）

验收点（upgrade.sh 跑到 3/9 后）：
  - 节点1: docker exec -e ETCDCTL_ENDPOINTS=http://127.0.0.1:12379 etcd-ha-ha1 etcdctl endpoint health --cluster
  - .14:   systemctl is-active etcd-paragateway → active
           ss -tln | grep 12379 → 我们自己的 etcd 在 12379 监听
  - 客户的 K8S etcd（占 2379/2380）不受任何影响，也不要去动它

改动必须在 Linux 机器上做/校验；从 Windows 传文件注意别带 CRLF 换行。
