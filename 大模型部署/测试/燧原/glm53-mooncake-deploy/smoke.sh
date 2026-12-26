#!/bin/bash
# ============================================================================
# mooncake 单机独立冒烟 —— 不加载模型、不占 GPU，约 30 秒
#
#   bash smoke.sh
#   EXPORT_DIR=/path/to/kv_cache bash smoke.sh
#   SEG_GB=1 CONC=3 bash smoke.sh        # 调内存段大小 / 并发数
#
# 覆盖：
#   1. master/metadata 服务在跑
#   2. store 里有 key、loader 常驻
#   3. setup + is_exist          客户端能否初始化（-600 就是这项挂）
#   4. 跨进程 get 字节一致
#   5. batch_get_into 内容一致    ★ LMCache 实际走的路径
#   6. 并发 batch_get_into
#
# 退出码：0=全部通过，1=有失败
# ============================================================================
set -uo pipefail

export EXPORT_DIR="${EXPORT_DIR:-/data/ningde/cache_code/d_decouple_export/kv_cache}"
export META="${META:-http://127.0.0.1:58180/metadata}"
export MASTER="${MASTER:-127.0.0.1:50151}"
export SEG_GB="${SEG_GB:-1}"
export BUF_GB="${BUF_GB:-1}"
export CONC="${CONC:-0}"          # 并发数，默认 0=关闭（见 smoke_mooncake.py 注释）

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$SELF_DIR/smoke_mooncake.py"

echo "=== mooncake 单机冒烟 ==="
echo "  导出目录 : $EXPORT_DIR"
echo "  metadata : $META"
echo "  master   : $MASTER"
echo

bad=0

# ---- 服务检查 ----
for svc in mooncake_master mooncake_http_metadata; do
  if pgrep -f "$svc" >/dev/null 2>&1; then
    echo "  PASS  服务在运行: $svc"
  else
    echo "  FAIL  服务未运行: $svc  → 先跑 start_mkc.sh"
    bad=1
  fi
done

# ---- key 数 ----
kc=$(curl -s -m 3 http://127.0.0.1:9003/metrics 2>/dev/null | awk '/^master_key_count/{print $2}')
echo "  info  master_key_count = ${kc:-N/A}"
if [ "${kc:-0}" -gt 0 ] 2>/dev/null; then
  echo "  PASS  store 内有 key（$kc）"
else
  echo "  FAIL  store 内无 key  → loader 未运行或已退出"
  bad=1
fi

# ---- loader 常驻 ----
if pgrep -f load_keepalive >/dev/null 2>&1; then
  echo "  PASS  loader 常驻中"
else
  echo "  FAIL  loader 未常驻（mooncake 数据会随进程退出消失）"
  bad=1
fi

echo
echo "--- 存储链路验证 ---"
if [ -f "$PY" ]; then
  python3 "$PY"
  rc=$?
else
  echo "  FAIL  缺少 $PY"
  rc=1
fi

echo
if [ "$bad" -eq 0 ] && [ "$rc" -eq 0 ]; then
  echo "=== 结果: 全部通过 ==="
  exit 0
else
  echo "=== 结果: 有失败项（见上）==="
  exit 1
fi
