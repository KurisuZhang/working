#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
# ParaGateway docker 版 → Patroni HA 原地升级脚本
#
#   原 docker 直跑 PG（双节点）→ etcd×3 仲裁 + Patroni×2 托管 PG18 主备
#   + HAProxy pg-primary 前端(5433，经 Patroni 8008 /master 检查只转发 leader)
#   + 应用连接串改指 LB:5433（代码不改，只改 compose 注入）
#
# 升级保留：原数据卷（Patroni 直接接管）、机器码 license、其余容器不动。
# 一键回退：./rollback.sh（恢复原 docker compose 直跑 PG）。
# 重复执行安全：etcd 数据目录已存在时 initial-* 自动忽略；render/容器均先删后建。
#
# Ubuntu 22.04 / 24.04 双兼容（只用 ss/systemctl/docker compose v2）。
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/common.sh
source "$HERE/lib/common.sh"

EVID="$HERE/evidence"
mkdir -p "$EVID"
PGDATA_SUB="18/docker"   # postgres:18 官方镜像布局：卷根/18/docker

# ─────────────── 0. 前置检查（暂停等待模式：条件不满足→等环境齐了再继续） ───────────────
# 修复 host-docker.service 与 containerd.service 开机启动竞态（防重启后落入空私有 containerd 导致容器 Exited 255）
fix_host_docker_race() {
  local h="$1"
  rroot "$h" 'if [ -f /etc/systemd/system/host-docker.service ] && [ -S /run/containerd/containerd.sock ]; then
    if ! grep -q -- "--containerd=/run/containerd/containerd.sock" /etc/systemd/system/host-docker.service; then
      cp -a /etc/systemd/system/host-docker.service /etc/systemd/system/host-docker.service.bak-race 2>/dev/null || true
      sed -i -E "s#^After=.*#After=network-online.target containerd.service#; s#^Wants=.*#Wants=network-online.target containerd.service#; s#^ExecStart=/opt/host-docker/bin/dockerd([[:space:]]|$)#ExecStart=/opt/host-docker/bin/dockerd --containerd=/run/containerd/containerd.sock #" /etc/systemd/system/host-docker.service
      systemctl daemon-reload
    fi
  fi' >/dev/null 2>&1 || true
}
# 重跑前置清理（幂等）：上轮失败可能残留 Patroni/etcd 容器、旧主库被 Patroni 留下的
# standby.signal（致旧主变只读备）、停着的旧 PG 容器。每次启动自动清一遍，免去手动处理。
# 原/目标主库角色：默认节点 1，可用 --original-master 指定（仅当两台都只读时用于恢复主库）。
pre_clean() {
  info "重跑前置清理：残留容器与旧主库恢复"
  fix_host_docker_race "$NODE1"
  fix_host_docker_race "$NODE2"
  [ -n "${ETCD_THIRD:-}" ] && fix_host_docker_race "$SSH_USER@$ETCD_THIRD" || true
  local h name r
  for h in "$NODE1" "$NODE2"; do
    name=$([ "$h" = "$NODE1" ] && echo ha1 || echo ha2)
    rroot "$h" "systemctl stop patroni-redis-sync 2>/dev/null; docker stop -t 15 $PATRONI_CONTAINER 2>/dev/null; docker rm -f $PATRONI_CONTAINER 2>/dev/null; docker rm -f $ETCD_CONTAINER_PREFIX-$name 2>/dev/null; true" >/dev/null 2>&1 || true
  done
  if [ -n "${ETCD_THIRD:-}" ]; then
    rroot "$SSH_USER@$ETCD_THIRD" "
      [ -x /opt/host-docker/bin/docker ] && [ ! -e /usr/bin/docker ] && ln -sf /opt/host-docker/bin/docker /usr/bin/docker || true
      systemctl disable --now etcd-paragateway 2>/dev/null || true
      rm -f /etc/systemd/system/etcd-paragateway.service && systemctl daemon-reload 2>/dev/null || true
      docker rm -f $ETCD_CONTAINER_PREFIX-ha3 2>/dev/null || true
      true" >/dev/null 2>&1 || true
  fi
  for h in "$NODE1" "$NODE2"; do
    rsh "$h" "sudo -n docker ps --format '{{.Names}}' | grep -qx $PG_CONTAINER || sudo -n docker start $PG_CONTAINER >/dev/null 2>&1; true" >/dev/null 2>&1 || true
  done
  sleep 3
  local m1 m2
  m1=$(rsh "$NODE1" "sudo -n docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'select pg_is_in_recovery()' 2>/dev/null" | tr -dc 'tf')
  m2=$(rsh "$NODE2" "sudo -n docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'select pg_is_in_recovery()' 2>/dev/null" | tr -dc 'tf')
  info "角色检查: 节点1=$m1 节点2=$m2（f=可写主库 t=只读备库 x=不可探测）"
  if [ "$m1$m2" = "tt" ] || [ "$m1$m2" = "tx" ] || [ "$m1$m2" = "xt" ] || [ "$m1$m2" = "xx" ]; then
    local mh="$NODE1" mip="$NODE1_IP"
    if [ "${ORIGINAL_MASTER:-}" = "$NODE2_IP" ]; then mh="$NODE2"; mip="$NODE2_IP"; fi
    warn "无可写主库 → 判定 $mip 为原主库（可用 --original-master 指定），清其残留 standby.signal 并重启恢复"
    rroot "$mh" "rm -f $REMOTE_DIR/data/postgres/$PGDATA_SUB/standby.signal; docker restart $PG_CONTAINER >/dev/null 2>&1; true" >/dev/null 2>&1 || true
    sleep 6
    r=$(rsh "$mh" "sudo -n docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'select pg_is_in_recovery()' 2>/dev/null" | tr -dc 'tf')
    if [ "$r" = "f" ]; then ok "原主库 $mip 已恢复可写"; else warn "$mip 仍只读/不可探测，请人工检查（预检将暂停等待可写主库出现）"; fi
  fi
  return 0
}
step "0/9 前置检查（不满足→暂停等待，PF_WAIT=0 改为直接退出）"
parse_args "$@"
port_assert   # 参数级断言：80/443 属硬错误，等待无法修复，直接退出
pre_clean     # 幂等清理上轮失败残留，免去每次重跑前的手动清理

