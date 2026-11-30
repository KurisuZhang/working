#!/usr/bin/env bash
# ParaGateway 双机 + 3 节点 etcd 零丢数据启停与运维脚本
# 特点：
#   1. 绝不删除 /opt/paragateway-ha/data 与 /data/pga-ha 任何数据
#   2. 绝不触碰 10.157.64.14 上的 K8s 及 K8s 自带 etcd (2379)
#   3. 启动 compose 服务时显式指定 redis haproxy api web，避免拉起旧版单机 postgres 容器抢占 5432 端口
#
# 用法：
#   /home/nd/ha-ctl.sh status                  # 查看 VIP、Patroni、Redis、HAProxy 与三节点容器状态
#   /home/nd/ha-ctl.sh restart-web [节点IP]     # 滚动重启 Web 容器（零停机、零丢数据）
#   /home/nd/ha-ctl.sh restart-app [节点IP]     # 滚动重启 API + Web 容器（零停机、零丢数据）
#   /home/nd/ha-ctl.sh start                   # 按依赖顺序启动全集群（etcd -> Patroni -> Redis -> HAProxy/API/Web）
#   /home/nd/ha-ctl.sh stop                    # 按逆序优雅停止全集群（保留全部容器与数据卷）
#   /home/nd/ha-ctl.sh restart                 # 优雅重启全集群（零丢数据）

set -uo pipefail

NODE1="10.157.64.17"
NODE2="10.157.64.18"
ETCD3="10.157.64.14"
VIP="10.157.64.240"
VIP_PORT="8080"
SSH_USER="nd"
REMOTE_DIR="/opt/paragateway-ha"

SSH_OPTS=(-o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new -o BatchMode=yes)

rssh() {
  local ip="$1"; shift
  ssh "${SSH_OPTS[@]}" "${SSH_USER}@${ip}" "$@"
}

node_alive() {
  local ip="$1"
  rssh "$ip" "true" >/dev/null 2>&1
}

etcd_name_for() {
  case "$1" in
    "$NODE1") echo "etcd-ha-ha1" ;;
    "$NODE2") echo "etcd-ha-ha2" ;;
    "$ETCD3") echo "etcd-ha-ha3" ;;
  esac
}

wait_web_ready() {
  local ip="$1" max_wait="${2:-30}" i=0 code=""
  while [ "$i" -lt "$max_wait" ]; do
    code=$(rssh "$ip" "curl -sS -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:8000/api/system-settings/branding || true" 2>/dev/null || true)
    if [ "$code" = "200" ]; then
      echo "    [ OK ] $ip Web+API 就绪 (HTTP 200)"
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  echo "    [WARN] $ip Web+API 在 ${max_wait}s 内未返回 200（当前: ${code:-unreachable}）"
  return 1
}

cmd_status() {
  echo "══════════════════ 1. VIP 入口健康 (${VIP}:${VIP_PORT}) ══════════════════"
  local vip_root vip_api
  vip_root=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 4 "http://${VIP}:${VIP_PORT}/" 2>/dev/null || echo "ERR")
  vip_api=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 4 "http://${VIP}:${VIP_PORT}/api/system-settings/branding" 2>/dev/null || echo "ERR")
  echo "  VIP 首页 HTTP=${vip_root} | Branding API HTTP=${vip_api}"

  for ip in "$NODE1" "$NODE2"; do
    echo ""
    echo "══════════════════ 2. 网关节点 ${ip} ══════════════════"
    if ! node_alive "$ip"; then
      echo "  [OFFLINE] 节点 ${ip} 当前不可达（关机或重启中）"
      continue
    fi
    rssh "$ip" "sudo -n bash -s" <<'EOS'
      vip_bound=$(ip -4 addr show | grep -o '10\.157\.64\.240' || true)
      echo "  Keepalived: $(systemctl is-active keepalived 2>/dev/null || echo unknown) | VIP在本机: ${vip_bound:-否} | patroni-redis-sync: $(systemctl is-active patroni-redis-sync 2>/dev/null || echo unknown)"
      echo "  容器状态:"
      docker ps -a --format '    {{.Names}}\t{{.Status}}' | grep -E 'paragateway|etcd-ha' || true
      echo "  HAProxy 后端摘要:"
      curl -sS --max-time 2 "http://127.0.0.1:8404/;csv" 2>/dev/null | awk -F, 'NR>1 && ($2=="node1" || $2=="node2" || $2=="BACKEND") {printf "    %-15s %-8s %-6s check=%s\n", $1, $2, $18, $37}' || echo "    (HAProxy 未运行)"
      echo "  Patroni 集群:"
      echo -n "    "; curl -sS --max-time 2 http://127.0.0.1:8008/cluster 2>/dev/null || echo "(Patroni 未运行)"
      echo ""
