# v0.32.0rc1 部署包使用说明

这是**完全新建**的部署包（vLLM-Ascend `v0.32.0rc1` + DeepSeek-V4.1-Flash-1017-w8a8 + 910B 双机）。
上一版（`v0.30.0rc2`）的 `deploy-kit/` 与操作手册保持原样，**本包不修改、不覆盖、不依赖它们**；
切换和回滚按手册 13.4 操作，保留旧容器、镜像和权重快照。

完整步骤、验收标准和故障排查见上级目录的操作手册。本文件只说明脚本职责与最短路径。

## 1. 与旧部署目录的关系

| 项 | 旧包（不动） | 本包 |
|---|---|---|
| 宿主部署目录 | `/data/dp-v41-flash` | **`/data/dp-v41-flash-032`** |
| 容器名 | `dsv41-node0/1` | `dsv41-032-node0/1`（独立容器名） |
| 权重目录 | `/data/models/DeepSeek-V4.1-Flash-1017-w8a8` | **默认复用同一目录**（只读挂载，`ALLOW_LEGACY_WEIGHTS=1`），不拷贝不克隆；需要隔离时用 `cp -al`（见手册 5.3） |
| 日志 | 单文件 `/data/dsv41/logs/serve-nodeN.log` | **按天**：`/data/dsv41/logs/serve-nodeN/YYYY-MM-DD.log` |
| 镜像 | `quay.io/ascend/vllm-ascend:v0.30.0rc2` | `quay.io/ascend/vllm-ascend:v0.32.0rc1` |
| 上下文 | 32768 | **262144（256K）** |
| 并发 | 4 | **64** |
| DSpark | 开（5） | 开（5），并由 `start-engine.sh` 强制校验 |

两个目录可同时存在；引擎只能有一份在跑（同一批 NPU），切换时先停旧引擎。

## 2. 文件职责

| 文件 | 运行位置 | 作用 |
|---|---|---|
| `cluster.env`、`cluster.node1.env.example` | 宿主 | 节点配置；两台只有 `NODE_RANK`/`LOCAL_IP` 不同 |
| `model-path.sh` | 宿主/容器 | `MODEL_PATH` 解析：兼容带/不带 `-<revision>` 后缀的目录，自动纠正时告警并给出候选 |
| `preflight.sh` | 宿主 | 只读体检：主机/NPU/磁盘/权重指纹/镜像/业务网/NPU RoCE |
| `verify-weights.py`、`weights-manifest.json` | 宿主 | 离线校验固定 revision 的模型文件字节数和 SHA-256 |
| `create-container.sh` | 宿主 | 检查模型路径、宿主内存、镜像和容器名，记录 /dev/shm 用量后创建容器 |
| `serve.sh` | 容器内 | 组装参数并 `exec vllm serve` |
| `serve-bg.sh` | 容器内 | `serve.sh` + `logsplit.py` 管道（后台入口） |
| `logsplit.py` | 容器内 | stdin 按天写文件、维护 `current.log`、保留 N 天 |
| `start-engine.sh` | 宿主 | 门禁（DSpark/单实例/b2b 补丁）后 `docker exec -d` 启动 |
| `stop-engine.sh` | 宿主 | SIGTERM → 等 120 s → SIGKILL |
| `watch-node.sh`、`watch-metrics.py` | 宿主 | 按 engine 监测 token 进度，分别记录停滞和采集异常 |
| `analyze-iterations.py` | 宿主 | 解析引擎日志：步耗时/每步 token/投机接受长度，定位 decode 变慢 |
| `patch-allgather.py` | 容器内 | **仅 b2b 组网**用的 ALLGATHER 兜底补丁；`--verify` 供门禁调用 |
| `bench-interactive.sh` | 宿主 | 容器内 `vllm bench serve` 交互压测；random 数据集，每轮自动换 `cache_salt` 避免 prefix cache 干扰 |
| `bench-throughput.sh` | 宿主 | 固定随机数据集的吞吐压测 |
| `bench-remote.sh` | 外部压测机 | 用 vLLM 官方 CPU 镜像做远程压测 |

