#!/usr/bin/env bash
# FILE: preflight.sh —— 部署前只读体检（不改任何网络/驱动/权重配置）
# 用法：
#   bash preflight.sh                      # 本机体检
#   PEER_NPU_IP=192.168.200.21 bash preflight.sh   # 额外做一张卡的跨机 NPU 连通性探测
# 退出码：0 = 无 FAIL；1 = 存在 FAIL（必须处理后再部署）
set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1090
source "${CLUSTER_ENV:-$SCRIPT_DIR/cluster.env}"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/model-path.sh"

PASS=0 WARN=0 FAIL=0
ok()   { printf '[PASS] %s\n' "$*"; PASS=$((PASS + 1)); }
warn() { printf '[WARN] %s\n' "$*"; WARN=$((WARN + 1)); }
bad()  { printf '[FAIL] %s\n' "$*"; FAIL=$((FAIL + 1)); }
section() { printf '\n===== %s =====\n' "$*"; }

section "0. 配置摘要"
printf 'NODE_RANK=%s NODE0_IP=%s LOCAL_IP=%s NIC_NAME=%s\n' \
  "$NODE_RANK" "$NODE0_IP" "$LOCAL_IP" "$NIC_NAME"
printf 'IMAGE=%s\nMODEL_PATH=%s\nTOPOLOGY=%s DSPARK=%s SPEC_TOKENS=%s MAX_MODEL_LEN=%s MAX_NUM_SEQS=%s\n' \
  "$IMAGE" "$MODEL_PATH" "$TOPOLOGY" "$ENABLE_DSPARK" "$SPEC_NUM_TOKENS" "$MAX_MODEL_LEN" "$MAX_NUM_SEQS"
# 目录名与 revision 解耦：解析带/不带哈希后缀的两种命名，纠正时给出 WARN。
if apply_model_path; then
  printf 'MODEL_PATH(解析后)=%s\n' "$MODEL_PATH"
else
  bad "MODEL_PATH 无法解析（见上方候选；按提示修改 cluster.env 后重跑）"
fi
[[ "$ENABLE_DSPARK" == 1 ]] && ok "DSpark 已开启（num_speculative_tokens=${SPEC_NUM_TOKENS}）" \
                            || warn "DSpark 未开启；本方案要求开启"
[[ "$TOPOLOGY" == switch ]] && ok "组网模式 switch（RoCE 交换机，MC2 可用，不需要 ALLGATHER 补丁）" \
                            || warn "组网模式 b2b（背靠背）：必须打 ALLGATHER 补丁，且 HCCL_INTRA_ROCE_ENABLE=0"

section "1. 主机与系统"
arch=$(uname -m)
[[ "$arch" == aarch64 ]] && ok "CPU 架构 $arch" || warn "CPU 架构 ${arch}（A2 服务器应为 aarch64）"
printf 'OS: %s\n' "$(grep -m1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '"')"
printf 'CPU 核数: %s\n' "$(nproc 2>/dev/null || echo '?')"
mem_total_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null); mem_total_kib=${mem_total_kib:-0}
mem_avail_kib=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null); mem_avail_kib=${mem_avail_kib:-0}
mem_total_gib=$(( mem_total_kib / 1024 / 1024 ))
mem_avail_gib=$(( mem_avail_kib / 1024 / 1024 ))
printf '内存: 总 %s GiB / 可用 %s GiB\n' "$mem_total_gib" "$mem_avail_gib"
(( mem_avail_gib >= 600 )) && ok "可用内存 >= 600 GiB" || bad "可用内存 ${mem_avail_gib} GiB < 600 GiB（权重加载 + Engram 宿主表）"

section "2. NPU 设备与驱动"
ndev=$(ls -1 /dev/davinci[0-9] 2>/dev/null | wc -l | tr -d ' ')
[[ "$ndev" == 8 ]] && ok "识别到 8 个 davinci 设备节点" || bad "davinci 设备数 = ${ndev}，期望 8"
if command -v npu-smi >/dev/null 2>&1; then
  npu_ok=$(npu-smi info 2>/dev/null | grep -c 'OK')
  (( npu_ok >= 8 )) && ok "npu-smi 显示 ${npu_ok} 个 OK 设备" || warn "npu-smi OK 计数 = ${npu_ok}，请人工确认"