EOS
  done

  echo ""
  echo "══════════════════ 3. 仲裁节点 ${ETCD3} (仅 etcd-ha-ha3) ══════════════════"
  if node_alive "$ETCD3"; then
    rssh "$ETCD3" "sudo -n docker ps -a --filter name=etcd-ha-ha3 --format '  {{.Names}}\t{{.Status}}'; echo -n '  etcd 12379 health: '; curl -sS --max-time 2 http://127.0.0.1:12379/health || echo '(未运行)'; echo ''"
  else
    echo "  [OFFLINE] 节点 ${ETCD3} 当前不可达"
  fi
}

cmd_restart_web() {
  local target="${1:-all}"
  local nodes=("$NODE1" "$NODE2")
  [ "$target" != "all" ] && nodes=("$target")

  for ip in "${nodes[@]}"; do
    echo "==> 重启 ${ip} 上的 paragateway-web（保留全部数据与会话密钥）..."
    if ! node_alive "$ip"; then
      echo "    [SKIP] ${ip} 当前不可达，跳过"
      continue
    fi
    rssh "$ip" "cd ${REMOTE_DIR} && sudo -n docker compose up -d --force-recreate --no-deps web"
    wait_web_ready "$ip" 30 || true
  done
}

cmd_restart_app() {
  local target="${1:-all}"
  local nodes=("$NODE1" "$NODE2")
  [ "$target" != "all" ] && nodes=("$target")

  for ip in "${nodes[@]}"; do
    echo "==> 重启 ${ip} 上的 paragateway-api + paragateway-web（保留全部数据）..."
    if ! node_alive "$ip"; then
      echo "    [SKIP] ${ip} 当前不可达，跳过"
      continue
    fi
    rssh "$ip" "cd ${REMOTE_DIR} && sudo -n docker compose up -d --force-recreate --no-deps api web"
    wait_web_ready "$ip" 40 || true
  done
}

cmd_stop() {
  echo "══ 1/4 停止 .17 / .18 上的 Web / API / HAProxy ══"
  for ip in "$NODE1" "$NODE2"; do
    if node_alive "$ip"; then
      echo "  -> $ip"
      rssh "$ip" "cd ${REMOTE_DIR} && sudo -n docker compose stop web api haproxy"
    else
      echo "  -> $ip [不可达，跳过]"
    fi
  done

  echo "══ 2/4 停止 .17 / .18 上的 patroni-redis-sync 与 Redis ══"
  for ip in "$NODE1" "$NODE2"; do
    if node_alive "$ip"; then
      echo "  -> $ip"
      rssh "$ip" "sudo -n systemctl stop patroni-redis-sync 2>/dev/null || true; cd ${REMOTE_DIR} && sudo -n docker compose stop redis"
    fi
  done

  echo "══ 3/4 优雅停止 Patroni/PostgreSQL（先从库，后主库，等待干净 Checkpoint）══"
  local leader_ip="" replica_ips=()
  for ip in "$NODE1" "$NODE2"; do
    if node_alive "$ip"; then
      local code
      code=$(rssh "$ip" "curl -sS -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8008/master || true" 2>/dev/null || true)
      if [ "$code" = "200" ]; then
        leader_ip="$ip"
      else
        replica_ips+=("$ip")
      fi
    fi
  done
  if [ "${#replica_ips[@]}" -gt 0 ]; then
    for ip in "${replica_ips[@]}"; do
      echo "  -> 停止从库 Patroni ($ip)"
      rssh "$ip" "sudo -n docker stop -t 30 paragateway-patroni 2>/dev/null || true"
    done
  fi
  if [ -n "$leader_ip" ]; then
    echo "  -> 停止主库 Patroni ($leader_ip)"
    rssh "$leader_ip" "sudo -n docker stop -t 30 paragateway-patroni 2>/dev/null || true"
  fi

  echo "══ 4/4 停止三节点 ParaGateway 自建 etcd 容器（不动 K8s 2379，不删数据）══"
  for ip in "$NODE1" "$NODE2" "$ETCD3"; do
    local cname
    cname=$(etcd_name_for "$ip")
    if node_alive "$ip"; then
      echo "  -> $ip ($cname)"
      rssh "$ip" "sudo -n docker stop -t 15 ${cname} 2>/dev/null || true"
    fi
  done
  echo "✅ 全集群已安全停止（所有数据库、Redis、配置与密钥数据均完整保留）。"
}

