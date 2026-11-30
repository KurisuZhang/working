#!/usr/bin/env bash
set -euo pipefail
[[ $# -eq 3 ]] || { echo '用法：bash scripts/mux_audio.sh 生成视频.mp4 对齐原声.wav 最终视频.mp4' >&2; exit 1; }
[[ ! -e "$3" ]] || { echo '输出已存在，拒绝覆盖。' >&2; exit 1; }
duration="$(ffprobe -v error -select_streams v:0 -show_entries stream=duration -of default=noprint_wrappers=1:nokey=1 "$1")"
python3 -c 'import sys; d=float(sys.argv[1]); assert 0<d<86400' "$duration"
mkdir -p "$(dirname "$3")"
ffmpeg -hide_banner -loglevel error -n -i "$1" -i "$2" \
  -filter_complex "[1:a:0]apad,atrim=duration=$duration,asetpts=PTS-STARTPTS[original]" \
  -map 0:v:0 -map '[original]' -c:v copy -c:a aac -b:a 192k -t "$duration" "$3"
echo '已保留生成画面并使用对齐的原声；没有使用 -shortest 隐藏时长错误。'
