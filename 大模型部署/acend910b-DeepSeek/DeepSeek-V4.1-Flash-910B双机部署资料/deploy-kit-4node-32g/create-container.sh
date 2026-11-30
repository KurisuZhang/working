#!/usr/bin/env bash
# 四台 910B4 32GB 宿主机共用此脚本，节点编号与模型路径从各自的 cluster.env 读取。
# 只创建保持运行的容器（sleep infinity），推理引擎由 start-engine.sh 单独启动。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ENV_FILE:-$SCRIPT_DIR/cluster.env}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: 未找到配置文件 ${ENV_FILE}，请先将对应节点的 cluster.node<0..3>.env 复制为 cluster.env" >&2
  exit 1
fi
source "$ENV_FILE"

if [[ ! "${NODE_RANK:-}" =~ ^[0-3]$ ]]; then
  echo "ERROR: NODE_RANK 必须为 0、1、2 或 3，当前值：${NODE_RANK:-<空>}" >&2
  exit 1
fi

DEPLOY_DIR="${DEPLOY_DIR:-$SCRIPT_DIR}"
MODEL_ROOT="${MODEL_ROOT:-/data/models}"

# 防呆门禁：防止从非 DEPLOY_DIR 目录执行导致容器挂载空的 /deploy
if [[ ! -f "$DEPLOY_DIR/cluster.env" || ! -f "$DEPLOY_DIR/serve.sh" ]]; then
  echo "ERROR: DEPLOY_DIR (${DEPLOY_DIR}) 中缺少 cluster.env 或 serve.sh，请先将部署包复制到 ${DEPLOY_DIR} 或修正 cluster.env 中的 DEPLOY_DIR" >&2
  exit 1
fi

case "${MODEL_VARIANT:-}" in
  w8a8) MODEL_PATH="${MODEL_PATH_W8A8:-}" ;;
  w4a8) MODEL_PATH="${MODEL_PATH_W4A8:-}" ;;
  *)
    echo "ERROR: 不支持的 MODEL_VARIANT=${MODEL_VARIANT:-<空>}（仅支持 w8a8 或 w4a8）" >&2
    exit 1
    ;;
esac

if [[ -z "$MODEL_PATH" ]]; then
  echo "ERROR: 请在 cluster.env 中为 MODEL_VARIANT=${MODEL_VARIANT} 设置对应模型路径" >&2
  exit 1
fi

MODEL_ROOT_CLEAN="${MODEL_ROOT%/}"
if [[ "$MODEL_PATH" != "$MODEL_ROOT_CLEAN" && "$MODEL_PATH" != "$MODEL_ROOT_CLEAN/"* ]]; then
  echo "ERROR: MODEL_PATH (${MODEL_PATH}) 不在 MODEL_ROOT (${MODEL_ROOT}) 之下，容器挂载将无法访问该目录" >&2
  exit 1
fi

if [[ ! -f "$MODEL_PATH/config.json" ]]; then
  echo "ERROR: 未找到模型配置文件 ${MODEL_PATH}/config.json（当前 MODEL_VARIANT=${MODEL_VARIANT}）" >&2
  exit 1
fi

# 宿主内存门禁（Engram CPU offload + 权重加载需要充足宿主 RAM；设 SKIP_MEM_CHECK=1 可跳过）
if [[ "${SKIP_MEM_CHECK:-0}" != "1" && -r /proc/meminfo ]]; then
  MEM_AVAIL_KIB=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  if [[ -n "$MEM_AVAIL_KIB" && "$MEM_AVAIL_KIB" -lt $((500 * 1024 * 1024)) ]]; then
    echo "ERROR: 宿主机 MemAvailable (${MEM_AVAIL_KIB} KiB) 小于 500 GiB，请先释放内存后再创建容器（强制跳过可设 SKIP_MEM_CHECK=1）" >&2
    exit 1
  fi
fi

CONTAINER_NAME="dsv41-node${NODE_RANK}"
mkdir -p "$LOG_DIR"

# 不自动删除旧容器；若同名容器已存在，Docker 会报错并停止创建。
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
  -v "$MODEL_ROOT:$MODEL_ROOT" \
  -v "$DEPLOY_DIR:/deploy:ro" \
  "$IMAGE" \
  sleep infinity

echo "container ${CONTAINER_NAME} started on $(hostname) (variant=${MODEL_VARIANT}, model=${MODEL_PATH}, deploy=${DEPLOY_DIR})"
