# Atlas 800 A2 双机部署 GLM-5.2-w4a8c8：测试版

镜像：`quay.io/ascend/vllm-ascend:v0.23.0.post1`。两台各 8 张 64 GB NPU，共 16 卡；DP=2、TP=8，开启专家并行。node0 提供接口，node1 参与计算。

沿用你的模型目录和部署目录，直接重建容器。下面所有命令都在对应服务器的**宿主机终端**执行。

## 1. 确认硬件和 IP

两台各执行一次：

```bash
npu-smi info
ip -br -4 addr
```

确认每台能看到 8 张 64 GB 卡，且无其他任务大量占用。两台都需要有完整的 `/data/models/GLM-5.2-w4a8c8` 权重目录。

后面使用这些示例值，执行前替换：

| 项目 | node0 | node1 |
|---|---|---|
| 主机通信 IP | 192.168.10.10 | 192.168.10.11 |
| 对应该 IP 的网卡 | enp189s0f0 | enp189s0f0 |

填主机通信 IP，不是 NPU 的 RoCE IP。两台主机网络和 NPU 高速网络都应已配置互通；主机 ping 通不能代替 NPU 通信检查。

## 2. 两台重建容器

两台分别执行以下整段。先拉取镜像，再删除同名旧容器并创建新容器。**这会丢弃旧容器内未挂载的改动；宿主机上的模型目录和部署目录保留。**

```bash
(
  set -e
  docker pull quay.io/ascend/vllm-ascend:v0.23.0.post1
  test -r /data/models/GLM-5.2-w4a8c8/config.json
  test -f /etc/hccn.conf
  mkdir -p /data/glm52-deploy/logs

  if docker container inspect glm52 >/dev/null 2>&1; then
    docker rm -f glm52
  fi

  docker run -d \
    --name glm52 \
    --network host \
    --shm-size 32g \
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
    -v /usr/local/dcmi:/usr/local/dcmi:ro \
    -v /usr/local/Ascend/driver:/usr/local/Ascend/driver:ro \
    -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi:ro \
    -v /etc/ascend_install.info:/etc/ascend_install.info:ro \
    -v /etc/hccn.conf:/etc/hccn.conf:ro \
    -v /data/models/GLM-5.2-w4a8c8:/models/glm52:ro \
    -v /data/glm52-deploy:/deploy \
    --entrypoint /bin/bash \
    quay.io/ascend/vllm-ascend:v0.23.0.post1 \
    -c 'exec sleep infinity'
)
```

任一步报错先处理；`/etc/hccn.conf` 缺失时检查本机昇腾网络配置，不要创建空文件代替。共享内存先沿用你的 32g；官方模型示例是 512g，若出现共享内存不足，应结合主机可用内存调整后重建。

确认新容器能看到卡：

```bash
docker exec glm52 npu-smi info
```

## 3. 两台创建相同的启动脚本

两台都执行以下整段，不需要另建配置文件。IP、网卡和节点编号在下一步启动时传入。

```bash
cat > /data/glm52-deploy/serve.sh <<'SH'
#!/usr/bin/env bash
set -eo pipefail

if [ -z "${ASCEND_HOME_PATH:-}" ] && [ -f /usr/local/Ascend/ascend-toolkit/set_env.sh ]; then
  source /usr/local/Ascend/ascend-toolkit/set_env.sh
fi
set -u
NODE_RANK=${1:?填写节点编号 0 或 1}
LOCAL_IP=${2:?填写本机 IP}
NIC_NAME=${3:?填写本机网卡名}
NODE0_IP=${4:?填写 node0 IP}
case "$NODE_RANK" in
  0|1) ;;
  *) echo '节点编号只能是 0 或 1'; exit 1 ;;
esac

export ASCEND_RT_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export VLLM_RPC_TIMEOUT=360000
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=30000
export HCCL_EXEC_TIMEOUT=200
export HCCL_CONNECT_TIMEOUT=120
export VLLM_ENGINE_READY_TIMEOUT_S=1200
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=10
export ACL_OP_INIT_MODE=1
export TASK_QUEUE_ENABLE=1
export CPU_AFFINITY_CONF=1
export HCCL_IF_IP="$LOCAL_IP"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_OP_EXPANSION_MODE=AIV
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export PYTHONUNBUFFERED=1

# 缓存放到可写目录。
export HF_HOME=/deploy/cache/v0.23.0.post1/huggingface
export XDG_CACHE_HOME=/deploy/cache/v0.23.0.post1
export VLLM_CACHE_ROOT=/deploy/cache/v0.23.0.post1/vllm
mkdir -p "$HF_HOME" "$VLLM_CACHE_ROOT" /deploy/logs

role_args=(--data-parallel-start-rank "$NODE_RANK")
if [ "$NODE_RANK" = 0 ]; then
  role_args+=(--api-server-count 1)
else
  role_args+=(--headless)
fi

exec vllm serve /models/glm52 \
  --host 0.0.0.0 \
  --port 8000 \
  --served-model-name glm-52 \
  --enable-auto-tool-choice \
  --tool-call-parser glm47 \
  --reasoning-parser glm45 \
  --api-key sk-2d757c5f31c235266c6d8fe5620da0f9b783e6e88dc8e1c5b690af9bd3e2e339 \
  --data-parallel-size 2 \
  --data-parallel-size-local 1 \
  --data-parallel-address "$NODE0_IP" \
  --data-parallel-rpc-port 13389 \
  --tensor-parallel-size 8 \
  --enable-expert-parallel \
  "${role_args[@]}" \
  --quantization ascend \
  --max-model-len 131072 \
  --enable-prefix-caching \
  --max-num-batched-tokens 4096 \
  --max-num-seqs 16 \
  --gpu-memory-utilization 0.95 \
  --seed 1024 \
  --safetensors-load-strategy prefetch \
  --block-size 128 \
  --async-scheduling \
  --additional-config '{"multistream_overlap_shared_expert":true}' \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY"}' \
  --speculative-config '{"num_speculative_tokens":3,"method":"deepseek_mtp","enforce_eager":true}'
SH

bash -n /data/glm52-deploy/serve.sh
```

