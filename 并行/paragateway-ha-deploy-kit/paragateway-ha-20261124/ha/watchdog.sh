#!/bin/bash
# ParaGateway 节点看门狗：保证「Web 可被 HAProxy 选中」当且仅当「本节点 API 健康」。
#
# 为什么需要它：
#   Web 容器没有 /health 端点，HAProxy 只能用 GET / 探活；而 Web 在 API 挂掉时仍返回 200，
#   HAProxy 就会把用户送到一个「页面能开、功能全报错」的节点。
#   本脚本在本机持续探测 API /health；API 不健康时停掉 Web（HAProxy 随即摘除本节点），
#   API 恢复后再把 Web 拉起来（HAProxy 自动加回）。
#
# 由 deploy.sh 安装为 systemd 服务 paragateway-watchdog.service。
#
# ── 竞态说明（重要）──
# API 启动需要十几秒到一分钟（首次要跑数据库迁移）。如果看门狗在这期间累计失败次数，
# 就会在「API 刚被部署/回切脚本启动、还没就绪」时把 Web 停掉——而部署脚本紧接着才启动 Web，
# 结果节点看似部署成功，却不在负载池里。
# 规避：
#   1. 只有「Web 正在运行、且 API 连续 FAIL_THRESHOLD 次不健康」才停 Web。
#      API 从未就绪（刚启动）时不动任何容器。
#   2. API 恢复后，再连续 OK_THRESHOLD 次确认才拉起 Web。
#   3. 每次动作前都重新读一次容器状态，不依赖上一轮的记忆。

set -u
DIR="${PARAGATEWAY_DIR:-/opt/paragateway-ha}"
API_URL="http://127.0.0.1:5000/health"
FAILS=0
OKS=0
STOPPED_BY_ME=0       # 1 = 当前 Web 是被本看门狗停掉的，恢复后由本看门狗负责拉起
FAIL_THRESHOLD=3     # 连续 3 次（约 30 秒）不健康才停 Web
OK_THRESHOLD=2       # 连续 2 次健康才拉起 Web

log() { printf '%s watchdog: %s\n' "$(date '+%F %T')" "$*"; }

# 开关：只有存在 $DIR/.watchdog-enabled 时才工作。
# 全新部署由 deploy.sh 创建；故障后重新回切的节点由 rejoin-as-standby.sh 在【复制确认之后】才创建。
# 没有这个标记的节点（例如刚修复、尚未回切的旧主库）上，看门狗只等待、不碰任何容器——
# 否则它可能在 API 恢复后把 Web 拉起来，让 HAProxy 把流量送到一个连着过期数据库的节点。
until [ -f "$DIR/.watchdog-enabled" ]; do
  log "未找到 $DIR/.watchdog-enabled，本节点尚未成为集群成员，看门狗待命中（每 10 秒检查）"
  sleep 10
done
enabled() { [ -f "$DIR/.watchdog-enabled" ]; }

api_healthy() {
  # /health 在 PostgreSQL 或 Redis 不可达时返回 503
  curl -fsS -m 5 "$API_URL" >/dev/null 2>&1
}

web_running() { [ "$(docker inspect -f '{{.State.Running}}' paragateway-web 2>/dev/null)" = "true" ]; }
web_exists()  { docker inspect paragateway-web >/dev/null 2>&1; }

IDLE=1
log "启动，监控 $API_URL（每 10 秒；连续 $FAIL_THRESHOLD 次不健康停 Web，连续 $OK_THRESHOLD 次健康拉起 Web）"
while true; do
  if ! enabled; then
    [ "$IDLE" = "1" ] || log "标记 $DIR/.watchdog-enabled 已被删除，看门狗转为待命"
    IDLE=1; FAILS=0; OKS=0
    sleep 10
    continue
  fi
  if [ "$IDLE" = "1" ]; then log "标记存在，看门狗开始工作"; IDLE=0; fi

  if api_healthy; then
    FAILS=0
    OKS=$((OKS + 1))
    # 只在「上一次是我把它停掉的」时候才负责拉起。
    # 不主动去启动一个不是自己停的 Web（例如部署脚本还没执行到启动 Web 那一步）。
    if [ "$STOPPED_BY_ME" = "1" ] && [ "$OKS" -ge "$OK_THRESHOLD" ]; then
      log "API 已恢复，重新启动 Web"
      if (cd "$DIR" && docker compose up -d web) >/dev/null 2>&1; then
        STOPPED_BY_ME=0
      else
        log "启动 Web 失败，稍后重试"
      fi
      OKS=0
    fi
  else
    OKS=0
    FAILS=$((FAILS + 1))
    if [ "$FAILS" -eq "$FAIL_THRESHOLD" ]; then
      # 只停「本来正在服务」的 Web。Web 不存在或没在运行时不动——
      # 那多半是部署/回切脚本正在启动过程中，不是故障。
      if web_running; then
        log "API 连续 $FAILS 次不健康，停止 Web 以便 HAProxy 摘除本节点"
        docker stop paragateway-web >/dev/null 2>&1 && STOPPED_BY_ME=1
      else
        log "API 不健康（$FAILS 次），但 Web 未在运行，不做处理"
      fi
    elif [ "$FAILS" -gt "$FAIL_THRESHOLD" ] && web_running; then
      # 兜底：停掉之后 Web 又被别的途径拉起来了
      docker stop paragateway-web >/dev/null 2>&1 && STOPPED_BY_ME=1
    fi
  fi
  sleep 10
done
