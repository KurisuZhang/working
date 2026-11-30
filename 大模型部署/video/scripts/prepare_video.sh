#!/usr/bin/env bash
set -euo pipefail
if [[ $# -lt 2 || $# -gt 3 ]]; then
  echo '用法：bash scripts/prepare_video.sh 原视频 输出guide.mp4 [输出原声.wav]' >&2
  echo '规范为 24fps、124 帧；短片补尾帧；指定 WAV 时原声按 124/24 秒裁剪或补静音。' >&2
  exit 1
fi
command -v ffmpeg >/dev/null || { echo '缺少 ffmpeg。Ubuntu 安装：sudo apt-get install ffmpeg' >&2; exit 1; }
command -v ffprobe >/dev/null || { echo '缺少 ffprobe。' >&2; exit 1; }
[[ -f "$1" ]] || { echo '输入文件不存在。' >&2; exit 1; }
[[ ! -e "$2" ]] || { echo '输出视频已存在，拒绝覆盖。' >&2; exit 1; }
if [[ $# -eq 3 && -e "$3" ]]; then echo '输出音频已存在，拒绝覆盖。' >&2; exit 1; fi
mkdir -p "$(dirname "$2")"
ffmpeg -hide_banner -loglevel error -n -i "$1" \
  -vf 'fps=24,tpad=stop_mode=clone:stop_duration=6,trim=end_frame=124,setpts=PTS-STARTPTS' \
  -frames:v 124 -an -c:v libx264 -crf 18 -pix_fmt yuv420p "$2"
ffprobe -v error -select_streams v:0 -count_frames \
  -show_entries stream=r_frame_rate,nb_read_frames -of json "$2" |
  python3 -c 'import json,sys; s=json.load(sys.stdin)["streams"][0]; assert s["r_frame_rate"]=="24/1" and int(s["nb_read_frames"])==124,s; print("视频校验通过：24fps，124帧")'
if [[ $# -eq 3 ]]; then
  mkdir -p "$(dirname "$3")"
  audio="$(ffprobe -v error -select_streams a:0 -show_entries stream=index -of csv=p=0 "$1")"
  if [[ -n "$audio" ]]; then
    ffmpeg -hide_banner -loglevel error -n -i "$1" -map 0:a:0 \
      -af 'apad,atrim=duration=5.166666666666667,asetpts=PTS-STARTPTS' -c:a pcm_s16le "$3"
  else
    ffmpeg -hide_banner -loglevel error -n -f lavfi -i anullsrc=r=48000:cl=stereo \
      -t 5.166666666666667 -c:a pcm_s16le "$3"
    echo '源视频没有音轨，已生成等长静音。'
  fi
fi