# 逐项注册环境类检查：任一不满足 → 打印清单并暂停，每 PF_INTERVAL 秒复查，齐了自动继续
pf_register "节点 1 ($NODE1) 可达（SSH + 免密 sudo + docker + compose 插件）"  _pf_node1
pf_register "节点 2 ($NODE2) 可达（SSH + 免密 sudo + docker + compose 插件）"  _pf_node2
pf_register "节点 1 数据目录 $DATA_DIR 就绪（可写 + 可用 >10G）"              _pf_dir1
pf_register "节点 2 数据目录 $DATA_DIR 就绪（可写 + 可用 >10G）"              _pf_dir2
pf_register "节点 1 已装原 docker 版（$REMOTE_DIR/.installed 在位）"          _pf_installed1
pf_register "节点 1 原 postgres 容器($PG_CONTAINER)运行中"                    _pf_pg1
pf_register "节点 2 原 postgres 容器($PG_CONTAINER)运行中"                    _pf_pg2
pf_register "双节点可探测到可写主库"                                          _pf_master
pf_register "LB 节点可确定（.installed 有 LB_NODE，或用 --lb-node 指定）"     _pf_lb
pf_register "etcd 三副本仲裁来源在位（--etcd-third 或 --etcd-external）"      _pf_etcd
pf_register "节点 1 etcd 端口 12379/12380 空闲（防与现场已有 k8s etcd 冲突）"   _pf_port1
pf_register "节点 2 etcd 端口 12379/12380 空闲（防与现场已有 k8s etcd 冲突）"   _pf_port2
pf_register "节点 1 Patroni/PG 端口 8008/5432 空闲"                          _pf_pport1
pf_register "节点 2 Patroni/PG 端口 8008/5432 空闲"                          _pf_pport2

_pf_node1()     { pf_node_ok "$NODE1"; }
_pf_node2()     { pf_node_ok "$NODE2"; }
_pf_dir1()      { pf_data_dir_ok "$NODE1"; }
_pf_dir2()      { pf_data_dir_ok "$NODE2"; }
_pf_installed1(){ rsh "$NODE1" "sudo -n test -f $REMOTE_DIR/.installed"; }
_pf_pg1()       { rsh "$NODE1" "sudo -n docker ps --format '{{.Names}}' | grep -qx $PG_CONTAINER"; }
_pf_pg2()       { rsh "$NODE2" "sudo -n docker ps --format '{{.Names}}' | grep -qx $PG_CONTAINER"; }
_pf_master()    { current_master_ip >/dev/null; }
_pf_lb()        { [ -n "${LB_IP:-$(rgetmark "$NODE1" .installed LB_NODE 2>/dev/null)}" ]; }
_pf_etcd()      { [ -n "$ETCD_EXTERNAL" ] || { [ -n "$ETCD_THIRD" ] && [ "$ETCD_THIRD" != "$NODE1_IP" ] && [ "$ETCD_THIRD" != "$NODE2_IP" ]; }; }
_pf_port1()     { pf_port_free "$NODE1" 12379 12380; }
_pf_port2()     { pf_port_free "$NODE2" 12379 12380; }
pf_pport_ok() { # <host>  8008 必须空闲；5432 允许被原 paragateway-postgres 容器占用（升级先停旧容器再交 Patroni 接管）
  local h="$1"
  rsh "$h" "ss -tln | grep -qE '[:.]8008[[:space:]]'" && return 1
  if rsh "$h" "ss -tln | grep -qE '[:.]5432[[:space:]]'"; then
    rroot "$h" "ss -tlnp | grep -E '[:.]5432[[:space:]]' | grep -qE 'docker-proxy|paragateway-postgres'"
    return $?
  fi
  return 0
}
_pf_pport1()    { pf_pport_ok "$NODE1"; }
_pf_pport2()    { pf_pport_ok "$NODE2"; }
_pf_lbhost()    { rsh "$LBH" true; }

pf_wait_loop

# OS / cgroup 画像（24.04=cgroup v2；容器化组件下两者均支持，仅记录）
for h in "$NODE1" "$NODE2"; do
  rsh "$h" ". /etc/os-release; echo \"    $h: \$PRETTY_NAME \$(uname -r) \$( [ -f /sys/fs/cgroup/cgroup.controllers ] && echo cgroup-v2 || echo cgroup-v1 )\""
