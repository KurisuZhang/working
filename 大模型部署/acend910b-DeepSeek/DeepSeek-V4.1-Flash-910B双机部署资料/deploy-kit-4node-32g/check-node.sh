#!/usr/bin/env bash
# 4 台 910B4 32GB 宿主机只读预检脚本（不修改模型、不改动容器、不占用 NPU）。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"

PASS=0
WARN=0
FAIL=0

ok()   { echo "[PASS] $*"; PASS=$((PASS + 1)); }
warn() { echo "[WARN] $*"; WARN=$((WARN + 1)); }
fail() { echo "[FAIL] $*"; FAIL=$((FAIL + 1)); }

echo "=== 1. 部署文件与配置语法检查 ==="
if [[ ! -f "$ENV_FILE" ]]; then
  fail "未找到 ${ENV_FILE}，请先复制对应节点的 cluster.node<0..3>.env 为 cluster.env"
  exit 1
fi

for f in "$ENV_FILE" "$SCRIPT_DIR/create-container.sh" "$SCRIPT_DIR/serve.sh"; do
  if [[ -f "$f" ]] && bash -n "$f"; then
    ok "语法检查通过: $f"
  else
    fail "缺失或语法错误: $f"
  fi
done

perm="$(stat -c '%a' "$ENV_FILE" 2>/dev/null || stat -f '%Lp' "$ENV_FILE" 2>/dev/null || echo unknown)"
if [[ "$perm" == "600" ]]; then
  ok "cluster.env 权限为 600"
else
  warn "cluster.env 当前权限为 ${perm}，建议执行 chmod 600 ${ENV_FILE}"
fi

source "$ENV_FILE"

