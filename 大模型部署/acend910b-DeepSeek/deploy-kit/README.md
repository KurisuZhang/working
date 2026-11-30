# 部署文件使用说明

请先阅读上级目录的完整操作手册。脚本需复制到两台 Linux 推理服务器的 `/data/dp-v41-flash`，不要在当前 Mac 上执行。

- node0（910B-1）使用 `cluster.env`：NODE0_IP/LOCAL_IP=10.157.127.7，NIC_NAME=bond1；模型路径已确认是 `/data/models/DeepSeek-V4.1-Flash-1017-w8a8`；核对镜像 digest。
- node1（910B-2）将 `cluster.node1.env.example` 复制为 `cluster.env`：NODE0_IP=10.157.127.7，LOCAL_IP=10.157.127.8，NIC_NAME=bond1。
- 两端按手册分别创建容器、检查版本，按拓扑应用补丁，先启动 node0 再启动 node1。
- 初始上下文 32K；权重使用用户已下载的 [Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8](https://www.modelscope.cn/models/Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8)，记录实际 revision 并验证文件完整性，无需重新下载。
- 现场硬件为两台各 8×910B4-1 64GB；业务网已按用户确认填写为 10.157.127.7 / 10.157.127.8，对应 bond1；NPU RoCE 拓扑仍需核验。
- 切换部署时先停止两机对应 GLM 容器并确认设备释放，保留旧容器用于回滚。

脚本经过 Bash/Python 语法检查，补丁经过隔离样例的幂等及拒绝错误目标检查；未进行 NPU 实机验证。

第一台模型目录已由用户确认存在；第二台需确认同路径及文件完整性，两机配置中的 MODEL_PATH 已一致。

创建容器脚本已改为与原文接近的逐行 docker run，采用 --ipc=host；先检查宿主 df -h /dev/shm。两台使用同一脚本，从各自 cluster.env 读取节点字段。同名容器不会被自动删除。

ALLGATHER 补丁默认关闭（BACK_TO_BACK=0）。交换机互联时跳过补丁；这里的背靠背指 NPU RoCE 两机直接连线，不是机内背板。改成 0 不会撤销之前已应用的源码补丁。

第七节现采用 docker exec -d 后台启动，输出追加到容器 /root/logs（宿主 LOG_DIR）；使用 tail -f 查看日志，可关闭终端。已有前台引擎需先按手册停启两台服务容器，避免重复启动。docker start 不会自动恢复 exec 启动的引擎。

API 认证：两份 env 已生成同一个随机 VLLM_API_KEY；serve.sh 检查非空并导出，vLLM 原生读取环境变量。配置及 ZIP 含密钥，请按凭据保存。已有服务器配置只增加密钥字段并更新 serve.sh，保留原节点及推理参数；两机协调重启引擎后生效。调用示例均增加 Authorization Bearer 头，第 8.0 节提供 401/200 验证。

交互式压测：单独将 bench-interactive.sh 复制到 /data/dp-v41-flash，与现有 cluster.env 同目录，执行 bash bench-interactive.sh。可输入总请求、并发、种子、端口、输入/输出 token 数；自动在本机推理容器内运行 vllm bench serve，关闭思考，读取已有 API Key，结果保存到 LOG_DIR/bench。仅选择一台发起，不修改服务配置。见手册第 9.3 节。
