# LMCache-GPU

`LMCache-GPU` 是异构 Prefill/Decode 部署中 NVIDIA GPU Decode 侧的 LMCache 适配包。

它与 `LMCache-TPU` 和 `xpyd_proxy` 配合使用：

```text
TPU Prefiller    --PD P2P KV-->     GPU Decoder
        |                                 |
        | MooncakeStore / LMCache         |
        v                                 v
                 xpyd_proxy 调度入口
```

本项目只负责 GPU worker 侧的 LMCache patch 和 vLLM connector，不负责启动 Mooncake server、Proxy 或 TPU Prefiller，完整 hetero 部署脚本和配置文件位于：

```text
LMCache-TPU/examples/hetero
```

## 构建 PD 分离 Docker 镜像

`docker/` 目录提供两个 D 侧（Decode）镜像的 Dockerfile，**LMCache 统一使用 0.5.6 版本（源码构建，含 CUDA 扩展 `lmcache.cuda_ops`）**，其余组件版本：

| 组件 | 版本 |
|---|---|
| LMCache | 0.5.6（源码构建） |
| lmcache-gpu（本仓库） | 0.1.0（editable 安装，指向 /workspace/LMCache-GPU） |
| mooncake-transfer-engine | 0.3.14 |
| vLLM | 随基线镜像（见下表） |

| Dockerfile | 产出镜像 | 基线 vLLM | 说明 |
|---|---|---|---|
| `docker/Dockerfile.pd-gpu-026` | `vllm/vllm-openai-pd:v0.26.0-cu129` | `vllm/vllm-openai:v0.26.0-cu129`（torch 2.11 / transformers 5.14.1） | 0.26.0版本 |
| `docker/Dockerfile.pd-gpu` | `vllm/vllm-openai-pd:v0.19.0-glm53` | `vllm/vllm-openai:v0.19.0`（torch 2.10 / transformers 4.57.6） | 0.19.0版本 |

构建示例（在 `LMCache` / `LMCache-GPU` / `LMCache-TPU` / `vLLM` 四仓库的同级目录执行，构建上下文 = 该目录）：

```bash
# vLLM 0.26.0 版（必须 DOCKER_BUILDKIT=0 经典构建器：基线镜像是 docker load 进来的，
# BuildKit 会强制重拉 ~11GB）
DOCKER_BUILDKIT=0 docker build -f LMCache-GPU/docker/Dockerfile.pd-gpu-026     -t vllm/vllm-openai-pd:v0.26.0-cu129 .

# vLLM 0.19.0 版
docker build -f LMCache-GPU/docker/Dockerfile.pd-gpu     -t vllm/vllm-openai-pd:v0.19.0-glm53 .
```

## PD 分离全流程中的 D 侧实现

### 功能

- 提供 `LMCacheGpuConnectorV1Dynamic`，用于 vLLM Decode worker。
- Patch LMCache PDBackend，使 D 侧按请求语义管理 pushed KV chunk 的 refcount。
- 支持 Mooncake transfer channel 作为 P/D 数据通道。
- 支持 MooncakeStore RemoteBackend，用于跨实例 KV cache 复用。
- TP>1 时配合 `first_rank_in_charge: true`，只有 first rank 初始化 MooncakeStore 并发送 heartbeat。
- 通过 `xpyd_proxy` heartbeat 上报 Decode worker 的角色、HTTP 端口、显存压力和 Mooncake 能力。

### 关键配置

GPU Decoder 使用的 LMCache config 通常来自：

```text
LMCache-TPU/examples/configs/lmserver-decoder-config.yaml
```

关键字段：

```yaml
chunk_size: 256
local_cpu: True
max_local_cpu_size: 2

remote_url: "mooncakestore://{MOONCAKE_SERVER_IP}:50151/"
pre_caching_hash_algorithm: sha256_cbor_64bit

extra_config:
  first_rank_in_charge: true
  local_hostname: "{DECODER_SERVER_IP}"
  mooncake_local_ip: "{DECODER_SERVER_IP}"
  metadata_server: "http://{MOONCAKE_SERVER_IP}:58180/metadata"
  protocol: "tcp"
  master_server_address: "{MOONCAKE_SERVER_IP}:50151"
  local_buffer_size: 0
  mooncake_prefer_local_alloc: False
  transfer_timeout: 10

enable_pd: True
transfer_channel: "mooncake"
pd_role: "receiver"
pd_peer_host: "{DECODER_SERVER_IP}"
pd_peer_init_port: 27300
pd_peer_alloc_port: 27400
pd_buffer_device: "cpu"
nixl_backends: [TCP]
```

