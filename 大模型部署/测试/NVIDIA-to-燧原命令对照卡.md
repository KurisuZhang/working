# NVIDIA → 燧原（TokenForce TTCU / Enflame GCU）命令对照卡

> **适用主机**：`10.157.64.51`（主机名 `JQ-CSSG-1-8-22u-92`，8 × 燧原 L600 / TokenForce Lanai L460，单卡 144 GiB HBM，总计 ~1.15 TB HBM）  
> **核验基线**：基于该机实机只读核验整理（Ubuntu 22.04.5 LTS，TokenForce 驱动 `4.1.11`，容器镜像 `vllm_ttcu_030:20261130-fixed` / `yidian_vllm_026_l600:v2`）

---

## 0. 上手必读：为什么这台机器同时出现两套命名？

从 NVIDIA 转到这台燧原机器时，最容易踩坑的地方在于**软件栈在 2026-12-07 发生过一次整体更名升级**。你在实机操作和阅读厂商旧文档/PDF 时，会同时看到两代命名体系：

| 维度 | NVIDIA CUDA（你的熟悉心智） | **本机现役新栈（TokenForce / TTCU 4.1.11）** | 旧栈 / 厂商旧 PDF 常见（Enflame / GCU TopsRider） |
| :--- | :--- | :--- | :--- |
| 硬件抽象名 | GPU / CUDA | **TTCU** / TokenTurbo（卡型显示 `Lanai L460`，PCI `2146:0c12`） | **GCU** / TopsRider（卡型显示 `L600` / `GCU400`） |
| 内核驱动模块 | `nvidia.ko` | **`tokenforce.ko`**（当前编译在 `5.15.0-152-generic`） | `enflame.ko`（历史版本 `1.10.35`） |
| 设备节点 | `/dev/nvidia0..7`, `/dev/nvidiactl` | **`/dev/ttcu0..7`**, **`/dev/ttcuctl`** | `/dev/gcu0..7`, `/dev/gcuctl` |
| 系统管理工具 | `nvidia-smi` | **`tfsmi`**（`/usr/bin/tfsmi`，版本 `4.1.11`） | `efsmi`（老容器内仍可见） |
| 选卡环境变量 | `CUDA_VISIBLE_DEVICES` | **`TURBO_VISIBLE_DEVICES`** | `TOPS_VISIBLE_DEVICES` |
| PyTorch 后端 | `torch.cuda` | **`torch_ttcu` / `torch.ttcu`** | `torch_gcu` / `torch.gcu` |
| 集合通信后端 | `nccl` | **`tfccl`** | `eccl` |
| 性能分析工具 | `nsys` / `ncu` | **`turboprof`**（在 `vllm_ttcu_030` 容器内） | `topsprof`（在旧 GCU 容器内） |
| vLLM 插件与镜像 | `vllm` (CUDA) | `vllm-ttcu 0.30.0`（镜像 `vllm_ttcu_030:20261130-fixed`） | `vllm-gcu 0.26.0`（镜像 `yidian_vllm_026_l600:v2`） |
| 校验与排错套件 | `dcgmi` / `nvidia-bug-report.sh` | **`tfsmt`** / **`tokenforce-bug-report.sh`** / **`tokenforce-debugdump`** | `efsmt` / `enflame-bug-report.sh` / `enflame-debugdump` |

> **铁律（避坑）**：宿主机内核驱动与容器内用户态栈**必须同代匹配**！
> - 本机宿主机已升级到 **`tokenforce.ko 4.1.11`**（提供 `/dev/ttcuctl` 和 `/dev/ttcu0..7`），应配合 **`vllm_ttcu_030:20261130-fixed`** 使用。
> - 厂商 PDF 里提到的 **`yidian_vllm_026_l600:v2`** 属于老栈 GCU 镜像，启动时会寻找 `/dev/gcuctl`；直接在现役 TTCU 驱动宿主机上运行会报 `open gcuctl failed`。

---

## 1. 日常看卡与监控命令对照（`nvidia-smi` 家族）

