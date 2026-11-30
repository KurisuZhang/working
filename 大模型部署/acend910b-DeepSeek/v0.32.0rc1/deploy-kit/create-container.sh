#!/usr/bin/env bash
# FILE: create-container.sh —— 两台共用；从各自 cluster.env 读取节点字段创建容器
# 只创建容器（sleep infinity），引擎由 start-engine.sh 单独启动。
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1090
source "${CLUSTER_ENV:-$SCRIPT_DIR/cluster.env}"
# shellcheck disable=SC1091
source "$SCRIPT_DIR/model-path.sh"

die() { echo "[create] ERROR: $*" >&2; exit 1; }
note() { echo "[create] $*"; }

CONTAINER_NAME="dsv41-032-node${NODE_RANK}"

: "${IMAGE:?缺少 IMAGE}"
: "${LOG_DIR:?缺少 LOG_DIR}"
: "${DEPLOY_DIR:?缺少 DEPLOY_DIR}"
: "${W8A8_REV:?请先使用本包的固定 revision 配置}"
: "${MODEL_ROOT:?缺少 MODEL_ROOT}"

# MODEL_PATH 容错解析：目录名与 revision 解耦，带/不带 40 位哈希后缀都接受；
# 自动纠正时打印 WARN 和应填写的真实路径。
apply_model_path || die "模型路径不可用（见上方候选与处理建议）"

[[ -f "$MODEL_PATH/config.json" ]] || die "模型不可读: $MODEL_PATH/config.json"
[[ -f "$DEPLOY_DIR/cluster.env" ]] || die "部署目录不完整: $DEPLOY_DIR/cluster.env 不存在"

# 与旧部署共用同一份权重目录：默认拒绝（要求独立目录，回滚互不影响）；
# 明确接受共用时设 ALLOW_LEGACY_WEIGHTS=1（只读挂载）。
legacy_path="$MODEL_ROOT/DeepSeek-V4.1-Flash-1017-w8a8"
if [[ -d "$legacy_path" ]]; then
  legacy_path=$(cd -P -- "$legacy_path" && pwd)
  model_path_resolved=$(cd -P -- "$MODEL_PATH" && pwd)
  case "$model_path_resolved/" in
    "$legacy_path/"*)
      if [[ "${ALLOW_LEGACY_WEIGHTS:-0}" == "1" ]]; then
        echo "[create] WARN: ALLOW_LEGACY_WEIGHTS=1，复用旧部署的权重目录（只读挂载）：$MODEL_PATH" >&2
        echo "[create]       完整性以 preflight.sh 的固定 revision SHA-256 清单为准" >&2
      else
        target="${MODEL_PATH_CONFIGURED:-$MODEL_PATH}"
        die "当前权重目录属于旧部署，本包要求独立的权重目录：
  配置: $target
  实际: $model_path_resolved
  处理二选一（都是只读挂载，内容由 preflight 的 SHA-256 清单校验）：
  A. 秒级准备独立目录，不额外占空间（硬链接克隆，需同一文件系统）：
       cp -al \"$model_path_resolved\" \"${target%/}\"
     然后重跑 bash create-container.sh
  B. 明确接受共用旧目录（仅只读，不回写）：
       ALLOW_LEGACY_WEIGHTS=1 bash create-container.sh"
      fi
      ;;
  esac
fi

# 每机一个 DP 副本，Engram 使用宿主内存。共享内存另行记录供现场定容。
df -h /dev/shm || die "无法读取宿主 /dev/shm 的用量"

# 权重加载和 CPU offload 的宿主内存预算。
MEM_AVAIL_KIB=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
if [[ -z "$MEM_AVAIL_KIB" || "$MEM_AVAIL_KIB" -lt $((600 * 1024 * 1024)) ]]; then
  die "MemAvailable ${MEM_AVAIL_KIB:-0} KiB 小于 600 GiB；请先释放内存（旧模型/GLM 进程等）再建容器。"
fi

# ---- 镜像已在本机（不要在 docker run 时隐式拉取）----
docker image inspect "$IMAGE" >/dev/null 2>&1 \
  || die "本机没有镜像 ${IMAGE}，请先 docker pull（见手册第 6 节）"

if docker container inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
  die "同名容器已存在: ${CONTAINER_NAME}。需要重建请先按手册 13.2 停止并删除，不要直接覆盖。"
fi

mkdir -p "$LOG_DIR"
note "NODE_RANK=$NODE_RANK 容器=$CONTAINER_NAME 镜像=$IMAGE"
note "模型=$MODEL_PATH 日志=$LOG_DIR 部署目录=$DEPLOY_DIR"

# 与官方 A2 双机示例一致：--net=host --ipc=host --privileged + 8 卡与驱动挂载。
# 注意：--ipc=host 时不要再给 --shm-size（Docker 会忽略并告警），共享内存用宿主 /dev/shm。
docker run -d \
  --name "$CONTAINER_NAME" \
  --net=host \
  --ipc=host \
  --privileged=true \
  --device /dev/davinci0 \
  --device /dev/davinci1 \
  --device /dev/davinci2 \
  --device /dev/davinci3 \
  --device /dev/davinci4 \
  --device /dev/davinci5 \
  --device /dev/davinci6 \
  --device /dev/davinci7 \
  --device /dev/davinci_manager \
  --device /dev/devmm_svm \
  --device /dev/hisi_hdc \
  -v /usr/local/dcmi:/usr/local/dcmi \
  -v /usr/local/Ascend/driver/tools/hccn_tool:/usr/local/Ascend/driver/tools/hccn_tool \
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \
  -v /usr/local/Ascend/driver/lib64/:/usr/local/Ascend/driver/lib64/ \
  -v /usr/local/Ascend/driver/version.info:/usr/local/Ascend/driver/version.info \
  -v /etc/ascend_install.info:/etc/ascend_install.info \
  -v /etc/hccn.conf:/etc/hccn.conf \
  -v "$LOG_DIR:/root/logs" \
  -v "$MODEL_PATH:$MODEL_PATH:ro" \
  -v "$DEPLOY_DIR:/deploy:ro" \
  "$IMAGE" \
  sleep infinity

note "容器已创建。下一步：严格按手册 7.3 做容器内自检，再用 start-engine.sh 启动。"
