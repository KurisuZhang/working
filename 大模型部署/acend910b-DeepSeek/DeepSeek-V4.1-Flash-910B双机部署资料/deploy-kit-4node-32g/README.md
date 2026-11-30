# 4 台 910B4 32GB 部署工具包使用说明 (`deploy-kit-4node-32g`)

请先阅读上级目录的完整操作手册：`../910B四机32G部署DeepSeek-V4.1-Flash操作手册.md`。所有脚本须复制到 4 台 Linux 推理服务器的 `/data/dp-v41-flash` 后执行，不要在当前 Mac 上运行部署命令。

## 1. 节点与配置文件对应表

| 节点 | 主机名 | 角色 | 业务/控制 IP | DP 起始 rank | 容器名 | 源配置模板（复制到本机 `cluster.env`） |
|---|---|---|---|---:|---|---|
| node0 | `910b-1` | head，API (`:7000`) + DP RPC (`:13399`) | `10.157.64.19` | `0` | `dsv41-node0` | `cluster.node0.env` |
| node1 | `910b-2` | headless | `10.157.64.20` | `1` | `dsv41-node1` | `cluster.node1.env` |
| node2 | `910b-3` | headless | `10.157.64.21` | `2` | `dsv41-node2` | `cluster.node2.env` |
| node3 | `910b-4` | headless | `10.157.64.22` | `3` | `dsv41-node3` | `cluster.node3.env` |

## 2. 文件清单

- `cluster.node0.env` ～ `cluster.node3.env`：四节点配置模板（已按实测基线配置 `MODEL_VARIANT=w4a8`、`MAX_MODEL_LEN=262144`、`MAX_NUM_SEQS=16`、`MAX_BATCHED_TOKENS=8192`、`TOPOLOGY=switch` 与 `v0.32.0rc1` 全量加速开关）。
- `check-node.sh`：宿主机只读预检脚本（语法、权限、网卡与 4 机互通、驱动、8 卡 RoCE link UP、磁盘及模型结构）。
- `verify-model-hub.py`：ModelScope 仓库 SHA256 与离线索引结构校验工具（支持 `--variant w4a8` 和 `--variant w8a8`）。
- `create-container.sh`：四机共用容器创建脚本（校验 `DEPLOY_DIR` 与宿主内存，`--ipc=host`，8 卡挂载，不自动删旧容器）。
- `serve.sh` / `serve-bg.sh` / `logsplit.py`：容器内推理启动与按天切分日志管道（维护 `serve-node<N>/current.log` 软链，自动保留 14 天）。
- `start-engine.sh` / `stop-engine.sh`：宿主侧幂等启停脚本（支持 `stop-engine.sh --container` 强制清空残留 HBM）。
- `analyze-iterations.py`：解析 `Iteration(...)` 与 `SpecDecoding metrics`，定位步耗时与投机接受长度。
- `bench-interactive.sh` / `bench-decode.sh`：容器内 `vllm bench serve` 交互测速与多并发自动预热 A/B 压测（输出 CSV 汇总）。

## 3. 快速上机与启停

1. 将本目录文件分发到 4 台服务器的 `/data/dp-v41-flash`；各自复制对应 `cluster.node<0..3>.env` 为 `cluster.env` 并 `chmod 600 cluster.env`。
2. 首次建容器：4 台分别执行 `bash create-container.sh`（已有容器只需更新脚本与 `cluster.env`，无需重建）。
3. 启动服务：先在 `910b-1`（node0）执行 `bash start-engine.sh`，返回后立即在 `910b-2/3/4` 执行 `bash start-engine.sh`。
4. 查看按天日志：`tail -n 100 -f /data/dsv41/logs/serve-node<N>/current.log`。
5. 停止/重启：4 台统一执行 `bash stop-engine.sh`（或崩溃清显存用 `bash stop-engine.sh --container`），再按步骤 3 同步拉起。
6. 测速与分析：在 `910b-1` 执行 `LABEL=w4a8-opt bash bench-decode.sh`，随后 `python3 analyze-iterations.py /data/dsv41/logs/serve-node0/current.log`。

## 4. W4A8（主力）与 W8A8（回退）说明

- **默认 `MODEL_VARIANT=w4a8`**：32GB 单卡下可腾出充裕 KV Cache，稳妥支撑 **256K × 全局 8 并发** 与 `v0.32.0rc1` 全量加速开关（`flashcomm1`、`shared_expert_dp`、`npugraph_ex`、`--async-scheduling`、`HCCL_BUFFSIZE=512`）。
- **如需回退 `MODEL_VARIANT=w8a8`**：实测 W8A8 单卡权重已占 `22.22 GiB`，回退时须同步将 `MAX_MODEL_LEN` 降回 `32768`～`131072`、`MAX_NUM_SEQS=4`、`MAX_BATCHED_TOKENS=2048`、`HCCL_BUFFSIZE=`（留空），无法承载 256K × 8 并发。