| 常见场景 | NVIDIA 命令 | **本机现役新栈（TTCU / `tfsmi`）** | 旧栈 / 旧脚本（GCU / `efsmi`） | 备注与说明 |
| :--- | :--- | :--- | :--- | :--- |
| **总览所有卡状态**（显存/温度/功耗/进程） | `nvidia-smi` | `tfsmi` | `efsmi` | 若报 `TOKENFORCE driver is not loaded`，先核对内核版本（见部署手册第 0 步） |
| **持续刷新监控** | `watch -n 1 nvidia-smi` | `watch -n 1 tfsmi` | `watch -n 1 efsmi` | 每秒刷新总览面板 |
| **列出所有卡及编号** | `nvidia-smi -L` | `tfsmi -L` | `efsmi -L` | 列出所有 TTCU 与 DRS 实例 |
| **查看指定卡（如 0 号卡）** | `nvidia-smi -i 0` | `tfsmi -i 0` | `efsmi -i 0` | `-i` 支持单卡或指定索引 |
| **周期输出硬件指标**（功耗/温度/利用率/显存） | `nvidia-smi dmon` | `tfsmi dmon` | `efsmi dmon` | 默认 1 秒周期；详情见 `tfsmi dmon -h`（需驱动已加载） |
| **周期输出进程占卡情况** | `nvidia-smi pmon` | `tfsmi pmon` | `efsmi pmon` | 查看各卡上占用的 PID、显存与利用率 |
| **查询详细显存（HBM）信息** | `nvidia-smi -q -d MEMORY` | `tfsmi -q -d MEMORY` | `efsmi -q -d MEMORY` | 可加 `-i 0` 和 `--json-format` 方便脚本解析 |
| **查询详细温度 / 功耗 / 电压** | `nvidia-smi -q -d TEMPERATURE,POWER` | `tfsmi -q -d TEMP`<br>`tfsmi -q -d POWER`<br>`tfsmi -q -d VOLT` | `efsmi -q -d TEMP` / `POWER` | `-q -d` 支持的字段：`CLOCK`, `POWER`, `DRIVER`, `DEVICE`, `FIRMWARE`, `PCIE`, `MEMORY`, `TEMP`, `VOLT`, `USAGE`, `CABLE`, `ECC`, `MCM`, `RMA`, `ERROR`, `CHIPVER` |
| **查询驱动与固件版本** | `nvidia-smi -q \| grep -E "Driver\|VBIOS"` | `tfsmi -q -d DRIVER`<br>`tfsmi -q -d FIRMWARE` | `efsmi -q -d DRIVER` / `FIRMWARE` | 也可运行 `tfsmi --env` 查看环境全貌 |
| **查询硬件错误 / ECC 状态** | `nvidia-smi -q -d ECC` | `tfsmi -q -d ERROR`<br>`tfsmi -q -d ECC` | `efsmi -q -d ERROR` / `ECC` | 注：Lanai 设备不支持运行时切换 ECC 模式 |
| **查询卡间互联拓扑** | `nvidia-smi topo -m` | `tfsmi topo`<br>`tfsmi --ptopo`<br>`tfsmi ttculink` | `efsmi topo`<br>`efsmi gculink` | `topo` 看拓扑矩阵，`--ptopo` 看 PCIe 父链，`ttculink` 看卡间高速链路 |
| **软复位故障卡**（卡挂死时替代重启） | `nvidia-smi --gpu-reset -i 0` | `tfsmi -r -i 0 -y` | `efsmi -r -i 0 -y` | 需先杀掉该卡所有占用进程；高危操作请谨慎使用 |
| **设置 / 还原功耗上限（W）** | `nvidia-smi -pl 400 -i 0` | `tfsmi -pl 400 -i 0`<br>`tfsmi -pl 0 -i 0`（恢复默认） | `efsmi -pl 400 -i 0` | 重启或重载驱动后失效 |
| **查看 / 锁定 / 还原计算频率** | `nvidia-smi -lgc <min,max>`<br>`nvidia-smi -rgc` | `tfsmi -qsc`<br>`tfsmi -lgc 100`<br>`tfsmi -rgc` | `efsmi -lgc` / `-rgc` | `-lgc` 按标称频率百分比锁定（如 `75` / `100`）；另支持 `-bm on\|off` 开启/关闭 Boost 模式（会触发 FLR） |
| **设备虚拟化 / 算力切分** | `nvidia-smi mig ...` | `tfsmi drs` / `tfsmi mlop`<br>`TtcuSriovMgr` | `efsmi drs`<br>`GcuSriovMgr` | DRS / MLOP / SR-IOV 切分管理 |
| **查看版本与整机软硬件清单** | `nvidia-smi` + `nvcc -V` | `tfsmi -v`<br>`topsinfo` | `efsmi -v`<br>`topsinfo` | `topsinfo` 即使驱动未加载也能列出 PCIe 卡与已安装包 |
| **查 PCIe 总线上的卡** | `lspci -nn \| grep -i nvidia` | `lspci -nn \| grep 2146:0c12` | `lspci -nn \| grep -iE "1e36\|2146\|accel"` | 本机 8 张 L600/Lanai L460 的 PCI ID 均为 `[2146:0c12]` |
| **查看驱动内核模块状态** | `lsmod \| grep nvidia` | `lsmod \| grep tokenforce`<br>`modinfo tokenforce` | `lsmod \| grep enflame` | 确认内核模块是否已正常加载及 `vermagic` |

