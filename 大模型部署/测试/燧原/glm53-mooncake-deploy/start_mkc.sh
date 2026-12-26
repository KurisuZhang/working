#!/bin/bash
# 启动 mooncake master + http metadata server（独立会话，脱离调用者生命周期）
set -uo pipefail
mkdir -p /root/mkc
cd /root/mkc

pkill -9 -f mooncake_master 2>/dev/null || true
pkill -9 -f mooncake_http_metadata 2>/dev/null || true
sleep 1

setsid mooncake_master --rpc_port=50151 > /root/mkc/master.log 2>&1 < /dev/null &
setsid mooncake_http_metadata_server --host 127.0.0.1 --port 58180 > /root/mkc/meta.log 2>&1 < /dev/null &

sleep 6
echo "--- listening ---"
ss -ltn 2>/dev/null | grep -E '50151|58180' || echo "  none"
echo "--- master ---"
grep -aE 'Master service started|Serving' /root/mkc/master.log 2>/dev/null | head -2 | cut -c1-120
echo "--- meta ---"
tail -1 /root/mkc/meta.log 2>/dev/null