注意：

- `transfer_timeout: 10` 是当前验证过的安全值，过短可能导致 `batch_put_from` 超时。
- `chunk_size`、`pre_caching_hash_algorithm` 必须和 Prefiller、Proxy 保持一致。
- `local_hostname` 可以通过启动时的 `MOONCAKE_LOCAL_HOSTNAME` 覆盖。
- 同一台机器启动多个 Decoder 时，每个 Decoder 的 `HTTP_PORT`、`LMCACHE_RPC_PORT`、`MOONCAKE_LOCAL_HOSTNAME` 都必须唯一。

### 安装

在 NVIDIA GPU Decoder 容器内：

```bash
cd /workspace

pip install lmcache==0.5.6
pip install mooncake-transfer-engine==0.3.14
pip install -r /workspace/LMCache-GPU/requirements.txt
pip install -e /workspace/LMCache-GPU --no-build-isolation --no-deps
```

`vllm/vllm-openai` 镜像支持 `v0.19.0` 与 `v0.26.0` 两个版本，通常已经包含 RDMA
所需动态库。如果自定义镜像缺少 `/lib/x86_64-linux-gnu/libibverbs.so.1`，需要安装：

```bash
if command -v sudo >/dev/null 2>&1; then SUDO=sudo; else SUDO=; fi
$SUDO apt update
$SUDO apt install -y libibverbs1 rdma-core
```

安装后可快速验证：

```bash
python3 - <<'PY'
import lmcache
import msgpack
import msgspec
import lmcache_gpu
print("LMCache-GPU imports ok")
PY
```

### 启动 Decoder

Decoder 启动脚本在 `LMCache-TPU/examples/hetero` 中：

```bash
cd /workspace/LMCache-TPU/examples/hetero

MOONCAKE_LOCAL_HOSTNAME={DECODER_SERVER_IP}:18200 \
bash start_decoder_single.sh gpu 0
```

`start_decoder_single.sh` 参数格式：

```bash
bash start_decoder_single.sh gpu <CUDA_VISIBLE_DEVICES>
```

示例：

```bash
# TP=1
bash start_decoder_single.sh gpu 0

# TP=2
bash start_decoder_single.sh gpu 0,1
```

常用环境变量：

```bash
MODEL_PATH=/data/Qwen3-0.6B
HTTP_PORT=25300
LMCACHE_RPC_PORT=consumer1
GPU_MEMORY_UTILIZATION=0.8
MAX_MODEL_LEN=10240
XPYD_PROXY_URL=tcp://{PROXY_SERVER_IP}:31001
MOONCAKE_LOCAL_HOSTNAME={DECODER_SERVER_IP}:18200
VLLM_EXTRA_ARGS="..."
```

同一台机器上启动多个 Decoder 示例：

```bash
HTTP_PORT=25301 \
LMCACHE_RPC_PORT=consumer2 \
MOONCAKE_LOCAL_HOSTNAME={DECODER_SERVER_IP}:18201 \
bash start_decoder_single.sh gpu 1
```

### TP>1 行为

当 LMCache config 中设置：

```yaml
extra_config:
  first_rank_in_charge: true
```

TP>1 时：

- first rank 初始化 MooncakeStore RemoteBackend。
- first rank 向 `xpyd_proxy` 发送 heartbeat。
- 非 first rank 跳过 MooncakeStore 初始化，避免重复注册相同 Mooncake endpoint。
- 非 first rank 跳过 heartbeat，避免 Proxy 看到同一个 worker 的重复 rank。

正常日志中应看到类似：

