#!/usr/bin/env bash
# 两台共用此脚本，节点编号从各自的 cluster.env 读取。
set -euo pipefail
cd /data/dp-v41-flash
source ./cluster.env

# NODE_RANK=0 时名称为 dsv41-node0，=1 时为 dsv41-node1。
CONTAINER_NAME="dsv41-node${NODE_RANK}"
MODEL_ROOT=/data/models
mkdir -p "$LOG_DIR"
test -f "$MODEL_PATH/config.json"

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
  -v /data/dp-v41-flash:/deploy:ro \
  "$IMAGE" \
  sleep infinity

echo "container $CONTAINER_NAME started on $HOSTNAME"