cmd_start() {
  echo "══ 1/5 启动三节点 ParaGateway etcd 容器 (12379/12380) ══"
  for ip in "$NODE1" "$NODE2" "$ETCD3"; do
    local cname
    cname=$(etcd_name_for "$ip")
    if node_alive "$ip"; then
      echo "  -> $ip ($cname)"
      rssh "$ip" "sudo -n docker start ${cname}"
    else
      echo "  -> $ip [不可达，跳过]"
    fi
  done
  sleep 3

  echo "══ 2/5 启动 Patroni (PostgreSQL 18 HA) 并等待选主 ══"
  for ip in "$NODE1" "$NODE2"; do
    if node_alive "$ip"; then
      echo "  -> $ip (确保旧单机 paragateway-postgres 处于停止禁用态，启动 paragateway-patroni)"
      rssh "$ip" "sudo -n docker update --restart=no paragateway-postgres >/dev/null 2>&1 || true; sudo -n docker stop paragateway-postgres >/dev/null 2>&1 || true; sudo -n docker start paragateway-patroni"
    fi
  done

  local leader_ok=0
  for i in $(seq 1 60); do
    for ip in "$NODE1" "$NODE2"; do
      if node_alive "$ip"; then
        local c
        c=$(rssh "$ip" "curl -sS -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8008/master || true" 2>/dev/null || true)
        if [ "$c" = "200" ]; then
          echo "    [ OK ] Patroni 主库已就绪: ${ip}"
          leader_ok=1
          break 2
        fi
      fi
    done
    sleep 1
  done
  [ "$leader_ok" = "1" ] || echo "    [WARN] 60s 内未检测到 Patroni leader，请执行 status 排查"

  echo "══ 3/5 启动 Redis 与 patroni-redis-sync 主从同步守护 ══"
  for ip in "$NODE1" "$NODE2"; do
    if node_alive "$ip"; then
      echo "  -> $ip"
      rssh "$ip" "cd ${REMOTE_DIR} && sudo -n docker compose up -d redis && sudo -n systemctl start patroni-redis-sync"
    fi
  done
  sleep 3

  echo "══ 4/5 启动 HAProxy + API + Web + Keepalived（显式排除旧 postgres 服务）══"
  for ip in "$NODE1" "$NODE2"; do
    if node_alive "$ip"; then
      echo "  -> $ip"
      rssh "$ip" "cd ${REMOTE_DIR} && sudo -n docker compose up -d haproxy api web && sudo -n systemctl start keepalived"
    fi
  done

  echo "══ 5/5 验证节点与 VIP (${VIP}:${VIP_PORT}) 可用性 ══"
  for ip in "$NODE1" "$NODE2"; do
    node_alive "$ip" && wait_web_ready "$ip" 30 || true
  done
  for i in $(seq 1 20); do
    local vcode
    vcode=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 3 "http://${VIP}:${VIP_PORT}/api/system-settings/branding" 2>/dev/null || true)
    if [ "$vcode" = "200" ]; then
      echo "✅ 全集群启动完成，VIP 入口 http://${VIP}:${VIP_PORT} 验证通过 (HTTP 200)！"
      return 0
    fi
    sleep 1
  done
  echo "⚠️  VIP 入口暂未返回 200，请运行 /home/nd/ha-ctl.sh status 查看详情。"
}

case "${1:-status}" in
  status)       cmd_status ;;
  restart-web)  cmd_restart_web "${2:-all}" ;;
  restart-app)  cmd_restart_app "${2:-all}" ;;
  stop)         cmd_stop ;;
  start)        cmd_start ;;
  restart)      cmd_stop && echo "" && cmd_start ;;
  *)
    echo "用法: $0 {status|restart-web [ip]|restart-app [ip]|stop|start|restart}"
    exit 1
    ;;
esac