并行与执行参数基于 post1 配套文档的 A2 双机同部署示例，包含异步调度和 MTP 3 token；按测试需求将上下文改为 131072 tokens（128K），并显式设置 `--enable-prefix-caching`。128K 是本文自定义配置，不是该 A2 示例的 40000-token 验证值。输入与输出合计不能超过 131072 tokens，实际能否启动及可支持并发以 KV cache 容量为准；Prefix Cache 不扩大上下文窗口。HTTP 端口统一用 8000，模型路径沿用你的挂载。不要在镜像内单独升级 vLLM、torch 或 torch-npu。[官方版本化教程](https://docs.vllm.ai/projects/ascend/en/v0.23.0/tutorials/models/GLM5.2.html)

## 4. 启动两台

### 4.1 查出启动参数

参数顺序固定为：`节点编号 本机IP 本机网卡 node0IP`。全部在**宿主机**查询；容器使用 host 网络，可以直接使用这些值。

**第一步：指定哪台是 node0。**

选一台作为对外提供接口的机器，编号填 `0`；另一台编号填 `1`。编号是你指定的，不需要查询，也不是 NPU 卡号。

**第二步：查看两台的主机 IP。**

两台分别执行：

```bash
ip -br -4 addr
```

例如，两台分别看到下面的行：

```text
node0：enp189s0f0  UP  192.168.10.10/24
node1：enp189s0f0  UP  192.168.10.11/24
```

选择用于两台主机互通的网络地址。这里本机 IP 分别是 `192.168.10.10` 和 `192.168.10.11`，填写时去掉 `/24`。不要选 `127.0.0.1`、Docker 网桥地址或通过 hccn_tool 查到的 NPU IP。如果有多个网口，下一步确认到对端实际使用的网口和源 IP。

**第三步：用到对端的路由确认本机 IP 和网卡。**

在 node0 执行，命令中的地址换成第二步选出的 node1 IP：

```bash
ip route get 192.168.10.11
```

示例输出：

```text
192.168.10.11 dev enp189s0f0 src 192.168.10.10 uid 0
```

在 node1 执行，命令中的地址换成第二步选出的 node0 IP：

```bash
ip route get 192.168.10.10
```

示例输出：

```text
192.168.10.10 dev enp189s0f0 src 192.168.10.11 uid 0
```

输出中的 **`dev` 后面是本机网卡，`src` 后面是本机 IP**。两台网卡名可以不同，各填各的；例如路由显示 `dev bond0`，就填 `bond0`。如果 `src` 与第二步选的本机地址不同，先确认选的是同一套双机通信网络，再用最终选定的对端地址重新核查双向路由。

**第四步：填写四个值。**

| 参数 | node0 填什么 | node1 填什么 |
|---|---|---|
| 节点编号 | `0` | `1` |
| 本机 IP | node0 路由输出的 `src` | node1 路由输出的 `src` |
| 本机网卡 | node0 路由输出的 `dev` | node1 路由输出的 `dev` |
| node0IP | node0 的本机 IP | 同一个 node0 IP |

按照上述示例，最终得到：

```text
node0：0 192.168.10.10 enp189s0f0 192.168.10.10
node1：1 192.168.10.11 enp189s0f0 192.168.10.10
```

最后一个参数两台必须相同；node0 的第二个与第四个参数也必须相同。路由查询只帮助选地址，不能证明 NPU 高速网络已经连通。

### 4.2 后台启动，日志写入文件

下面按你的实际机器填写：910B-1 为 node0，910B-2 为 node1，使用 `bond0` 和 `10.157.64.7/8`。这组 IP 不能配 bond1。

若之前已运行过服务，先在两台分别执行以下命令清理旧进程。全新且尚未启动服务的容器可跳过：

```bash
docker stop -t 60 glm52 && docker start glm52
```

**910B-1 宿主机执行：**

```bash
docker exec -d glm52 bash -c 'mkdir -p /deploy/logs && exec bash /deploy/serve.sh 0 10.157.64.7 bond0 10.157.64.7 >> /deploy/logs/node0.log 2>&1'
```

**随后立即在 910B-2 宿主机执行：**

```bash
docker exec -d glm52 bash -c 'mkdir -p /deploy/logs && exec bash /deploy/serve.sh 1 10.157.64.8 bond0 10.157.64.7 >> /deploy/logs/node1.log 2>&1'
```

这两条命令会立即返回终端。不要重复执行以免启动多份进程；返回成功只说明提交启动成功，是否就绪看日志和第 5 节接口检查。node0 需要 node1 加入，不要等待 node0 单独就绪。

**两台启动命令都执行后，再查看日志。**

910B-1：

```bash
tail -n 100 -F /data/glm52-deploy/logs/node0.log
```

910B-2：

```bash
tail -n 100 -F /data/glm52-deploy/logs/node1.log
```

此时 Ctrl+C 只退出 tail 日志查看，模型继续后台运行，关闭 SSH 终端也不依赖该终端维持服务。模型崩溃或容器停止仍会结束模型进程；本方式不自动重启模型。

日志采用追加写入，重试时按时间区分本次输出。查看进程可执行 `docker top glm52`。模型日志在上述文件中，不要用 `docker logs glm52` 判断模型是否正常，因为容器主进程是 sleep infinity。

后台运行不会修复 TLS 不一致或 NPU 链路 DOWN；启动前应先解决这些已发现的问题。本文仍运行 serve.sh，并不会自动切换成 start-glm52.sh 的 eager 配置。

## 5. 测试接口

启动脚本已配置 API Key，访问 `/v1` 接口时需携带下面的 Bearer 认证头。此 Key 是共享凭据，持有者可以调用服务；不要公开本文档。`/health` 不作为鉴权验证接口。

在 node0 新开一个宿主机终端：

```bash
curl -fsS --max-time 10 http://127.0.0.1:8000/health
curl -fsS --max-time 10 http://127.0.0.1:8000/v1/models \
  -H 'Authorization: Bearer sk-2d757c5f31c235266c6d8fe5620da0f9b783e6e88dc8e1c5b690af9bd3e2e339'
```

模型列表应包含 `glm-52`。然后发送请求：

```bash
curl -f --max-time 600 http://127.0.0.1:8000/v1/chat/completions \
  -H 'Authorization: Bearer sk-2d757c5f31c235266c6d8fe5620da0f9b783e6e88dc8e1c5b690af9bd3e2e339' \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "glm-52",
    "messages": [{"role": "user", "content": "请用中文介绍你自己。"}],
    "temperature": 0.2,
    "max_tokens": 1024,
    "stream": false
  }'
```

还可执行 `curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/v1/models`，不带 Key 应返回 401；带正确 Key 应返回 200。

其他机器访问时，把 `127.0.0.1` 换成 node0 IP。node1 是 headless，不提供 HTTP 接口。此配置用于受控测试内网。

## 6. 停止与再次测试

停止时，两台分别执行：

```bash
docker stop -t 60 glm52
```

再次测试时，两台分别执行下面命令，再重复第 4 步：

```bash
docker start glm52
```

`docker start` 只启动容器，模型服务仍需第 4 步的命令。

## 遇到问题时看这几项

| 现象 | 先检查 |
|---|---|
| 容器运行但 8000 不通 | 是否执行第 4 步；对应 node0.log/node1.log 是否有启动错误。sleep infinity 本身不启动模型 |
| 卡在双机初始化 | node1 是否启动；两台最后一个参数是否都是 node0 IP；网卡是否对应本机 IP |
| HCCL 超时 | 主机与 NPU 网络、链路、防火墙。13389 是 DP RPC 端口，但分布式通信还可能使用其他端口 |
| NPU 内存不足 | 先排除其他占用；两台同步将 max-num-seqs 改为 4、max-model-len 改为 8192 后重启。这是降载测试配置，不能解决权重本身装不下的问题 |
| 参数不识别或动态库报错 | 确认两台都已重建为 post1；核对宿主机驱动与镜像兼容性 |

需要检查 NPU 网络时，两台宿主机各执行：

```bash
for i in {0..7}; do
  /usr/local/Ascend/driver/tools/hccn_tool -i "$i" -ip -g
  /usr/local/Ascend/driver/tools/hccn_tool -i "$i" -link -g
done
```

本文命令仅作语法检查，尚未在你的两台 Atlas 上实测。W4A8C8 在该版本文档中仍标为实验特性，跑通后用你的实际问题检查回答质量。
