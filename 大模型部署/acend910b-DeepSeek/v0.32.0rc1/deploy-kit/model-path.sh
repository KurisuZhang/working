#!/usr/bin/env bash
# FILE: model-path.sh —— MODEL_PATH 解析与诊断（被多个脚本 source）
#
# 背景：ModelScope/离线拷贝常出现两种目录形态：
#   /data/models/DeepSeek-V4.1-Flash-1017-w8a8
#   /data/models/DeepSeek-V4.1-Flash-1017-w8a8-12b85455a58c7df345c1abc43934624a76bac576
# 只要其中一种存在、而 cluster.env 写的是另一种，脚本以前会直接报“模型不可读”。
# 这里按“唯一候选”原则做双向兼容，并在自动纠正时打印 WARN，不静默换模型。
#
# 用法：
#   source ./model-path.sh
#   apply_model_path || exit 1     # 失败时已打印候选列表

normalize_path() {
  local p="$1"
  while [[ "$p" == */ && "$p" != "/" ]]; do p="${p%/}"; done
  printf '%s' "$p"
}

# 成功时输出解析后的绝对路径；失败返回非 0。
resolve_model_path() {
  local configured="${1:-}"
  [[ -n "$configured" ]] || return 1
  configured=$(normalize_path "$configured")

  if [[ -f "$configured/config.json" ]]; then
    printf '%s\n' "$configured"
    return 0
  fi

  local dir base stripped cand name suffix
  dir=$(dirname -- "$configured")
  base=$(basename -- "$configured")
  local -a candidates=()

  if [[ "$base" =~ ^(.+)-([0-9a-f]{7,40})$ ]]; then
    # (a) 配置里带哈希后缀，实际目录没带
    stripped="${dir}/${BASH_REMATCH[1]}"
    if [[ -f "$stripped/config.json" ]]; then
      candidates+=("$stripped")
    fi
  elif [[ -d "$dir" ]]; then
    # (b) 配置里没带，实际目录带哈希后缀
    for cand in "$dir/$base"-*; do
      [[ -d "$cand" && -f "$cand/config.json" ]] || continue
      name=$(basename -- "$cand")
      suffix="${name#"$base"-}"
      [[ "$suffix" =~ ^[0-9a-f]{7,40}$ ]] || continue
      candidates+=("$cand")
    done
  fi

  if (( ${#candidates[@]} == 1 )); then
    printf '%s\n' "${candidates[0]}"
    return 0
  fi
  return 1
}

# 打印同目录下含 config.json 的候选，供报错时给用户选择（最多 10 条）。
model_path_candidates() {
  local configured="${1:-}"
  configured=$(normalize_path "$configured")
  local dir
  dir=$(dirname -- "$configured")
  if [[ ! -d "$dir" ]]; then
    printf '  （目录不存在: %s）\n' "$dir" >&2
    return 0
  fi
  local shown=0 cand
  for cand in "$dir"/*/; do
    cand="${cand%/}"
    if [[ -f "$cand/config.json" ]]; then
      printf '  %s\n' "$cand" >&2
      shown=$((shown + 1))
      if (( shown >= 10 )); then
        printf '  ...（仅显示前 10 个）\n' >&2
        break
      fi
    fi
  done
  (( shown > 0 )) || printf '  （该目录下没有含 config.json 的子目录）\n' >&2
}

# 解析并导出 MODEL_PATH；失败时打印错误与候选，返回非 0。
apply_model_path() {
  local configured="${MODEL_PATH:-}"
  local resolved

  if [[ -z "$configured" ]]; then
    printf '[model-path] ERROR: cluster.env 未设置 MODEL_PATH\n' >&2
    return 1
  fi

  MODEL_PATH_CONFIGURED="$configured"
  export MODEL_PATH_CONFIGURED

  if resolved=$(resolve_model_path "$configured"); then
    if [[ "$resolved" != "$configured" ]]; then
      printf '[model-path] WARN: MODEL_PATH 配置的目录不存在，已自动解析\n' >&2
      printf '[model-path]       配置: %s\n' "$configured" >&2
      printf '[model-path]       实际: %s\n' "$resolved" >&2
      printf '[model-path]       建议把 cluster.env 的 MODEL_PATH 改成上面的实际路径\n' >&2
    fi
    MODEL_PATH="$resolved"
    export MODEL_PATH
    return 0
  fi

  printf '[model-path] ERROR: 模型不可读: %s/config.json\n' "$configured" >&2
  printf '[model-path] %s 下含 config.json 的候选:\n' "$(dirname -- "$configured")" >&2
  model_path_candidates "$configured"
  printf '[model-path] 处理：把 cluster.env 的 MODEL_PATH 改成上面某个真实路径（两台必须一致）\n' >&2
  return 1
}