---

## 2. 显存排查与残留进程清理

在燧原上跑 `vllm serve`（尤其是多卡 TP=8 或 DP=8+EP=8）时，如果进程异常退出，常会留下 **孤儿 `VLLM::EngineCore` / `VLLM::Worker` 进程**占住 HBM 不释放。

| 操作 | NVIDIA 习惯做法 | 本机（TTCU / vLLM）推荐命令 |
| :--- | :--- | :--- |
| **查谁在占卡** | `nvidia-smi` 看最下方 Processes 表 | `tfsmi` 或 `tfsmi pmon`<br>也可直接查设备句柄：`fuser -v /dev/ttcu* 2>/dev/null` |
| **优雅 / 强制清理 vLLM 进程树** | `pkill -9 -f "vllm serve"` | 见下方一键清理块（需连同孤儿 `VLLM::EngineCore` / `VLLM::Worker` 和 `resource_tracker` 一起杀） |
| **清理编译缓存**（改参数重启前强烈建议） | `rm -rf ~/.cache/vllm/torch_compile_cache/*` | `rm -rf /root/.cache/vllm/torch_compile_cache/*` |

**本机实测验证的彻底清进程模板（在容器内执行）**：

```bash
# 1. 清理 vllm serve 及多卡 worker / 孤儿进程
for pid in $(ps -eo pid,args | grep -E "VLLM::|vllm serve|multiproc_executor" | grep -v grep | awk '{print $1}'); do
  echo "Killing PID $pid"
  kill -9 "$pid" 2>/dev/null || true
done
pkill -9 -f "[r]esource_tracker" 2>/dev/null || true

# 2. 清理 torch_compile 缓存，避免上次图捕获缓存干扰新参数
rm -rf /root/.cache/vllm/torch_compile_cache/*

# 3. 宿主机或容器内确认 8 卡显存已归零
tfsmi -q -d MEMORY | grep -E "TTCU|Used Size|Total Size"
```

---

## 3. Docker 容器挂载与设备透传对照

| 维度 | NVIDIA Container Toolkit | **本机现役新栈（TTCU 4.1.11）** | 旧栈 / PDF 示例（GCU 1.10.35） |
| :--- | :--- | :--- | :--- |
| **设备透传方式** | `--gpus all` 或 `--device nvidia.com/gpu=all` | **`--privileged` + 显式映射全部 `/dev/ttcu*` 设备节点**（见下方） | `--privileged`（或显式映射 `/dev/gcuctl` + `/dev/gcu0..7`） |
| **网络与共享内存** | `--network host --ipc host --shm-size 100g` | **`--network host --ipc host --shm-size 100g`**（完全一致） | `--network host --ipc host --shm-size 100g` |
| **容器内自检卡数** | `nvidia-smi -L \| wc -l` | `ls /dev \| grep -c ttcu`（**应为 `9`**，即 8 卡 + `ttcuctl`）<br>`python3 -c "import torch, torch_ttcu; print(torch.ttcu.device_count())"`（**应为 `8`**） | `ls /dev \| grep -c gcu`（应为 `9`）<br>`python3 -c "import torch, torch_gcu; print(torch.gcu.device_count())"`（应为 `8`） |