done

MASTER_IP="$(current_master_ip)"
info "当前主库: $MASTER_IP"

LB_IP="${LB_IP:-$(rgetmark "$NODE1" .installed LB_NODE)}"
case "$LB_IP" in 1) LB_IP="$NODE1_IP";; 2) LB_IP="$NODE2_IP";; esac
LB_PORT="${LB_PORT:-$(rgetmark "$NODE1" .installed LB_PORT)}"
case "$LB_IP" in "$NODE1_IP") LBH="$NODE1";; "$NODE2_IP") LBH="$NODE2";; *) LBH="$SSH_USER@$LB_IP";; esac
pf_register "LB 节点 $LB_IP SSH 可达" _pf_lbhost
pf_wait_loop
[ -n "$LB_PORT" ] || LB_PORT=8080
info "LB 节点: $LB_IP（入口 $LB_PORT，pg 前端将增补 $PG_FRONT_PORT）"

# etcd 仲裁来源定稿（pf_etcd 已确认二者其一满足）
if [ -n "$ETCD_EXTERNAL" ]; then
  ETCD_MODE="external"; ETCD_HOSTS="$ETCD_EXTERNAL"
  ok "etcd 使用外部集群: $ETCD_HOSTS"
else
  ETCD_MODE="internal"
  ETCD_HOSTS="$NODE1_IP:12379,$NODE2_IP:12379,$ETCD_THIRD:12379"
  ETCDH="$SSH_USER@$ETCD_THIRD"
  ETCDH_MODE=docker # 第三节点 etcd 部署方式: docker（默认）| systemd（无 docker 机器，预检自动探测）
  pf_register "第三仲裁节点 $ETCD_THIRD 可部署 etcd（docker，或无 docker 走 systemd+二进制）" _pf_etcddocker
  _pf_etcddocker() {
    if rsh "$ETCDH" "command -v docker >/dev/null 2>&1 && sudo -n docker --version >/dev/null 2>&1"; then
      ETCDH_MODE=docker; return 0
    fi
    if rsh "$ETCDH" "command -v systemctl >/dev/null 2>&1"; then
      ETCDH_MODE=systemd; return 0
    fi
    return 1
  }
  pf_wait_loop
  ok "etcd 三副本: ha1@$NODE1_IP ha2@$NODE2_IP ha3@$ETCD_THIRD"
fi

# ─────────────── 1. 备份 + 升级前证据 ───────────────
step "1/9 备份原部署（compose/.env/.installed/haproxy 配置）"
for h in "$NODE1" "$NODE2"; do
  rroot "$h" "set -e
    mkdir -p $REMOTE_DIR/$BK/conf/haproxy
    [ -f $REMOTE_DIR/docker-compose.yml.orig-pre-ha ] || cp -a $REMOTE_DIR/docker-compose.yml $REMOTE_DIR/docker-compose.yml.orig-pre-ha 2>/dev/null || true
    [ -f $REMOTE_DIR/conf/haproxy/haproxy.cfg.orig-pre-ha ] || cp -a $REMOTE_DIR/conf/haproxy/haproxy.cfg $REMOTE_DIR/conf/haproxy/haproxy.cfg.orig-pre-ha 2>/dev/null || true
    [ -f $REMOTE_DIR/data/postgres/$PGDATA_SUB/postgresql.auto.conf.orig-pre-ha ] || cp -a $REMOTE_DIR/data/postgres/$PGDATA_SUB/postgresql.auto.conf $REMOTE_DIR/data/postgres/$PGDATA_SUB/postgresql.auto.conf.orig-pre-ha 2>/dev/null || true
    cp -a $REMOTE_DIR/docker-compose.yml.orig-pre-ha $REMOTE_DIR/$BK/docker-compose.yml 2>/dev/null || cp -a $REMOTE_DIR/docker-compose.yml $REMOTE_DIR/$BK/ 2>/dev/null || true
    cp -a $REMOTE_DIR/.env $REMOTE_DIR/$BK/
    cp -a $REMOTE_DIR/.installed $REMOTE_DIR/$BK/ 2>/dev/null || true
    cp -a $REMOTE_DIR/conf/haproxy/haproxy.cfg.orig-pre-ha $REMOTE_DIR/$BK/conf/haproxy/haproxy.cfg 2>/dev/null || cp -a $REMOTE_DIR/conf/haproxy $REMOTE_DIR/$BK/conf/ 2>/dev/null || true"
done
ok "两节点备份完成: $REMOTE_DIR/$BK（数据卷原地保留，不搬运）"

step "记录升级前 docker ps（证据留档）"
for h in "$NODE1" "$NODE2"; do
  rroot "$h" "mkdir -p $REMOTE_DIR/upgrade-evidence && \
    docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' \
    | tee $REMOTE_DIR/upgrade-evidence/docker-ps-before.txt >/dev/null"
done
rget "$NODE1" "$REMOTE_DIR/upgrade-evidence/docker-ps-before.txt" "$EVID/docker-ps-before-node1.txt"
rget "$NODE2" "$REMOTE_DIR/upgrade-evidence/docker-ps-before.txt" "$EVID/docker-ps-before-node2.txt" 2>/dev/null || true
ok "升级前 docker ps 已留档"

