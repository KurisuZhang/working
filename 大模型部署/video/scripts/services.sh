#!/usr/bin/env bash
set -euo pipefail
KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VIDEO_ROOT="${VIDEO_ROOT:-/data/video-ai}"
action="${1:-help}"
case "$action" in
  render|install)
    unit_file="$(mktemp)"
    trap 'rm -f "$unit_file"' EXIT
    python3 - "$VIDEO_ROOT" "$KIT_DIR" "$(id -un)" > "$unit_file" <<'PY'
import json, sys
from pathlib import Path
root, kit, user = sys.argv[1:]
for value in (root, kit, user):
    if any(c in value for c in ('\n', '\r', '%', '$')):
        raise SystemExit('服务路径或用户名包含不支持的字符')
q = lambda value: json.dumps(value, ensure_ascii=False)
print('[Unit]\nDescription=ComfyUI H3 GPU %i\nAfter=network.target\n\n[Service]\nType=simple')
print('User=' + user)
print('WorkingDirectory=' + q(str(Path(root)/'ComfyUI')))
print('Environment=PYTHONUNBUFFERED=1')
print('ExecStart=' + ' '.join(q(x) for x in (
    str(Path(root)/'miniforge3/envs/video-h3/bin/python'), str(Path(kit)/'videoai.py'),
    '--root', root, 'run', '--gpu')) + ' %i --offline')
print('Restart=on-failure\nRestartSec=10\nTimeoutStopSec=90\nUMask=0077\n\n[Install]\nWantedBy=multi-user.target')
PY
    if [[ "$action" == render ]]; then
      cat "$unit_file"
    else
      [[ "$(uname -s)" == Linux ]] || { echo '仅在 Linux 安装服务。' >&2; exit 1; }
      sudo install -m 0644 "$unit_file" /etc/systemd/system/video-ai@.service
      sudo systemctl daemon-reload
      echo '已安装服务模板，未启动、未设置开机启动。先执行：bash scripts/services.sh start 0'
    fi
    ;;
  start|stop|restart|status|enable|disable|logs)
    gpu="${2:-}"
    [[ "$gpu" =~ ^[0-7]$ ]] || { echo '请指定一个 GPU 编号：0—7。' >&2; exit 1; }
    if [[ "$action" == logs ]]; then
      sudo journalctl -u "video-ai@$gpu.service" -n 100 --no-pager
    else
      sudo systemctl "$action" "video-ai@$gpu.service"
    fi
    ;;
  *)
    echo '用法：bash scripts/services.sh render|install'
    echo '用法：bash scripts/services.sh start|stop|restart|status|enable|disable|logs GPU编号'
    echo '首次仅启动 GPU 0；验证后按 1→2→4→8 实例逐级增加。'
    ;;
esac