> **关键踩坑提醒（本机已踩过）**：
> 1. **`--privileged` 不会自动在已创建容器里补出 `/dev/ttcu*`！** 如果宿主机启动容器时驱动还没加载，或者没有显式传 `--device`，容器里 `torch.ttcu.device_count()` 会返回 `0` 并报错 `TOKENFORCE driver is not loaded`。建容器的标准写法如下：
>
> ```bash
> docker run -itd --name glm53_ttcu \
>   --privileged --network host --ipc host --shm-size 100g \
>   --device=/dev/ttcuctl \
>   --device=/dev/ttcu0 --device=/dev/ttcu1 --device=/dev/ttcu2 --device=/dev/ttcu3 \
>   --device=/dev/ttcu4 --device=/dev/ttcu5 --device=/dev/ttcu6 --device=/dev/ttcu7 \
>   -v /data:/data -v /home:/home -v /sys:/sys \
>   -e TURBO_VISIBLE_DEVICES=0,1,2,3,4,5,6,7 \
>   vllm_ttcu_030:20261130-fixed bash
> ```
>
> 2. **切勿随意 `docker rm` 或 `docker container prune` 机上已有容器！** 机上许多基于 `qic_ubuntu_2404_gcc13` 的历史容器把 vLLM / pip 依赖装在容器可写层中，误删等于清零别人的环境。新建测试请始终使用独立的新容器名。

---

## 4. 环境变量对照表

### 4.1 基础设备与内存分配

| 用途 | NVIDIA CUDA | **本机现役新栈（TTCU）** | 旧栈（GCU） | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **指定可见卡号** | `CUDA_VISIBLE_DEVICES=0,1,2,3` | **`TURBO_VISIBLE_DEVICES=0,1,2,3`** | `TOPS_VISIBLE_DEVICES=0,1,2,3` | 在 TTCU 环境下建议 `unset TOPS_VISIBLE_DEVICES` 避免混淆 |
| **PyTorch 显存分配器配置** | `PYTORCH_CUDA_ALLOC_CONF=...` | **`PYTORCH_TTCU_ALLOC_CONF=...`** | `PYTORCH_GCU_ALLOC_CONF=...` | 默认 `native` 后端 |
| **自动把 CUDA API 映射到加速卡** | 无需 | **`TTCU_AUTOPATCH=1`** | 代码中 `import torch_gcu.transfer_to_gcu` | 兼容未改写 `.cuda()` 的第三方脚本 |
| **启用 int64/uint64 算子支持** | 原生支持 | `TTCU_ENABLE_INT64_AND_UINT64=1` | — | 按需开启 |

### 4.2 集合通信与跨机 RDMA

| 用途 | NVIDIA CUDA | **本机现役新栈（TTCU / `tfccl`）** | 旧栈（GCU / `eccl`） | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **异步错误检测开关** | `TORCH_NCCL_ASYNC_ERROR_HANDLING=0` | `TORCH_TFCCL_ASYNC_ERROR_HANDLING=0`（或框架默认） | `TORCH_ECCL_ASYNC_ERROR_HANDLING=0` | 长加载 / 调试期避免误判超时 |
| **通信算法 / 日志** | `NCCL_ALGO` / `NCCL_DEBUG=INFO` | `TFCCL_*` / `VLLM_TTCU_NET_CONFIG` | `ECCL_ALGO=Ring` | — |
| **RoCE / UCX 网卡与传输**（PD 分离） | `UCX_NET_DEVICES=mlx5_0:1,...`<br>`UCX_TLS=rc_mlx5,ud_mlx5`<br>`UCX_IB_TRAFFIC_CLASS=162` | **完全一致**（由 Mellanox CX-7 + OFED 驱动提供） | **完全一致** | 注意容器重启后 `mlx5_bond_N` 编号可能漂移，务必按 IP 核对 `rdma link` |

