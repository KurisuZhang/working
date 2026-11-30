#!/usr/bin/env bash
# FILE: serve-bg.sh —— 容器内后台入口（由宿主 start-engine.sh 用 docker exec -d 调用）
# 作用：把 serve.sh 的 stdout+stderr 交给 logsplit.py，按天写文件，一个进程只占一个 exec。
set -uo pipefail

source "${CLUSTER_ENV:-/deploy/cluster.env}"

LOG_ROOT=/root/logs                       # 容器内挂载点（宿主 = LOG_DIR）
PREFIX="serve-node${NODE_RANK}"
mkdir -p "$LOG_ROOT"
# TZ 影响引擎日志的时间戳；LOG_UTC_OFFSET 保证镜像缺少 tzdata 时日志文件名仍按本地日期。
export TZ="${LOG_TZ:-Asia/Shanghai}"
LOG_UTC_OFFSET="${LOG_UTC_OFFSET:-8}"
export PREFIX LOG_KEEP_DAYS LOG_TZ LOG_UTC_OFFSET

# 用环境变量传参，避免多层引号把日期/路径拼错。
exec bash -c 'set -o pipefail; bash /deploy/serve.sh 2>&1 | python3 /deploy/logsplit.py --dir /root/logs --prefix "$PREFIX" --keep-days "$LOG_KEEP_DAYS" --tz "$LOG_TZ" --utc-offset "$LOG_UTC_OFFSET"'