if [[ "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  ok "NODE_RANK=$NODE_RANK (LOCAL_IP=$LOCAL_IP, NODE0_IP=$NODE0_IP, NIC_NAME=$NIC_NAME)"
else
  fail "NODE_RANK 非法: ${NODE_RANK:-<空>}（必须为 0..3）"
fi

if [[ -n "${VLLM_API_KEY:-}" && "$VLLM_API_KEY" != *"请替换"* && "$VLLM_API_KEY" != *"<"* ]]; then
  ok "VLLM_API_KEY 已配置（长度 ${#VLLM_API_KEY}）"
else
  fail "VLLM_API_KEY 未配置或仍为占位值"
fi

echo
echo "=== 2. 宿主机硬件、内存与磁盘信息 ==="
echo "Host: $(hostname) | Arch: $(uname -m) | CPUs: $(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo unknown)"
[[ -f /etc/os-release ]] && grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release || true
free -h 2>/dev/null || true
df -h /dev/shm "${MODEL_ROOT:-/data/models}" "${LOG_DIR:-/data/dsv41/logs}" 2>/dev/null || true
if command -v docker >/dev/null 2>&1; then
  docker_root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
  if [[ -n "$docker_root" ]]; then
    ok "DockerRootDir=$docker_root"
    df -h "$docker_root" 2>/dev/null || true
  else
    warn "无法查询 DockerRootDir（请确认 docker 服务状态与权限）"
  fi
  if docker image inspect "$IMAGE" >/dev/null 2>&1; then
    digest="$(docker image inspect "$IMAGE" --format '{{.Architecture}} {{json .RepoDigests}}' 2>/dev/null || true)"
    ok "目标镜像已存在: $IMAGE ($digest)"
  else
    warn "目标镜像尚未拉取: $IMAGE"
  fi
else
  fail "未找到 docker 命令"
fi

echo
echo "=== 3. 业务网与四机全互联路由检查 ==="
if command -v ip >/dev/null 2>&1; then
  if ip -4 -o addr show dev "$NIC_NAME" 2>/dev/null | grep -Fq " ${LOCAL_IP}/"; then
    ok "本机网卡 $NIC_NAME 已绑定 $LOCAL_IP"
  else
    fail "本机网卡 ${NIC_NAME} 未发现地址 ${LOCAL_IP}，请运行 ip -br address 核对实际网卡名"
  fi

  for peer in ${CLUSTER_IPS:-10.157.64.19 10.157.64.20 10.157.64.21 10.157.64.22}; do
    [[ "$peer" == "$LOCAL_IP" ]] && continue
    route_out="$(ip route get "$peer" 2>/dev/null | head -n 1 || true)"
    if [[ "$route_out" == *"dev $NIC_NAME"* && "$route_out" == *"src $LOCAL_IP"* ]]; then
      ok "路由到 $peer 正常: $route_out"
    else
      fail "路由到 $peer 未命中 dev $NIC_NAME src $LOCAL_IP: ${route_out:-<无输出>}"
    fi
    if ping -c 2 -W 2 "$peer" >/dev/null 2>&1; then
      ok "业务网 ping $peer 通"
    else
      fail "业务网 ping $peer 不通"
    fi
  done
else
  warn "未找到 ip 命令（非 Linux 宿主机？）"
fi

echo
echo "=== 4. 昇腾驱动、8×NPU 与 RoCE 链路检查 ==="
if [[ -f /usr/local/Ascend/driver/version.info ]]; then
  echo "--- /usr/local/Ascend/driver/version.info ---"
  cat /usr/local/Ascend/driver/version.info
  ok "已读取宿主机 Ascend 驱动版本（请核对与 v0.32.0rc1 / CANN 9.2.1 兼容性）"
else
  fail "未找到 /usr/local/Ascend/driver/version.info"
fi

if command -v npu-smi >/dev/null 2>&1; then
  npu-smi info || warn "npu-smi info 执行异常"
else
  fail "未找到 npu-smi 命令"
fi

HCCN=/usr/local/Ascend/driver/tools/hccn_tool
if [[ -x "$HCCN" ]]; then
  up_count=0
  for dev in 0 1 2 3 4 5 6 7; do
    ip_line="$("$HCCN" -i "$dev" -ip -g 2>/dev/null | tr '\n' ' ' || true)"
    link_line="$("$HCCN" -i "$dev" -link -g 2>/dev/null | tr '\n' ' ' || true)"
    health_line="$("$HCCN" -i "$dev" -net_health -g 2>/dev/null | tr '\n' ' ' || true)"
    echo "NPU $dev | $ip_line| $link_line| $health_line"
    if echo "$link_line" | grep -qiE 'link status:[[:space:]]*UP'; then
      up_count=$((up_count + 1))
    fi
  done
  if [[ "$up_count" -eq 8 ]]; then
    ok "本机 8 张 NPU 的 RoCE 物理链路均为 UP（仍须执行跨 4 机 32 卡 HCCL Test）"
  else
    fail "本机仅有 $up_count/8 张 NPU 的 RoCE 链路为 UP，请用 hccn_tool -i <卡号> -optical -g 排查"
  fi
else
  fail "未找到可执行文件 $HCCN"
fi

echo
echo "=== 5. 模型目录结构检查（主用 + 备选状态） ==="
case "${MODEL_VARIANT:-}" in
  w8a8) ACTIVE_PATH="$MODEL_PATH_W8A8"; FALLBACK_LABEL="w4a8"; FALLBACK_PATH="$MODEL_PATH_W4A8" ;;
  w4a8) ACTIVE_PATH="$MODEL_PATH_W4A8"; FALLBACK_LABEL="w8a8"; FALLBACK_PATH="$MODEL_PATH_W8A8" ;;
  *) ACTIVE_PATH=""; FALLBACK_LABEL=""; FALLBACK_PATH="" ;;
esac

if [[ -n "$ACTIVE_PATH" && -f "$SCRIPT_DIR/verify-model-hub.py" ]]; then
  if python3 "$SCRIPT_DIR/verify-model-hub.py" --structure-only --variant "$MODEL_VARIANT" --model-dir "$ACTIVE_PATH"; then
    ok "当前生效模型 ($MODEL_VARIANT) 索引结构检查通过: $ACTIVE_PATH"
  else
    fail "当前生效模型 ($MODEL_VARIANT) 索引结构检查未通过: $ACTIVE_PATH"
  fi
else
  fail "无法执行模型结构检查（缺少 MODEL_VARIANT 或 verify-model-hub.py）"
fi

if [[ -n "$FALLBACK_PATH" && -f "$FALLBACK_PATH/config.json" ]]; then
  ok "备选模型 ($FALLBACK_LABEL) 目录存在且含 config.json: $FALLBACK_PATH"
else
  warn "备选模型 ($FALLBACK_LABEL) 目录尚未就绪: ${FALLBACK_PATH:-<未配置>}"
fi

echo
echo "=== 预检汇总 ==="
echo "PASS=$PASS  WARN=$WARN  FAIL=$FAIL"
if [[ "$FAIL" -gt 0 ]]; then
  echo "结论：存在 $FAIL 项阻塞问题，请先修复后再创建容器与启动服务。"
  exit 1
fi
echo "结论：无阻塞项（请继续确认 WARN 项并执行跨 4 机 32 卡 HCCL Test）。"
