#!/bin/bash
# ============================================================================
# GLM-5.3 离线 KV + Mooncake —— 一键启动
#
#   用法（容器内，或宿主机 bash 本脚本）：
#       bash start_all.sh              # 全流程起（mooncake -> 灌KV -> decoder）
#       bash start_all.sh --check      # 只查状态
#       bash start_all.sh --skip-load  # 跳过灌 KV（数据已在 store 里时）
#
#   前置：已跑过 install.sh 装好 mooncake + xpyd
# ============================================================================
set -uo pipefail

export EXPORT_DIR="${EXPORT_DIR:-/data/ningde/cache_code/d_decouple_export/kv_cache}"
export PORT="${PORT:-26300}"
CFG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MODE=run
for a in "$@"; do
  case "$a" in
    --check) MODE=check ;;
    --skip-load) SKIP_LOAD=1 ;;
  esac
done

say()  { echo -e "\n\033[1m=== $* ===\033[0m"; }
ok()   { echo "  ✅ $*"; }
bad()  { echo "  ❌ $*" >&2; }

health() { curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" 2>/dev/null; }
keys()   { curl -s -m 3 http://127.0.0.1:9003/metrics 2>/dev/null | awk '/^master_key_count/{print $2}'; }

state() {
  say "状态"
  # 注意：mooncake_http_metadata_server 名字超过 15 字符，pgrep 必须用 -f 匹配完整命令行
  echo "  mooncake master  : $(pgrep -f mooncake_master 2>/dev/null | wc -l) 个进程"
  echo "  metadata server  : $(pgrep -f mooncake_http_metadata 2>/dev/null | wc -l) 个进程"
  echo "  loader(常驻)     : $(pgrep -f load_keepalive 2>/dev/null | wc -l) 个进程"
  echo "  master_key_count : $(keys)"
  echo "  decoder health   : $(health)"
  echo "  GPU 进程数       : $(ps aux | grep -cE '[v]llm serve|[V]LLM::')"
}

if [ "$MODE" = check ]; then state; exit 0; fi

# ---------------------------------------------------------------- 1. mooncake
say "[1/3] 启动 mooncake 服务"
if [ "$(pgrep -f mooncake_master 2>/dev/null | wc -l)" -gt 0 ] && \
   [ "$(pgrep -f mooncake_http_metadata 2>/dev/null | wc -l)" -gt 0 ]; then
  ok "已在运行"
else
  bash "$CFG_DIR/start_mkc.sh"
fi

# ---------------------------------------------------------------- 2. 灌 KV
if [ -z "${SKIP_LOAD:-}" ]; then
  say "[2/3] 灌 KV 进 mooncake（进程常驻）"
  if [ "$(pgrep -f load_keepalive 2>/dev/null | wc -l)" -gt 0 ]; then
    ok "loader 已在运行"
  else
    mkdir -p /root/mkc
    if [ ! -d "$EXPORT_DIR" ]; then
      bad "导出目录不存在: $EXPORT_DIR"
      exit 1
    fi
    setsid python3 -u "$CFG_DIR/load_keepalive.py" "$EXPORT_DIR" 32 --keep-alive \
      > /root/mkc/load.log 2>&1 < /dev/null &
    sleep 20
    grep -aE '^\[loader\]' /root/mkc/load.log | tail -3 | sed 's/^/  /'
  fi
  echo "  master_key_count : $(keys)"
fi

# ---------------------------------------------------------------- 3. decoder
say "[3/3] 启动 decoder"
if [ "$(health)" = "200" ]; then
  ok "decoder 已在运行（health=200）"
else
  bash "$CFG_DIR/start_decoder.sh"
  echo "  等待加载（约 6-7 分钟）..."
  for i in $(seq 1 60); do
    if [ "$(health)" = "200" ]; then
      ok "decoder 就绪（$((i*15))s）"
      break
    fi
    sleep 15
  done
  [ "$(health)" = "200" ] || bad "超时未就绪，查 /root/pd/decoder_mooncake.log"
fi

state
say "验证命中（关键：看日志，不看 cached_tokens）"
echo "  grep -a 'LMCache hit' /root/pd/decoder_mooncake.log | tail -3"
echo "  curl -s http://127.0.0.1:9003/metrics | grep master_exist_key_requests_total"