### 4.3 vLLM 推理常用专用环境变量（本机 `vllm_ttcu_030` 已核验）

| 环境变量 | 所属栈 | 作用说明 |
| :--- | :--- | :--- |
| `VLLM_ENGINE_READY_TIMEOUT_S=7200` | 通用 / TTCU | 大模型 704 GB 权重加载 + 图捕获耗时长（5–7 分钟），避免默认 600s 超时退出 |
| `VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=999999999` | 通用 / GCU / TTCU | 防止长上下文或首次编译阶段被判定执行超时 |
| `VLLM_ENABLE_V1_MULTIPROCESSING=1`<br>`VLLM_WORKER_MULTIPROC_METHOD=spawn` | TTCU vLLM 0.30 | TTCU 多进程 Worker 推荐以 `spawn` 方式拉起 |
| `VLLM_TTCU_RANK_LOG_PATH=/path/to/logs` | TTCU (`vllm_ttcu`) | 按 Rank 拆分输出日志，排错多卡挂死必备 |
| `VLLM_TTCU_DEEPEPHT_USE_LOCAL_ID=1` | TTCU (`vllm_ttcu`) | DeepEP High-Throughput 模式使用本地卡 ID（默认 `1`） |
| `VLLM_TTCU_PD_FIRST_TOKEN_FROM_P`<br>`VLLM_TTCU_NIXL_ENABLE_FIRST_TOKEN_REUSE` | TTCU PD 分离 | P/D 首 Token 复用开关，Proxy 与 D 端需同步开或同步关 |
| `VLLM_TTCU_ENABLE_NIXL_BLOCK_MERGE_TRANSFER` | TTCU PD 分离 | NIXL KV 块合并传输优化 |
| `VLLM_NIXL_ABORT_REQUEST_TIMEOUT=480` | TTCU PD 分离 | NIXL KV 传输异常中止超时（秒） |
| `VLLM_GCU_ENABLE_PARALLEL_COMPUTE=1`<br>`VLLM_GCU_DEEPSEEK_FUSION=1`<br>`VLLM_GCU_ENABLE_SEQUENCE_PARALLEL=1` | 旧栈 GCU (`vllm_gcu 0.26`) | 仅在旧栈 `yidian_vllm_026_l600:v2` / `server_dp8ep8.sh` 下生效 |
| `HF_HUB_OFFLINE=1`<br>`TRANSFORMERS_OFFLINE=1` | 通用（重要！） | 机房无法直连 HuggingFace，强制离线避免反复重试卡死启动 |

---

## 5. PyTorch 与分布式代码迁移对照

| 代码写法 | NVIDIA CUDA | **本机现役新栈（TTCU）** | 旧栈（GCU） |
| :--- | :--- | :--- | :--- |
| 导入设备扩展 | 内置 | `import torch, torch_ttcu` | `import torch, torch_gcu` |
| **一键自动迁移**（不改业务代码） | — | `from torch_ttcu import transfer_to_ttcu` | `from torch_gcu import transfer_to_gcu` |
| 设备字符串 | `"cuda"` / `"cuda:0"` | `"ttcu"` / `"ttcu:0"` | `"gcu"` / `"gcu:0"` |
| 张量/模型上卡 | `x.cuda()` / `model.to("cuda")` | `x.ttcu()` / `model.to("ttcu")` | `x.gcu()` / `model.to("gcu")` |
| 查询卡数与可用性 | `torch.cuda.is_available()`<br>`torch.cuda.device_count()` | `torch.ttcu.is_available()`<br>`torch.ttcu.device_count()` | `torch.gcu.is_available()`<br>`torch.gcu.device_count()` |
| 显存统计 | `torch.cuda.memory_allocated()`<br>`torch.cuda.max_memory_allocated()` | `torch.ttcu.memory_allocated()`<br>`torch.ttcu.max_memory_allocated()` | `torch.gcu.memory_allocated()`<br>`torch.gcu.max_memory_allocated()` |
| 同步等待 | `torch.cuda.synchronize()` | `torch.ttcu.synchronize()` | `torch.gcu.synchronize()` |
| 混合精度 AMP | `torch.cuda.amp.autocast()` | `torch.ttcu.amp.autocast()` | `torch.gcu.amp.autocast()` |
| 分布式进程组后端 | `dist.init_process_group(backend="nccl")` | `dist.init_process_group(backend="tfccl")` | `dist.init_process_group(backend="eccl")` |
| 多卡启动器 | `torchrun --nproc_per_node=8 ...` | `torchrun --nproc_per_node=8 ...`（不变） | `torchrun --nproc_per_node=8 ...`（不变） |