```text
Heterogeneous PD: skip RemoteBackend/MooncakeStore initialization for non-first rank worker_id=1 because first_rank_in_charge is enabled.
[XpydProxyClient] Skip heartbeat on non-first rank worker_id=1 because first_rank_in_charge is enabled
```

不应出现：

```text
Duplicate rpc_meta
Client is not initialized
```

### 与 xpyd_proxy 的关系

Decoder 通过 connector extra config 中的 `xpyd_proxy_url` 连接 Proxy：

```text
tcp://{PROXY_SERVER_IP}:31001
```

Proxy 默认端口：

| 端口 | 用途 |
|------|------|
| `39100` | OpenAI HTTP endpoint |
| `31001` | Worker heartbeat / dispatch ZMQ |
| `27510` | LMCache PD notify PULL |

Decoder 接收 Proxy 下发的 decode 请求，并通过 `pd_peer_init_port` / `pd_peer_alloc_port` 与 Prefiller 侧的 Mooncake channel 完成 P/D KV 交接。

### 测试

启动 Mooncake server、Proxy、Prefiller、Decoder 后，通过 Proxy 发送请求：

```bash
curl http://{PROXY_SERVER_IP}:39100/v1/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "vllm",
    "prompt": "today i am going to",
    "max_tokens": 10,
    "temperature": 0
  }'
```

benchmark 示例：

```bash
vllm bench serve \
  --backend openai \
  --base-url http://{PROXY_SERVER_IP}:39100 \
  --endpoint /v1/completions \
  --model vllm \
  --tokenizer /data/Qwen3-0.6B \
  --dataset-name random \
  --random-input-len 512 \
  --random-output-len 64 \
  --random-prefix-len 0 \
  --num-prompts 64 \
  --max-concurrency 16 \
  --temperature 0 \
  --top-p 1
```

### 日志检查

Decoder 日志位置由启动方式决定。使用 hetero 示例脚本时，通常写在：

```text
/workspace/LMCache-TPU/logs/pd_decoder_glm5.log
```

测试后建议检查以下计数为 0：

```text
negative_refcount
non_positive_refdown
lmcache_retrieve_short
xpyd_decode_timeout
xpyd_dispatch_failed
Traceback
TimeoutError
Duplicate rpc_meta
Client is not initialized
Invalid argument
```

## D 侧解耦离线测试

`examples/offline_decoder/` 提供 D 侧解耦（离线）运行脚本：decoder 通过 `FSConnector`
直接读取本地硬盘上导出的 P 侧 KV cache（`fs://` 布局），推理不依赖 Prefiller 集群、
MooncakeStore master 或 xpyd_proxy。

```bash
cd examples/offline_decoder

# 启动（容器内，脚本自动 tee 到当前目录 decoder_offline.log）
bash start_decoder_offline.sh --cache-dir /data/d_decouple_export --port 26300

# 发请求验证（默认 chat 模式，JSON 全量记录）
python3 send_questions.py --out results.json
```

典型流程：

1. 在线 PD 栈发题生成 cache（存入 MooncakeStore）；
2. 在 Prefill 侧导出数据到硬盘（fs 布局 Cache + manifest.json，并用 `tools/verify_delivery.py` 校验）；
3. 将导出目录拷贝到Decode容器内 `/data/d_decouple_export`；
4. 启动服务：`bash start_decoder_offline.sh --cache-dir /data/d_decouple_export --port 26300`；
5. `python3 send_questions.py --out results.json` 验证命中率与输出。

详细步骤见 **`examples/offline_decoder/README.md`**。

## 项目结构

```text
LMCache-GPU/
├── lmcache_gpu/
│   ├── __init__.py
│   ├── integration/vllm/
│   │   └── lmcache_gpu_connector_v1.py
│   └── v1/
│       ├── cache_engine.py
│       ├── patch_pd_backend.py
│       ├── pp_hetero/
│       │   ├── __init__.py
│       │   ├── compact_assembler.py
│       │   ├── compact_layout.py
│       │   ├── compact_ops.py
│       │   └── manifest.py
│       ├── refcount_debug.py
│       └── transfer_channel/mooncake_channel.py
├── examples/offline_decoder/
├── examples/refcount_stress/
├── pyproject.toml
├── requirements.txt
└── README.md
```