else
  bad "找不到 npu-smi"
fi
ver_info=/usr/local/Ascend/driver/version.info
if [[ -r "$ver_info" ]]; then
  ver=$(grep -m1 -i '^Version=' "$ver_info" | cut -d= -f2)
  printf '驱动版本: %s\n' "${ver:-未知}"
  [[ "$ver" == 26.1.1* ]] && ok "驱动 26.1.1（与 v0.32.0rc1 的 HDK 要求一致）" \
                          || warn "驱动 ${ver:-未知} 与 HDK 26.1.1 不一致，先确认兼容性"
else
  bad "读不到 $ver_info"
fi

section "3. 磁盘与共享内存"
df -h /data 2>/dev/null | sed -n '1,2p'
data_kib=$(df -Pk /data 2>/dev/null | awk 'NR==2 {print $4}'); data_kib=${data_kib:-0}
avail_data_gib=$(( data_kib / 1024 / 1024 ))
(( avail_data_gib >= 250 )) && ok "/data 可用 ${avail_data_gib} GiB" || bad "/data 可用 ${avail_data_gib} GiB，日志与结果空间不足"
if ! df -h /dev/shm; then
  bad "无法读取宿主 /dev/shm 的用量"
fi
docker_root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo '')
if [[ -n "$docker_root" ]]; then
  printf 'DockerRootDir: %s\n' "$docker_root"
  df -h "$docker_root" 2>/dev/null | sed -n '1,2p'
else
  warn "docker info 不可用（是否以 root 执行？）"
fi

section "4. 固定 revision 权重完整性"
if python3 "$SCRIPT_DIR/verify-weights.py" "$MODEL_PATH" "${W8A8_REV:-}"; then
  ok "固定 revision 的模型文件通过校验"
else
  bad "权重校验失败；按手册 5.3 修复后复查"
fi

section "5. 镜像"
if docker image inspect "$IMAGE" >/dev/null 2>&1; then
  img_info=$(docker image inspect "$IMAGE" --format '{{.Architecture}} {{json .RepoDigests}}' 2>/dev/null)
  printf '%s\n' "$img_info"
  [[ "$img_info" == aarch64* ]] && ok "镜像架构 aarch64" || warn "镜像架构不是 aarch64"
else
  bad "本机没有镜像 ${IMAGE}（docker pull 后重跑）"
fi

section "6. 业务网"
case "$NODE_RANK" in
  0) expected_local=$NODE0_IP; peer_ip=${NODE1_IP:-} ;;
  1) expected_local=${NODE1_IP:-}; peer_ip=$NODE0_IP ;;
  *) expected_local=""; peer_ip="" ;;
esac
if [[ -z "$peer_ip" || "$peer_ip" == "$LOCAL_IP" || "$LOCAL_IP" != "$expected_local" ]]; then
  bad "请核对 NODE_RANK、LOCAL_IP 和两个不同的节点地址 NODE0_IP/NODE1_IP"
else
  if ip -o -4 address show dev "$NIC_NAME" | awk -v ip="$LOCAL_IP" '
    $3 == "inet" {split($4, addr, "/"); if (addr[1] == ip) found=1} END {exit !found}'; then
    ok "本机 $LOCAL_IP 已配置在 $NIC_NAME"
  else
    bad "$NIC_NAME 上没有本机地址 $LOCAL_IP"
  fi
  if route=$(ip -4 route get "$peer_ip" from "$LOCAL_IP") && awk -v dev="$NIC_NAME" '
    {for (i=1; i<NF; i++) if ($i == "dev" && $(i+1) == dev) found=1} END {exit !found}' <<< "$route"; then
    ok "$LOCAL_IP → $peer_ip 使用 $NIC_NAME"
  else
    bad "到对端 $peer_ip 的路由未落在 ${NIC_NAME}：${route:-无路由}"
  fi
  if ping -I "$LOCAL_IP" -c 2 -W 2 "$peer_ip" >/dev/null 2>&1; then
    ok "$LOCAL_IP → $peer_ip 可达"
  else
    bad "从 $LOCAL_IP ping 对端 $peer_ip 失败"
  fi