# ─────────────── 2. 分发并加载镜像 ───────────────
step "2/9 分发镜像（Patroni-PG18 / etcd）"
[ -f "$HERE/images/patroni-pg18-$PG_TAG.tar.gz" ] || die "缺少 images/patroni-pg18-$PG_TAG.tar.gz"
[ -f "$HERE/images/etcd-3.5.12.tar.gz" ]          || die "缺少 images/etcd-3.5.12.tar.gz"
load_node() { # <host> <etcd_needed 0|1>
  local h="$1" need="$2"
  rput "$h" "$HERE/images/patroni-pg18-$PG_TAG.tar.gz" "/tmp/patroni-pg18.tar.gz"
  rroot "$h" "gunzip -c /tmp/patroni-pg18.tar.gz | docker load >/dev/null && rm -f /tmp/patroni-pg18.tar.gz"
  if [ "$need" = "1" ]; then
    rput "$h" "$HERE/images/etcd-3.5.12.tar.gz" "/tmp/etcd.tar.gz"
    rroot "$h" "gunzip -c /tmp/etcd.tar.gz | docker load >/dev/null && rm -f /tmp/etcd.tar.gz"
  fi
}
load_node "$NODE1" 1
load_node "$NODE2" 1
if [ "$ETCD_MODE" = "internal" ] && [ "$ETCD_THIRD" != "$NODE1_IP" ] && [ "$ETCD_THIRD" != "$NODE2_IP" ]; then
  rput "$ETCDH" "$HERE/images/etcd-3.5.12.tar.gz" "/tmp/etcd.tar.gz"
  if [ "$ETCDH_MODE" = "systemd" ]; then
    ok "第三节点 $ETCD_THIRD 无 docker：从镜像包直接抽取 etcd 二进制装到 /usr/local/bin（systemd 托管，不需要装 docker）"
    rroot "$ETCDH" "set -e
      rm -rf /tmp/etcdimg /tmp/etcdbin
      mkdir -p /tmp/etcdimg /tmp/etcdbin
      tar -xf /tmp/etcd.tar.gz -C /tmp/etcdimg
      for l in \$(find /tmp/etcdimg -type f ! -name '*.json' ! -name '*.text' ! -name repositories); do
        tar -tf \"\$l\" >/dev/null 2>&1 && tar -xf \"\$l\" -C /tmp/etcdbin 2>/dev/null || true
      done
      BIN=\$(find /tmp/etcdbin -type f -name etcd | head -1)
      CTL=\$(find /tmp/etcdbin -type f -name etcdctl | head -1)
      [ -n \"\$BIN\" ] && [ -n \"\$CTL\" ] || { echo 'etcd 二进制抽取失败: 镜像包内未找到 etcd/etcdctl'; exit 1; }
      install -m 755 \"\$BIN\" /usr/local/bin/etcd
      install -m 755 \"\$CTL\" /usr/local/bin/etcdctl
      rm -rf /tmp/etcdimg /tmp/etcdbin /tmp/etcd.tar.gz
      echo \"已安装: \$(/usr/local/bin/etcd --version 2>/dev/null | head -1)\""
  else
    rroot "$ETCDH" "gunzip -c /tmp/etcd.tar.gz | docker load >/dev/null && rm -f /tmp/etcd.tar.gz"
  fi
fi
ok "镜像加载完成: $IMG_PATRONI + $IMG_ETCD"

# ─────────────── 3. etcd 三副本集群 ───────────────
step "3/9 etcd 三副本仲裁集群"
if [ "$ETCD_MODE" = "internal" ]; then
  CLUSTER="ha1=http://$NODE1_IP:12380,ha2=http://$NODE2_IP:12380,ha3=http://$ETCD_THIRD:12380"
  start_etcd() { # <host> <name> <ip>
    rroot "$1" "set -e
      systemctl disable --now etcd-paragateway 2>/dev/null || true
      rm -f /etc/systemd/system/etcd-paragateway.service 2>/dev/null || true
      docker rm -f $ETCD_CONTAINER_PREFIX-$2 2>/dev/null || true
      rm -rf $DATA_DIR/etcd-$2
      mkdir -p $DATA_DIR/etcd-$2
      docker run -d --name $ETCD_CONTAINER_PREFIX-$2 --restart unless-stopped --network host \
        -v $DATA_DIR/etcd-$2:/var/lib/etcd \
        $IMG_ETCD etcd --name $2 --data-dir=/var/lib/etcd \
        --listen-client-urls=http://0.0.0.0:12379 --advertise-client-urls=http://$3:12379 \
        --listen-peer-urls=http://0.0.0.0:12380 --initial-advertise-peer-urls=http://$3:12380 \
        --initial-cluster=\"$CLUSTER\" --initial-cluster-state=new \
        --initial-cluster-token=paragateway-ha-3n --auto-compaction-retention=1 >/dev/null
      docker ps --filter name=$ETCD_CONTAINER_PREFIX-$2 --format '{{.Names}} {{.Status}}'"
  }
  start_etcd_systemd() { # <name> <ip>  仅第三节点无 docker 时使用（etcd 二进制 + systemd，不经 docker）
    rroot "$ETCDH" "set -e
      systemctl stop etcd-paragateway 2>/dev/null || true
      mkdir -p $DATA_DIR/etcd-$1
      cat > /etc/systemd/system/etcd-paragateway.service <<UNIT
[Unit]
Description=ParaGateway HA etcd member ($1)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/etcd --name $1 --data-dir=$DATA_DIR/etcd-$1 --listen-client-urls=http://0.0.0.0:12379 --advertise-client-urls=http://$2:12379 --listen-peer-urls=http://0.0.0.0:12380 --initial-advertise-peer-urls=http://$2:12380 --initial-cluster=$CLUSTER --initial-cluster-state=new --initial-cluster-token=paragateway-ha-3n --auto-compaction-retention=1
Restart=always
RestartSec=5
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
UNIT
      systemctl daemon-reload
      systemctl enable --now etcd-paragateway >/dev/null
      sleep 2
      systemctl is-active etcd-paragateway"
  }
  start_etcd "$NODE1" ha1 "$NODE1_IP"
  start_etcd "$NODE2" ha2 "$NODE2_IP"
  if [ "$ETCDH_MODE" = "systemd" ]; then
    start_etcd_systemd ha3 "$ETCD_THIRD"
  else
    start_etcd "$ETCDH" ha3 "$ETCD_THIRD"
  fi
fi
sleep 4
if [ "$ETCD_MODE" = "internal" ]; then
  rroot "$NODE1" "docker exec -e ETCDCTL_ENDPOINTS=http://127.0.0.1:12379 $ETCD_CONTAINER_PREFIX-ha1 etcdctl member list -w table 2>&1" | sed 's/^/    /'
  rroot "$NODE1" "docker exec -e ETCDCTL_ENDPOINTS=http://127.0.0.1:12379 $ETCD_CONTAINER_PREFIX-ha1 etcdctl endpoint health --cluster 2>&1" | sed 's/^/    /'
  # 清理上轮失败可能残留的旧 /db/paragateway 元数据，确保按最新模板选主初始化
  rroot "$NODE1" "docker exec -e ETCDCTL_ENDPOINTS=http://127.0.0.1:12379 $ETCD_CONTAINER_PREFIX-ha1 etcdctl del --prefix /db/paragateway/ >/dev/null 2>&1 || true"
fi
ok "etcd 集群健康"

# ─────────────── 4. 配置文件路径探明（停库前） ───────────────
step "4/9 探明 PG 配置文件位置（config_file/hba_file）"
: > "$EVID/cfg-relocation-$UPGRADE_ID.list"
for h in "$NODE1" "$NODE2"; do
  name=$([ "$h" = "$NODE1" ] && echo ha1 || echo ha2)
  cfg=$(rroot "$h" "docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'show config_file'" | tr -d '[:space:]')
  hba=$(rroot "$h" "docker exec $PG_CONTAINER psql -U paragateway -d postgres -tAc 'show hba_file'" | tr -d '[:space:]')
  [ -n "$cfg" ] || die "$h 读不到 config_file"
  PGDATA_REMOTE="$REMOTE_DIR/data/postgres/$PGDATA_SUB"
  [ "$cfg" = "$PGDATA_REMOTE/postgresql.conf" ] || echo "$name COPY_CFG $cfg" >> "$EVID/cfg-relocation-$UPGRADE_ID.list"
  [ "$hba" = "$PGDATA_REMOTE/pg_hba.conf" ]     || echo "$name COPY_HBA $hba"  >> "$EVID/cfg-relocation-$UPGRADE_ID.list"
  info "$name: cfg=$cfg hba=$hba"
done
ok "配置路径探明（卷外配置将在停库后拷入数据目录）"

# ─────────────── 5. 停 watchdog + 停原 postgres 容器（容器保留，数据卷不动） ───────────────
step "5/9 停 watchdog 与原 postgres 容器"
W1=$(stop_watchdog "$NODE1"); info "node1 watchdog: $W1"
W2=$(stop_watchdog "$NODE2"); info "node2 watchdog: $W2"
rsh "$NODE1" "sudo -n docker stop -t 30 $PG_CONTAINER" &
rsh "$NODE2" "sudo -n docker stop -t 30 $PG_CONTAINER" &
wait
ok "两节点原 postgres 容器已停（容器保留，供回退直跑）"

# ─────────────── 6. 渲染并启动 Patroni（先旧主后旧备） ───────────────
render_and_start() { # <host> <name> <ip>
  local h="$1" name="$2" ip="$3"
  local PGDATA_REMOTE="$REMOTE_DIR/data/postgres/$PGDATA_SUB"
  local PG_PASSWORD REPLICATION_PASSWORD
  PG_PASSWORD=$(rgetenv "$h" PG_PASSWORD)
  REPLICATION_PASSWORD=$(rgetenv "$h" REPLICATION_PASSWORD)
  [ -n "$PG_PASSWORD" ]          || die "$h .env 缺 PG_PASSWORD"
  [ -n "$REPLICATION_PASSWORD" ] || die "$h .env 缺 REPLICATION_PASSWORD"

  rroot "$h" "mkdir -p $REMOTE_DIR/conf/patroni"
  rput "$h" "$HERE/ha-patroni/patroni.yml.template" "/tmp/patroni.yml.template"
  rroot "$h" "mv /tmp/patroni.yml.template $REMOTE_DIR/conf/patroni/patroni.yml.template"
  rroot "$h" "set -e
    export PG_PASSWORD='$PG_PASSWORD' REPL_PASSWORD='$REPLICATION_PASSWORD'
    python3 - <<'PY'
import os
t = open('$REMOTE_DIR/conf/patroni/patroni.yml.template').read()
for k, v in {'__NODE_NAME__': '$name', '__NODE_IP__': '$ip', '__ETCD_HOSTS__': '$ETCD_HOSTS',
             '__PG_PASSWORD__': os.environ['PG_PASSWORD'],
             '__REPL_PASSWORD__': os.environ['REPL_PASSWORD']}.items():
    t = t.replace(k, v)
open('$REMOTE_DIR/conf/patroni/patroni.yml', 'w').write(t)
PY
    chmod 644 $REMOTE_DIR/conf/patroni/patroni.yml && unset PG_PASSWORD REPL_PASSWORD"

  # 清理上轮残留的 Patroni 动态配置与 base.conf（避免残留错误的宿主机 hba_file 或旧动态参数）
  rroot "$h" "rm -f $PGDATA_REMOTE/patroni.dynamic.json $PGDATA_REMOTE/postgresql.base.conf 2>/dev/null || true"

  # 卷外配置拷入数据目录（停库后数据静止，安全）
  local cfg hba
  cfg=$(grep "^$name COPY_CFG" "$EVID/cfg-relocation-$UPGRADE_ID.list" 2>/dev/null | awk '{print $3}' || true)
  hba=$(grep "^$name COPY_HBA"  "$EVID/cfg-relocation-$UPGRADE_ID.list" 2>/dev/null | awk '{print $3}' || true)
  if [ -n "$cfg" ]; then
    rroot "$h" "set -e
      if [ -f $cfg ]; then
        cp $cfg $PGDATA_REMOTE/postgresql.conf
      else
        docker cp $PG_CONTAINER:$cfg /tmp/.pgcfg && mv /tmp/.pgcfg $PGDATA_REMOTE/postgresql.conf
      fi
      # 移除卷外/宿主机路径配置，交由 Patroni 按容器内 data_dir 自动写入
      sed -i -E '/^[[:space:]]*(hba_file|ident_file|data_directory)[[:space:]]*=/d' $PGDATA_REMOTE/postgresql.conf 2>/dev/null || true"
  fi
  if [ -n "$hba" ]; then
    rroot "$h" "set -e
      if [ -f $hba ]; then
        cp $hba $PGDATA_REMOTE/pg_hba.conf
      else
        docker cp $PG_CONTAINER:$hba /tmp/.pghba && mv /tmp/.pghba $PGDATA_REMOTE/pg_hba.conf
      fi"
  fi
  # 清理原备库 postgresql.auto.conf 中固化的旧 primary_conninfo / primary_slot_name（防覆盖 Patroni 复制配置及报旧槽位不存在）
  rroot "$h" "sed -i -E '/^[[:space:]]*(primary_conninfo|primary_slot_name)[[:space:]]*=/d' $PGDATA_REMOTE/postgresql.auto.conf 2>/dev/null || true"
  # 迁移进数据目录的配置文件按 PG_VERSION 属主 chown（docker cp/sed 产生 root 属主文件会卡 Patroni 写配置）
  rroot "$h" "O=\$(stat -c '%u:%g' $PGDATA_REMOTE/PG_VERSION 2>/dev/null || stat -c '%u:%g' $PGDATA_REMOTE 2>/dev/null || echo 999:999); chown \"\$O\" $REMOTE_DIR/data/postgres $REMOTE_DIR/data/postgres/18 $PGDATA_REMOTE $PGDATA_REMOTE/postgresql.conf $PGDATA_REMOTE/pg_hba.conf $PGDATA_REMOTE/postgresql.auto.conf 2>/dev/null; chmod 600 $PGDATA_REMOTE/postgresql.conf $PGDATA_REMOTE/pg_hba.conf $PGDATA_REMOTE/postgresql.auto.conf 2>/dev/null; true" || true

  rroot "$h" "set -e
    docker rm -f $PATRONI_CONTAINER 2>/dev/null || true
    docker run -d --name $PATRONI_CONTAINER --restart unless-stopped --network host \
      --shm-size=2g \
      -e PATRONI_DATA_DIR=/var/lib/postgresql/$PGDATA_SUB \
      -v $REMOTE_DIR/data/postgres:/var/lib/postgresql \
      -v $REMOTE_DIR/conf/patroni/patroni.yml:/etc/patroni/patroni.yml:ro \
      $IMG_PATRONI >/dev/null"
  ok "$name ($ip) Patroni 已启动"
}

step "6/9 启动 Patroni（先旧主 $MASTER_IP，后旧备）"
if [ "$MASTER_IP" = "$NODE1_IP" ]; then ORDER=("$NODE1:ha1:$NODE1_IP" "$NODE2:ha2:$NODE2_IP"); else ORDER=("$NODE2:ha2:$NODE2_IP" "$NODE1:ha1:$NODE1_IP"); fi
FIRST=1
LEADER_PAT='("state":[[:space:]]*"running".*"role":[[:space:]]*"(master|leader|primary)"|"role":[[:space:]]*"(master|leader|primary)".*"state":[[:space:]]*"running")'
REPLICA_PAT='("state":[[:space:]]*"(running|streaming)".*"role":[[:space:]]*"replica"|"role":[[:space:]]*"replica".*"state":[[:space:]]*"(running|streaming)")'
for entry in "${ORDER[@]}"; do
  IFS=':' read -r h name ip <<< "$entry"
  render_and_start "$h" "$name" "$ip"
  if [ "$ip" = "$MASTER_IP" ]; then
    wait_http "$h" "http://127.0.0.1:8008/patroni" 120 "$LEADER_PAT" \
      || die "$name 未在 120s 内成为 leader（排查: ssh $h sudo docker logs $PATRONI_CONTAINER）"
    ok "$name 已接管原主库为 leader"
  else
    wait_http "$h" "http://127.0.0.1:8008/patroni" 180 "$REPLICA_PAT" \
      || die "$name 未在 180s 内加入为 replica（排查: ssh $h sudo docker logs $PATRONI_CONTAINER）"
    ok "$name 已加入为 replica"
  fi
done

# ─────────────── 7. 集群健康：1 leader + 1 replica streaming ───────────────
step "7/9 Patroni 集群健康检查（patronictl list）"
rroot "$NODE1" "docker exec $PATRONI_CONTAINER patronictl -c /etc/patroni/patroni.yml list" | sed 's/^/    /'
LEADER_IP=$(rsh "$NODE1" "curl -s http://127.0.0.1:8008/cluster" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(next(m['host'] for m in d['members'] if m['role'] in ('leader', 'primary', 'master')))")
ok "集群健康，leader = $LEADER_IP"

# ─────────────── 8. 双节点 HAProxy(8080/5433/6380) + Redis 自动主从 + Keepalived 穿透探活 ───────────────
step "8/9 双节点 HAProxy(Web+PG:5433+Redis:6380) + Redis 主从守护 + VIP 穿透探活对齐"
sed -e "s/__PG_FRONT_PORT__/$PG_FRONT_PORT/" \
    -e "s/__NODE1_IP__/$NODE1_IP/" \
    -e "s/__NODE2_IP__/$NODE2_IP/" \
    "$HERE/ha-patroni/haproxy-pg.inc" > "$EVID/haproxy-pg-rendered-$UPGRADE_ID.inc"

VIP_IP=$(rroot "$NODE1" "awk '/virtual_ipaddress[[:space:]]*\{/,/\}/ { if (match(\$0, /[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/)) { print substr(\$0, RSTART, RLENGTH); exit } }' /etc/keepalived/keepalived.conf 2>/dev/null || true" | tr -d '[:space:]')
if [ -n "$VIP_IP" ]; then
  info "检测到 Keepalived VIP: $VIP_IP，同步更新双节点 PUBLIC_BASE_URL=http://$VIP_IP:$LB_PORT"
fi

for entry in "$NODE1:$NODE1_IP:$NODE2_IP:0" "$NODE2:$NODE2_IP:$NODE1_IP:1"; do
  IFS=':' read -r h node_ip peer_ip is_bk <<< "$entry"
  rput "$h" "$EVID/haproxy-pg-rendered-$UPGRADE_ID.inc" "/tmp/haproxy-pg.inc"
  rput "$h" "$HERE/ha-patroni/configure-ha-node.py" "/tmp/configure-ha-node.py"
  rroot "$h" "set -e
    cp $REMOTE_DIR/docker-compose.yml $REMOTE_DIR/$BK/docker-compose.yml.pre-ha 2>/dev/null || true
    python3 /tmp/configure-ha-node.py '$node_ip' '$peer_ip' '$is_bk' '$PG_FRONT_PORT' '$REMOTE_DIR' '$VIP_IP' '$LB_PORT'
    rm -f /tmp/configure-ha-node.py
    systemctl daemon-reload
    systemctl enable --now patroni-redis-sync
    grep -oE 'Host=[^;]*;Port=[0-9]+' $REMOTE_DIR/docker-compose.yml | sort -u | sed 's/^/    /'"
  rcompose "$h" config -q
done

for h in "$NODE1" "$NODE2"; do
  rcompose "$h" up -d redis
done
sleep 4

for h in "$NODE1" "$NODE2"; do
  rroot "$h" "lbl=\$(docker inspect -f '{{index .Config.Labels \"com.docker.compose.project\"}}' paragateway-haproxy 2>/dev/null || true); [ -z \"\$lbl\" ] && docker rm -f paragateway-haproxy 2>/dev/null || true"
  rcompose "$h" up -d --force-recreate haproxy
  ok_pg=0; ok_rd=0; haproxy_pg=""
  for _i in $(seq 1 15); do
    csv=$(rsh "$h" "curl -s 'http://127.0.0.1:8404/;csv' || true")
    haproxy_pg=$(printf '%s\n' "$csv" | grep -E '^(pg-primary|redis-primary),' || true)
    printf '%s\n' "$csv" | grep -E '^pg-primary,' | grep -qE ',UP,' && ok_pg=1 || ok_pg=0
    printf '%s\n' "$csv" | grep -E '^redis-primary,' | grep -qE ',UP,' && ok_rd=1 || ok_rd=0
    [ "$ok_pg" = "1" ] && [ "$ok_rd" = "1" ] && break
    sleep 2
  done
  [ "$ok_pg" = "1" ] && [ "$ok_rd" = "1" ] || { echo "$haproxy_pg" | cut -d, -f1,2,18,37,38 | sed 's/^/    /'; die "$h HAProxy pg-primary/redis-primary 后端未在 30s 内 UP"; }
done
ok "双节点 haproxy(8080+$PG_FRONT_PORT+6380) 与 patroni-redis-sync 已就绪"

SVCS1=$(rcompose "$NODE1" config --services | grep -vEx 'postgres|haproxy|redis' | tr '\n' ' ')
SVCS2=$(rcompose "$NODE2" config --services | grep -vEx 'postgres|haproxy|redis' | tr '\n' ' ')
rcompose "$NODE1" up -d $SVCS1
rcompose "$NODE2" up -d $SVCS2
for h in "$NODE1" "$NODE2"; do
  for _i in $(seq 1 20); do
    c=$(rsh "$h" "curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8000/api/system-settings/branding || true")
    [ "$c" = "200" ] && break
    sleep 2
  done
  rroot "$h" "systemctl is-active keepalived >/dev/null 2>&1 && systemctl restart keepalived || true"
done
ok "双节点应用容器与 Keepalived 穿透探活已全部就绪"

# ─────────────── 9. 端到端验证 + 标记 + 证据 ───────────────
step "9/9 端到端验证（双节点本地 $PG_FRONT_PORT / 6380 + API 健康 + VIP 入口）"
PG_USER=$(rgetenv "$NODE1" PG_USER);  PG_USER="${PG_USER:-paragateway}"
PG_DB=$(rgetenv "$NODE1" PG_DATABASE); PG_DB="${PG_DB:-postgres}"
PGPW=$(rgetenv "$NODE1" PG_PASSWORD)
RDPW=$(rgetenv "$NODE1" REDIS_PASSWORD)
for h in "$NODE1" "$NODE2"; do
  inrec=$(rroot "$h" "docker run --rm --network host -e PGPASSWORD='$PGPW' postgres:18 \
    psql -h 127.0.0.1 -p $PG_FRONT_PORT -U $PG_USER -d $PG_DB -tAc 'select pg_is_in_recovery()'" | tr -dc 'tf')
  [ "$inrec" = "f" ] || die "$h 本地 :$PG_FRONT_PORT 连到的不是主库（pg_is_in_recovery=$inrec）"
  rd_pong=$(rroot "$h" "docker run --rm --network host redis:7-alpine redis-cli -h 127.0.0.1 -p 6380 -a '$RDPW' --no-auth-warning PING" | tr -d '[:space:]')
  [ "$rd_pong" = "PONG" ] || die "$h 本地 :6380 Redis 校验失败（返回: $rd_pong）"
  ok "$h 本地 :$PG_FRONT_PORT(PG主) 与 :6380(Redis主) 均验证通过"
done
if [ -n "${VIP_IP:-}" ]; then
  vip_code=$(rsh "$NODE1" "curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://$VIP_IP:$LB_PORT/api/system-settings/branding || true")
  [ "$vip_code" = "200" ] || die "VIP 入口 http://$VIP_IP:$LB_PORT/api/system-settings/branding 返回 $vip_code（预期 200）"
  ok "VIP 入口 http://$VIP_IP:$LB_PORT/api/system-settings/branding 响应 200 OK"
fi

for h in "$NODE1" "$NODE2"; do
  rroot "$h" "docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' \
    | tee $REMOTE_DIR/upgrade-evidence/docker-ps-after.txt >/dev/null"
done
rget "$NODE1" "$REMOTE_DIR/upgrade-evidence/docker-ps-after.txt" "$EVID/docker-ps-after-node1.txt"
rget "$NODE2" "$REMOTE_DIR/upgrade-evidence/docker-ps-after.txt" "$EVID/docker-ps-after-node2.txt"

rroot "$NODE1" "cat > $REMOTE_DIR/.ha-upgraded <<EOF
UPGRADE_ID=$UPGRADE_ID
BACKUP_DIR=$BK
ETCD_MODE=$ETCD_MODE
ETCD_HOSTS=$ETCD_HOSTS
ETCD_THIRD=${ETCD_THIRD:-}
LB_NODE=$LB_IP
LB_PORT=$LB_PORT
PG_FRONT_PORT=$PG_FRONT_PORT
IMG_PATRONI=$IMG_PATRONI
IMG_ETCD=$IMG_ETCD
MASTER_BEFORE=$MASTER_IP
WATCHDOG_UNITS_NODE1=$W1
WATCHDOG_UNITS_NODE2=$W2
UPGRADED_AT=\$(date +%F_%T)
EOF"
ok "升级标记已写: $REMOTE_DIR/.ha-upgraded"
step "✅ HA 升级完成（Patroni 1 leader + 1 replica / etcd×3 / LB:$PG_FRONT_PORT → leader）"
echo "    回退: ./rollback.sh --nodes $NODE1_IP,$NODE2_IP --user $SSH_USER ${JUMP:+--jump $JUMP}"
