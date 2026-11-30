#!/usr/bin/env bash
# FILE: serve-bg.sh —— 容器内后台入口（由宿主 start-engine.sh 通过 docker exec -d 调用）
# 作用：将 serve.sh 的 stdout+stderr 经管道交给 logsplit.py 按天落盘，并维护 current.log 软链。
set -uo pipefail

ENV_FILE="${ENV_FILE:-/deploy/cluster.env}"
source "$ENV_FILE"

LOG_ROOT=/root/logs
PREFIX="serve-node${NODE_RANK}"
mkdir -p "$LOG_ROOT"

LOG_TZ="${LOG_TZ:-Asia/Shanghai}"
LOG_UTC_OFFSET="${LOG_UTC_OFFSET:-8}"
LOG_KEEP_DAYS="${LOG_KEEP_DAYS:-14}"
export TZ="$LOG_TZ"
export ENV_FILE PREFIX LOG_KEEP_DAYS LOG_TZ LOG_UTC_OFFSET

exec bash -c 'set -o pipefail; bash /deploy/serve.sh 2>&1 | python3 /deploy/logsplit.py --dir /root/logs --prefix "$PREFIX" --keep-days "$LOG_KEEP_DAYS" --tz "$LOG_TZ" --utc-offset "$LOG_UTC_OFFSET"'