fi
if (( NODE_RANK == 0 )); then
  if command -v ss >/dev/null 2>&1; then
    for port in 7000 13399; do
      if ss -lntp 2>/dev/null | grep -qE ":${port}[[:space:]]"; then
        bad "端口 ${port} 已被占用"
      else
        ok "端口 ${port} 空闲"
      fi
    done
  elif command -v netstat >/dev/null 2>&1; then
    for port in 7000 13399; do
      if netstat -an 2>/dev/null | grep -qE "[.:]${port}[[:space:]].*LISTEN"; then
        bad "端口 ${port} 已被占用"
      else
        ok "端口 ${port} 空闲"
      fi
    done
  else
    warn "没有 ss/netstat，跳过 7000/13399 端口检查（请手工确认）"
  fi
fi

section "7. NPU RoCE 网络"
HCCN=${HCCN:-/usr/local/Ascend/driver/tools/hccn_tool}
if [[ ! -x "$HCCN" ]]; then
  bad "找不到 $HCCN"
else
  declare -a NPU_IPS=()
  for i in 0 1 2 3 4 5 6 7; do
    ip=$("$HCCN" -i "$i" -ip -g 2>/dev/null | awk -F: '/^(ipaddr|ip):/ {gsub(/ /,"",$2); print $2; exit}')
    NPU_IPS[$i]="${ip:-}"
    [[ -n "${ip:-}" ]] && ok "NPU $i 地址 ${ip}" || bad "NPU $i 读不到 IP"
    link=$("$HCCN" -i "$i" -link -g 2>/dev/null)
    printf '%s' "$link" | grep -q 'link status: UP' \
      && ok "NPU $i link UP" || bad "NPU $i link 非 UP: $(printf '%s' "$link" | tr '\n' ' ')"
    health=$("$HCCN" -i "$i" -net_health -g 2>/dev/null)
    printf '%s' "$health" | grep -qi 'Success' \
      && ok "NPU $i net_health Success" || warn "NPU $i net_health 非 Success: $(printf '%s' "$health" | tr '\n' ' ')"
  done

  # 节点内可达性：HCCL_INTRA_ROCE_ENABLE=1 的前提（8 个口经交换机互达）
  if [[ -n "${NPU_IPS[0]:-}" && -n "${NPU_IPS[1]:-}" ]]; then
    "$HCCN" -i 0 -netdetect -s address "${NPU_IPS[1]}" >/dev/null 2>&1 || true
    out=$("$HCCN" -i 0 -ping -g address "${NPU_IPS[1]}" 2>&1)
    if printf '%s' "$out" | grep -qi 'success'; then
      ok "节点内 NPU0 → ${NPU_IPS[1]} 可达（支持 HCCL_INTRA_ROCE_ENABLE=1）"
    else
      bad "节点内 NPU0 → ${NPU_IPS[1]} 不可达；应改 TOPOLOGY=b2b 并打补丁，或先修交换机接线"
    fi
  fi

  # 跨机可达性（可选，需要给出对端某张卡的 NPU IP）
  if [[ -n "${PEER_NPU_IP:-}" ]]; then
    "$HCCN" -i 0 -netdetect -s address "$PEER_NPU_IP" >/dev/null 2>&1 || true
    out=$("$HCCN" -i 0 -ping -g address "$PEER_NPU_IP" 2>&1)
    printf '%s' "$out" | grep -qi 'success' \
      && ok "跨机 NPU0 → $PEER_NPU_IP 可达" || bad "跨机 NPU0 → $PEER_NPU_IP 不可达"
  else
    warn "未提供 PEER_NPU_IP，跳过跨机 NPU 探测（建议补上）"
  fi
fi

section "8. 汇总"
printf 'PASS=%d WARN=%d FAIL=%d\n' "$PASS" "$WARN" "$FAIL"
if (( FAIL > 0 )); then
  echo "存在 FAIL 项：先处理再部署。"
  exit 1
fi
echo "无 FAIL 项，可以进入部署（WARN 项请人工确认）。"
exit 0