## 3. 最短路径（详细步骤见手册）

```bash
# 0) 把本目录整体拷到两台：/data/dp-v41-flash-032
#    node1 用 cluster.node1.env.example 覆盖为 cluster.env

# 1) 按手册 5.3 准备独立权重目录，拉镜像并核对 digest
cd /data/dp-v41-flash-032
docker pull quay.io/ascend/vllm-ascend:v0.32.0rc1
docker image inspect quay.io/ascend/vllm-ascend:v0.32.0rc1 \
  --format '{{.Architecture}} {{json .RepoDigests}}'

# 2) 如有旧服务，按手册 13.4 摘流、停旧容器并保留回滚材料。
#    两机执行完整预检；示例为 node0，node1 填 node0 的实际 NPU 地址。
PEER_NPU_IP=192.168.200.21 bash preflight.sh

# 3) 建容器（两机）
bash create-container.sh

# 4) 启动：先 node0，90 秒内再 node1
bash start-engine.sh

# 5) 看日志（按天，可跨零点）
tail -n 100 -f /data/dsv41/logs/serve-node0/current.log

# 6) 就绪与验证
curl -s -o /dev/null -w 'HTTP %{http_code}\n' http://10.157.127.7:7000/health
grep -c 'Iteration(' /data/dsv41/logs/serve-node0/current.log
```

## 4. 关键默认值与理由（改之前先看手册第 11 节）

- **DSpark 开启，`num_speculative_tokens=5`**：权重 `dspark_block_size=5`；`num_nextn_predict_layers=3` 是 draft 层数，不是投机 token 数。
- **`--engram-config '{"cpu_offload":true,"dp_shared_memory":true}'`**：权重里约 196 GB 的 Engram 表使用宿主内存。本拓扑每节点一个 DP 副本，运行时仅在节点内共享组大于 1 时启用 DP 共享。
- **`TOPOLOGY=switch`**：本次是 RoCE 交换机全互联，MC2 可用，不打补丁；`HCCL_INTRA_ROCE_ENABLE=1` 需要节点内 8 个 NPU 口经交换机互达（preflight 会验）。
- **`MEMORY_UTIL=0.90`**：官方 A2 双机共置明确不要上调。
- **`LOG_STATS_INTERVAL=10` + 迭代日志**：`Iteration(...)` 每迭代一行，卡死前最后一条的 `iteration elapsed time` 就是现场。
- **日志按天**：零点自动换文件，`current.log` 软链随时指向当天，保留 `LOG_KEEP_DAYS` 天。
- **权重目录默认复用**：`MODEL_PATH` 指向现有目录、`ALLOW_LEGACY_WEIGHTS=1`，只读挂载；revision 由 `W8A8_REV` + 清单 SHA-256 校验，与目录名无关。

## 5. 已知边界

- 官方 A2 双机共置只用 **W4A8** 验证过启动/冒烟/16K 输入；本包用 **W8A8**，256K 与 64 并发属于外推，必须按手册第 10 节做长度阶梯实测。
- `watch-node.sh` 的 STALL 判定只在 node0（head）做。它分开跟踪两个 engine 的请求与累计 token，缺失的采样记为 `COLLECTION ERROR`。node1 记录本机进程和资源。
- 补丁只改容器可写层：重建容器后需重打（当前 `TOPOLOGY=switch` 用不到）。

## 6. 本地已验证 / 未验证

已验证（不含硬件）：`bash -n` 全部 shell、Python 文件编译检查、部署包回归测试（含固定清单、路由、容器隔离、共享内存与分 engine 监控），以及 `patch-allgather.py` 对 **v0.32.0rc1 真实 `ascend_forward_context.py`** 的 verify→打补丁→再 verify→幂等 全流程。
未验证：任何 NPU/Docker 实机行为（本机不是目标服务器）。