> **硬件行为差异提醒（本机实测记录）**：在 L600 上直接跨卡执行裸 `Tensor.copy_` 可能挂死，多卡数据交换务必通过 `torch.distributed`（`tfccl` / `eccl`）集合通信完成。

---

## 6. 性能分析（Profiling）、硬件压测与排错工具对照

| 用途 | NVIDIA 工具 | **本机现役新栈（TTCU）** | 旧栈（GCU） | 常用示例（已在本机核验） |
| :--- | :--- | :--- | :--- | :--- |
| **算子/时间线 Profiling** | `nsys profile ...`<br>`ncu ...` | **`turboprof`**（`vllm_ttcu_030` 容器内 `/usr/bin/turboprof`） | **`topsprof`**（`yidian_vllm_026_l600:v2` 容器内 `/usr/bin/topsprof`） | `turboprof --query-activities`<br>`turboprof --enable-activities operator,memcpy python3 test.py` |
| **硬件健康与压测校验套件** | `dcgmi diag` / `nvbandwidth` | **`/usr/sbin/tfsmt`**（`2.0.5.0`） | `efsmt`（`2.5.10.1`） | 硬件自检、算力/带宽验收 |
| **性能因子与环境体检** | `nvidia-smi` + 系统脚本 | **`topsenvcheck -H -G -P`**<br>`GcuPerfFactors.sh` | `topsenvcheck -H -G -P` | 检查主机 BIOS/NUMA/PCIe/设备性能因子（需 root 且驱动已加载） |
| **一键收集排错日志包**（提给厂商 FAE） | `nvidia-bug-report.sh` | **`/usr/sbin/tokenforce-bug-report.sh`** | `/usr/sbin/enflame-bug-report.sh` | `tokenforce-bug-report.sh -d /data/tmp`（指定输出到 `/data`，**不要写进根分区 `/`！**） |
| **内核态/固件快照抓包**（卡挂死深挖） | `nvidia-debugdump` | **`/usr/sbin/tokenforce-debugdump`** | `/usr/sbin/enflame-debugdump` | `tokenforce-debugdump -l` 列出设备<br>`tokenforce-debugdump -D -f /data/dump.bin` 抓取全卡快照 |
| **设备完整调试信息输出** | `nvidia-smi -q` | **`tfsmi --dic`** | `efsmi --dic` | 输出系统、驱动和设备调试信息集合 |
| **RDMA / RoCE 网络巡检** | `ibv_devinfo`, `ib_write_bw` | `ibv_devinfo`, `rdma link`, `/opt/turbo/bin/ib_write_bw` | 同左 | 本机配 8 张双口 Mellanox CX-7，与 NVIDIA 节点互通一致 |

---

## 7. 本机 30 秒只读健康巡检模板（建议每次操作前先跑一遍）

```bash
echo "=== 1. 内核与驱动（必须是 5.15.0-152-generic 且加载 tokenforce） ==="
uname -r
lsmod | grep -E "tokenforce|mlx5" | head -n 10
ls -la /dev/ttcu* 2>/dev/null || echo "[WARN] /dev/ttcu* 不存在，驱动未加载！"

echo "=== 2. 8 卡状态与显存 ==="
tfsmi || true

echo "=== 3. 磁盘空间（重点盯防 / 根分区！） ==="
df -h / /data

echo "=== 4. 运行中容器 ==="
docker ps
```

> **下一步**：请对照 [GLM5.3与DeepSeek部署复现手册.md](file:///Users/lin/Desktop/燧原/GLM5.3与DeepSeek部署复现手册.md) 按步骤恢复内核驱动、启动模型并完成冒烟与压测验证。
