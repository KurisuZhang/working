# 算能 RH12 与燧原 L600 异构 PD 分离可行性研究与推进方案

> 基于算能 RH12（Prefill）与燧原 L600（Decode）各自与 NVIDIA H200 联调 GLM-5.3 的实测基线，评估双方直接对接的工程可行性，系统梳理直连卡点与软硬件基线对齐清单，并制定从功能跑通到性能压测的落地路径。

**核心判断**：算能做 Prefill、燧原做 Decode 在工程上完全可行，但**成败不在网卡带宽，而在“KV Cache 字节级 ABI”、“RoPE 通道排布”与“传输引擎收敛”**。双方已分别在 GLM-5.3 官方 FP8 权重下与 H200 完成异构 PD 闭环；当前首要工作不是急于调通 RDMA，而是锁定 `fp8_ds_mla` 排布与 LMCache 0.5.6 协议，先借共享文件系统（`FSConnector`）跑通零乱码推理，再切入 Mooncake 逐层 RDMA 流水与 2P1D 配比压测。

## 一、可行性前提与两阶段演进架构

### 1.1 独立联调基线：底层兼容性已验证过半

现有两份内部实测报告提供了关键工程前提：

- **算能侧（Prefill）**：2026 年 10 月底跑通 **1 柜 RH12（P）+ 1 台 8 卡 H200（D）** 的 GLM-5.3 分离推理。
- **燧原侧（Decode）**：同期跑通 **1 台 8 卡 H200（P）+ 1 台 8 卡 L600（D）** 的 GLM-5.3 精度与性能测试，且校验了官方 FP8 权重的 SHA256 一致性。

双方均能与标准 NVIDIA H200 正常交换 GLM-5.3 的 KV Cache，说明**底层模型结构与词表不存在不可逾越的兼容壁垒**。但当中间的 H200 被移除、算能与燧原直接握手时，两套各自向 CUDA 生态靠拢的软件栈会立刻暴露出四类工程断层：**KV Cache 格式与 RoPE 排布未对齐**、**传输引擎分叉（Mooncake vs NIXL + peermem）**、**vLLM / LMCache 版本跨度**，以及**算能 PP4 逐层发送与燧原单机 8 卡接收的拓扑不对称**。

### 1.2 两阶段异构 PD 演进架构

为降低跨芯片联调排障复杂度，整体采用**“先解耦网络验格式，再切入 RDMA 拼性能”**的两阶段架构：

![分两阶段跨越异构断层：先借共享盘解耦网络验证 KV 格式，再切换 Host DDR 经 RoCE v2 逐层直传](images/01_architecture_two_stage.jpg)

- **Phase 1（功能跑通，上路）**：启用 LMCache 的 `FSConnector`，通过共享 POSIX 磁盘（NFS / 并行文件系统）完成跨芯片 KV 读写，彻底剥离 RDMA、网卡与驱动变量，先证明“算能算出的 KV 燧原能无乱码续写”。
- **Phase 2（性能优化，下路）**：回归算能已验证的逐层流水路径，经双方 Host DDR Pinned Memory 与 400G 无损 RoCE v2 交换机高速直传，并叠加 Prefix Cache 与 MTP=3 压测。

## 二、性能与 P/D 配比测算：单柜 RH12 仅覆盖单台 L600 约六成吞吐

### 2.1 前缀缓存命中率与 P/D 供需缺口

在燧原 L600 的 Agent 72k 压测中（72,000 系统提示 + 8,000 问题 + 1,000 输出，前缀命中率约 89%，SLO 要求 `p90 TTFT ≤ 5,000 ms` 且 `p90 TPOT ≤ 30 ms`），开启 MTP=3 后单台 8 卡 L600 可扛住 **104 并发**，输出吞吐达 **3,262.04 tok/s**（同构 H200 1P1D 基线 3,831 tok/s 的 **85.1%**），此时需要 Prefill 侧持续供给 **271,829 tok/s** 的输入吞吐。

反观算能 RH12 的 Prefill 实测：

| 算能 RH12 测试场景（单柜 PP4） | 前缀命中率 | 单柜 Pre-TPS | 占单台 L600 需求（271.83k tok/s）比例 |
| :--- | :---: | :---: | :---: |
| 基线无缓存（当前 / 11–12 月 Gen5 优化后） | 0% | 18.35k–23.60k（优化后 ~25k）tok/s | 6.8%–9.2% |
| Batch1-128K / Batch1-64K | 90% | 134.75k / 136.24k tok/s | 49.6% / 50.1% |
| Batch2-64K | 90% | 156.23k tok/s | 57.5% |
| Batch4-32K | 90% | 166.38k tok/s | 61.2% |

![90% 前缀命中下算能 RH12 单柜 Pre-TPS 跃升至 134.75k–166.38k tok/s](images/02_prefix_cache_speedup.jpg)

> **原理拆解：为什么 90% 前缀命中提速 6.76× 而不是 10×？**
> - **0% 命中时**：64,000 个 token 全部从头前向计算，耗时约 **3.18 s**（`64,000 ÷ 3.18s ≈ 20.15k tok/s`）。
> - **90% 命中时**：前 **57,600 个 token**（Agent 固定系统提示词与工具定义）的 KV Cache 直接复用，仅计算剩余 **10%（6,400 个新 token）**。
> - **实际提速 6.76×（耗时 0.47 s）而非 10×**：差额来自两笔省不掉的固定开销——一是计算新 token Attention 时仍须将 57,600 个历史 KV 读回芯片扫描；二是 PP4 跨机通信与 LMCache 搬运时间不会按 10 倍同比例缩减。

![90% 前缀命中使算能 RH12 预填充吞吐暴涨 6–7 倍，但单柜仍仅覆盖单台 L600 需求的 50%–61%](images/03_rh12_pretps_vs_l600.png)

**配比结论**：在 90% 前缀命中场景下，1 柜 RH12 仅能喂饱单台 8 卡 L600 约 **50%–61%** 的输入需求；性能压测阶段需规划 **2P1D**（2 柜 RH12 配 1 台 8 卡 L600）以跑满 L600 的 3,262+ tok/s 吐字能力。

### 2.2 燧原 L600 投机解码弹性边界（MTP=3 vs MTP=2）

燧原 L600 的有效吞吐高度依赖投机解码深度。开启 **MTP=3**（accept length 3.85，接受率 94.90%）相比 **MTP=2**（accept length 2.92，接受率 96.23%），每步多吐出约 0.93 个有效 token，成功将 `p90 TPOT` 压在 30 ms 红线以下：

- **MTP=2**：104 并发时 `p90 TPOT` 飙升至 **34.0 ms** 触发 SLO 失败，最大合规并发仅 96（输出吞吐 **2,849.97 tok/s**）。
- **MTP=3**：104 并发时 `p90 TPOT` 稳守 **28.12 ms**，输出吞吐推高至 **3,262.04 tok/s（+14.5%）**。

![开启 MTP=3 将燧原 L600 满足 SLO 的最大并发从 96 推高至 104，输出吞吐比 MTP=2 提升 14.5%](images/04_l600_mtp3_vs_mtp2.png)

## 三、软硬件基线对照与全流程 10 项核心卡点

本节按工程优先级（🔴 极高/高 → 🟡 中等 → 🟢 可控）将双方软硬件基线差异与全流程 10 项核心卡点一一融合，结合 [LMCache 兼容性规范](https://docs.lmcache.ai/getting_started/compatibility.html) 与 [vLLM KV Cache 内存布局机制](https://hiraditya.github.io/posts/the-kv-cache-has-no-abi/) 逐维拆解，并在末尾汇总分阶段应对总表。

### 3.1 🔴 KV Cache 格式、块大小与 RoPE 排布（静默乱码红线）

> **双端基线对照**
> - **算能 RH12（P）**：报告仅注明“FP8”，未披露具体子格式、`block_size` 及 RoPE 权重排布。
> - **燧原 L600（D）**：支持 `fp8_e4m3` 或 `fp8_ds_mla`（H200 联调采用 `fp8_ds_mla`）；`block_size` 256 最优，支持 64 / 128。

![KV Cache 字节级 ABI 与块大小：从算能 TPU DDR 私有分块到 L600 HBM3E Paged KV 的逐级转换](images/08_abi_row_major.jpeg)

#### 卡点 1：KV Cache 字节级 ABI 与块大小

同名“FP8”背后隐藏着完全不同的内存布局。燧原采用 [vLLM](https://docs.vllm.ai/en/stable/configuration/engine_args/) 的 `fp8_ds_mla`，据 [KV Cache ABI 剖析](https://hiraditya.github.io/posts/the-kv-cache-has-no-abi/)，二者错位**不会报错，只会静默吐乱码**。

- **端到端字节转换链路**：
  1. `TPU DDR (Sophgo)` ↔ `TPU Tiled`：算能私有分块 KV 存于芯片显存。
  2. `PCIe D2H` → `RHS12 Host DDR`：搬出芯片时解包（Unpack），拉平为连续的 `Row-Major` 字节流。
  3. `RoCE / Disk` → `L600 Host DDR`：按约定 FP8 编码经共享盘（Phase 1）或 400G RoCE v2（Phase 2）送达燧原主机内存，此处是检验 ABI 是否一致的分水岭。
  4. `PCIe H2D` → `L600 HBM3E`：仅当字节布局完全对齐，才能正确写入燧原 144 GB HBM3E 的 PagedAttention 显存池。
- **典型错位示例**：`fp8_ds_mla` 每 1 个 token 固定占 **656 B**（512B FP8 Latent + 16B 内嵌 Scale + 128B BF16 RoPE）；若算能实际输出 `fp8_e4m3`（576 B 且 Scale 独立存放），或 `block_size` 一端 256、另一端 64，燧原读入的全部是错位字节。
- **适配解法**：Phase 0 书面锁定 `fp8_ds_mla`（656 B/tok）与统一 `block_size`（优先 256），并用单 Prompt 离线 `.pt` dump 交叉加载校验；必要时先退回 BF16 排查。

#### 卡点 2：RoPE 位置编码权重通道排布（Interleaved vs NeoX）

即便模型权重 SHA256 完全一致，不同厂商算子库在加载权重时，仍可能对位置编码（RoPE）做不同的权重通道离线重排（见上图右上角示意）。

- **典型错位示例**：同构机器上 Q 与 K 使用同一套重排规则，误差相互抵消；跨芯片时若算能按奇偶交错（Interleaved，`[r0, i0, r1, i1]`）算 K，燧原按前后半区拼接（NeoX，`[r0, r1, i0, i1]`）算 Q，点积完全错位，**同样无报错但 100% 吐乱码**。
- **适配解法**：在 Phase 0 离线比对算能导出 KV 与燧原自算 KV 的 Tensor 余弦相似度（要求 > 0.995），第一时间暴露排布差异。

### 3.2 🔴 KV 传输引擎与跨机路径（最大架构分叉）

> **双端基线对照**
> - **算能 RH12（P）**：`mooncake-transfer-engine 0.3.14`；走 `TPU DDR → Host DDR → D Host DDR → D HBM` 逐层传输。
> - **燧原 L600（D）**：`nixl-cu12 0.10.1` + `peermem` 支持（GPU-Direct 路线，不支持 TPU）。

![KV 传输引擎分叉与两阶段收敛路径：统一 LMCache 0.5.6，先 FSConnector 后 Mooncake](images/11_lmcahce_mooncake.jpeg)

#### 卡点 3：传输引擎分叉与“硬盘存 KV”正确选型

算能的 Mooncake 与燧原的 NIXL + peermem 无法直接对话，且跨厂商无法走 GPU Direct `peermem`。厘清软件栈四层分工后，收敛路径非常明确：

- **推理引擎层（`vLLM`）**：负责模型计算，产出与消费 KV。
- **缓存管理层（`LMCache 0.5.6`）**：负责“物流调度”——切块、生成取件码（Hash Key）、决定落盘或发往远端。
- **传输引擎层（`FSConnector` / `Mooncake` / `NIXL`）**：负责“实际搬运与协议”——操作磁盘或网卡搬运字节。
- **物理介质层（`NFS 共享盘` / `RoCE v2`）**：底层数据通路。
- **适配解法**：
  - **Phase 1（共享盘选型）**：切忌误用单机版 `local_disk`，必须启用 [LMCache 文件系统后端（FSConnector）](https://docs.lmcache.ai/zh_CN/kv_cache/storage_backends/fs.html) 挂载同一共享目录（如 `/mnt/shared_kv`）并开启 `save_chunk_meta`（附带形状元数据）。
  - **Phase 2（传输收敛）**：推荐燧原侧接入 [Mooncake Store](https://blog.lmcache.ai/en/2026/05/26/when-open-source-meets-open-source-a-joint-effort-between-lmcache-and-mooncake/) 或评估 [NIXL-Mooncake 插件](https://github.com/kvcache-ai/Mooncake)。

### 3.3 🔴 硬件形态、并行拓扑与路由调度

> **双端基线对照**
> - **算能 RH12（P）**：1 柜 = 4 台 RHS12 服务器，**PP4 流水线并行**（按网络层竖切，各机只传自己负责的层）。
> - **燧原 L600（D）**：单台 8 卡 **TP=8**（144 GB HBM3E/卡，3.6 TB/s，ESL 700 GB/s Full Mesh）；MLA Latent 共享，每张卡均需 100% 完整的 64 层 KV。

![数据面拓扑与 4 处卡点：Sophgo PP4 异步写入 L600 Host DDR，再经 PCIe 与 ESL 700 GB/s 广播至 8 卡](images/09_Hardware_Form.jpeg)

#### 卡点 4：PP4 到单机 8 卡的跨机拼图、卡间广播与路由同步

- **数据面四处卡点（对应上图红标 ①–④）**：
  - **红标 ①（左→中网口）**：Mooncake 与 NIXL 协议不通，数据无法进入 `L600 Host DDR`（由卡点 3 收敛解决）。
  - **红标 ②（`L600 Host DDR` 入口）**：4 台不同 IP 的 RHS12 异步乱序写入 `L1–16`、`L17–32`…，若 `L1–16` 刚到就放行，燧原读后续层会直接报错或卡死。须统一 `chunk key` 与 `layer_id` 索引，并设“等 L64 写完才开跑”的同步屏障。
  - **红标 ③（`Host DDR → 8 卡` 搬运口）**：`TP=8` 下 8 个 Worker 若各自独立走 PCIe 从 Host DDR 读取 100% KV，同一份数据会走 PCIe 搬 **8 遍**，瞬间打爆 PCIe 并触发跨 NUMA 掉速。Phase 1 允许各自读先跑通；Phase 2 须优化为**按 NUMA 绑核 + 少量 PCIe 进卡后走 ESL 700 GB/s 全互联卡间广播**。
  - **红标 ④（落入 `GPU 0~7` 显存）**：`KVConnector` 须将 Host DDR 中的连续字节流精准切块，塞入 L600 144 GB HBM3E 的 **PagedAttention 碎片化页表（`block_size=256`）**，且逐字节满足 656B `fp8_ds_mla` 与 RoPE 约束。

![控制面调度原理：PD Router 接收 RHS12 #4 完成信号后通知 8 卡 L600 从 LMCache Pool 拉取](images/06_pp4_to_8gpu_router.jpg)

- **控制面路由调度（上图）**：借助 [PD Router](https://docs.lmcache.ai/mp/disaggregated_prefill.html) 明确三件事——4 台机按 `layer_id` 准确入池、由最后一级（RHS12 #4，L49–64）上报写完信号触发 L600 开跑、提前约定**第 1 个字（First Token）由算能吐出还是燧原重采**。Phase 1 先跑整请求同步等待，Phase 2 再开逐层异步流水线（Layer-wise Pipeline）。

### 3.4 🟡 推理框架、缓存层与 Tokenizer 协议

> **双端基线对照**
> - **算能 RH12（P）**：`vLLM 0.19` + `LMCache 0.5.6`（`LMCache-TPU` 定制分支）。
> - **燧原 L600（D）**：`vLLM 0.26.0` + `LMCache 0.5.5`（H200 联调曾使用 SGLang 压测工具）。

![软件栈与缓存层核心卡点：vLLM 版本差、LMCache 哈希键、厂商定制分支与 Router/压测口径](images/10_software_stack.jpeg)

#### 卡点 5：推理框架、LMCache 协议版本与厂商定制分支

双端不必强求底层 vLLM 版本完全同号，但必须消除图中 4 处红标代表的跨层协议漂移：

- **红标 ①（vLLM 0.19 vs 0.26.0）**：跨 7 个小版本，`KVConnector` 接口与内置 Tokenizer 行为易漂移。
- **红标 ②（LMCache 0.5.6 vs 0.5.5）**：若两版本哈希种子或序列化 Header 多出一个字段，同一句提示词算能写出 `chunk_ab12`、燧原去查 `chunk_cd34`，缓存命中率直接归零。
- **红标 ③（`LMCache-TPU` 定制分支）**：需核查算能定制分支是否修改了原生 chunk key 生成规则或元数据格式。
- **红标 ④（Router 参数与压测工具）**：需统一上层 PD Router 透传字段与压测客户端，避免 SGLang / vLLM 请求参数语义不一致。
- **适配解法**：双端强制锁定 **LMCache 0.5.6** 及一致的 chunk key 哈希算法；长期评估算能侧升级 vLLM 并固化跨版本 Connector 回归测试。

#### 卡点 6：Tokenizer、对话模板与控制面协议一致

异构双端运行不同版本 vLLM 时，极易夹带不同版本的 `transformers` 或 `tokenizers`，导致 Special Token 切分或对话模板出现 1 个 token 的偏差。

- **典型错位示例**：同一段输入若算能分词得 1,024 个 token、燧原得 1,025 个 token，不仅两端 LMCache 块哈希彻底失配，燧原还会从错位的 `position_id` 续写，导致回答莫名截断或重复。
- **适配解法**：Phase 0 校验双端 `tokenizer.json`、对话模板及固定测试集 Token ID 序列完全一致。

### 3.5 🟡 400G RoCE v2 物理组网与双路 NUMA 亲和性

> **双端基线对照**
> - **算能 RH12（P）**：每台 RHS12 配 2 张 RDMA 网卡（整柜 8 张），接入 400G 交换机。
> - **燧原 L600（D）**：8 × 400 Gb/s（2×200G 双端口）RoCE v2，每卡 1 张，开启 PFC/ECN 无损流控。

#### 卡点 7：400G 拆 2×200G 物理排雷与双路 NUMA 绑定

跨芯片 RDMA 必须经由双方 Host DDR 中转。物理网络从 400G 拆分到 2×200G，再到主机内双路 CPU 内存写入，共有两层隐蔽瓶颈：

- **物理层与交换机配置（400G 拆 2×200G 排雷）**：
  1. **通道制式与 RS-FEC 对齐**：400G 拆 2×200G 分 **4×50G PAM4（QSFP56）** 与 **2×100G PAM4（QSFP112）** 两种制式；须核对交换机 Breakout 配置、1 分 2 线缆（DAC/AOC）与燧原网卡接口制式完全一致，且双端 RS-FEC 模式匹配，防止插上不亮灯或频繁闪断。
  2. **防范 `400G → 200G` 降速拥塞**：若算能侧为单口 400G 直接向燧原单口 200G 高并发灌 KV，交换机出口缓存会瞬间打满；极度依赖精准的 **ECN 提前降速 + PFC 反压**（若算能侧同为 200G 对等速率会更稳）。
  3. **16 个 200G 子口防漏配与多轨道路由**：1 分 2 后燧原 8 卡变为 **16 个独立 200G 逻辑子口**（如 `Eth1/1/1`、`Eth1/1/2`），须确认全部 16 个子口均统一下发相同 **MTU（4200/9000）+ PFC + ECN** 模板，并在 OS 内做好 Multi-Rail 子网划分或策略路由，避免流量挤爆单口 `eth0`。
  4. **L1 亮灯后裸测验收**：依次验证双方 RoCE v2 制式与 `gid_index`，`ib_write_bw` 裸测须跑满 **180+ Gb/s 且零丢包**。
- **主机双路 NUMA 亲和性**：燧原服务器配 2 颗 Xeon 6530P（NUMA 0 / NUMA 1）。若插在 CPU 0 的网卡把 KV 写入 CPU 1 内存，数据被迫绕道跨 CPU 的 UPI 总线，实测带宽直接腰斩；必须将网卡、Host DDR 缓冲区与对应 L600 卡绑定在同一 NUMA 域内。

![双路 CPU NUMA 亲和性与 RoCE 路径原理图：Local Path vs Cross-NUMA](images/07_numa_roce_affinity.jpg)

### 3.6 🟢 模型权重、特性联动与压测口径

> **双端基线对照**
> - **算能 RH12（P）**：GLM-5.3 官方 FP8 权重；原报告采用固定 Batch1/2/4 与人造前缀命中率压测。
> - **燧原 L600（D）**：GLM-5.3 官方 FP8 权重（SHA256 与 H200 校验一致）；原报告采用 `sglang.bench_serving 0.5.19` 跑 Agent 72k 压测。

#### 卡点 8：MTP=3 投机解码与 90% 前缀缓存联动

燧原吞吐强依赖 **MTP=3（+14.5%）**，算能强依赖 **90% 前缀命中**。

- **潜在冲突**：MTP=3 每步盲猜 3 个字再验真（平均一步吐 3.85 字），若 Draft 头首步依赖最后一层 Hidden States 而算能只传了 KV，一开 MTP 即报错；同时 72k 公共提示词若燧原本地已有同哈希缓存，算能只需传 8k 新问题 KV，可省 **90% 跨机流量**。
- **适配解法**：Phase 1 强制关闭 MTP（=0）与 Prefix Cache 验纯通路；Phase 3 先开 Prefix Cache 核验跨机哈希复用，再开 MTP=3 核验 accept length ≈ 3.85。

#### 卡点 9：KV 生命周期、背压限流与防 OOM 回收

在 1P1D / 2P1D 持续压测中，P 侧不断往缓存池塞 KV；若 D 侧高并发排队（如算能报告中 `bs12-s100k` 出现 `5+5+2` 串行排队）或客户端超时断连，未消费的 KV 会迅速撑爆共享盘或 Host DDR。

- **适配解法**：提前约定 D 侧读完发 ACK 立即释放，并兜底 TTL（如 60 s）自动淘汰；当燧原显存水位超 **85%** 时，由 PD Router 主动对算能实施反压限流。

#### 卡点 10：统一压测口径与三段耗时埋点

两份原始报告压测口径不一，直连后若不统一标尺，无法定位瓶颈在 P、在网还是在 D。

- **适配解法**：精度统一用 `evalscope 1.12.0`，性能统一用 Agent 72k 脚本与固定 Seed；强制埋点拆解 TTFT 三段耗时（**P 计算耗时 + KV 搬运耗时 D2H/RDMA/H2D + D 首字排队耗时**），并盯死“引擎拒绝计数 = 0”。

### 3.7 技术风险与分阶段应对总表

| 对齐维度与卡点 | 风险等级 | 核心未知项与断层 | Phase 1（功能跑通）规避策略 | Phase 2/3（性能压测）目标态 |
| :--- | :---: | :--- | :--- | :--- |
| **3.1 KV ABI & RoPE**（卡点 1、2） | 🔴 **极高** | 算能未明确 656B `fp8_ds_mla`、`block_size` 及 RoPE 排布 | 单 Prompt 离线 `.pt` dump 交叉加载与余弦校验（> 0.995）；必要时退回 BF16 | 双端锁定 `fp8_ds_mla` + `block_size=256` + 统一 RoPE 排布 |
| **3.2 KV 传输引擎**（卡点 3） | 🔴 **高** | 算能用 Mooncake 0.3.14；燧原用 NIXL 0.10.1 + peermem | 绕开两者，双端统一启用 LMCache `FSConnector` 挂载共享盘 | 燧原接入 Mooncake Transfer Engine，或验证 NIXL-Mooncake 插件 |
| **3.3 PP4 → 8 卡拓扑**（卡点 4） | 🔴 **高** | 4 机异步拼图、L64 同步屏障、首字归属与 8 卡 PCIe 拥堵 | 单并发整请求同步等待，允许 8 卡各自读 Host DDR | 开启逐层异步流水线 + NUMA 绑核 + ESL 700 GB/s 卡间广播 |
| **3.4 软件栈与分词**（卡点 5、6） | 🟡 **中** | vLLM 0.19 vs 0.26.0；LMCache 0.5.6 vs 0.5.5；Tokenizer 偏差 | 统一 LMCache 0.5.6、对齐 `tokenizer.json` 与 chunk hash | 评估算能升级 vLLM，固化跨版本 Connector 自动化回归 |
| **3.5 RoCE 与 NUMA**（卡点 7） | 🟡 **中** | 400G→2×200G Breakout/FEC、16 子口流控与跨 UPI 掉速 | 共享盘阶段绕开网络，并行由网络运维完成线缆与子口预检 | `ib_write_bw` 跑满 180+ Gb/s 零丢包 + 全链路 NUMA 就近绑定 |
| **3.6 特性联动与口径**（卡点 8–10） | 🟢 **可控** | MTP=3 依赖、前缀复用、KV 回收背压及压测口径不统一 | 关闭 MTP（=0）与 Prefix Cache，定好 `evalscope` 与三段埋点 | 分步开启 Prefix Cache 与 MTP=3 + Router 85% 水位背压 + 2P1D 扩容 |

## 四、四阶段推进路线图与里程碑门禁

> **核心原则**：先把网络和调度从问题里剥离出去——用离线 Tensor 校验和共享盘把 KV Cache 的字节级 ABI 与 RoPE 排布锁死，再去碰 RDMA 和逐层流水线。

| 推进阶段 | 周期建议 | 核心执行事项（To-Do） | 需拉齐角色 | 阶段验收门禁（Gate） |
| :--- | :---: | :--- | :--- | :--- |
| **Phase 0：ABI 与清单对齐** | 1–2 天 | 1. 核对双方 GLM-5.3 FP8 权重 SHA256 与 Tokenizer 一致性；<br>2. 向算能书面确认 FP8 KV 格式（是否 `fp8_ds_mla`）、`block_size` 及 RoPE 排布；<br>3. 单 Prompt 离线 dump KV 交叉加载验证。 | 算能 FAE + 燧原 FAE | 燧原离线加载算能 dump 的 KV 后正常续写无乱码；Tensor 余弦相似度 > 0.995 |
| **Phase 1：共享盘功能跑通** | 3–5 天 | 1. 双端统一 LMCache 至 0.5.6；<br>2. 挂载共享目录启用 `FSConnector`（开 `save_chunk_meta`）；<br>3. 关 MTP 与 Prefix Cache，单并发 → 8 并发跑通 1P1D 全链路与 gsm8k 精度校验。 | 项目牵头人 + 双方推理工程师 | 端到端零报错；gsm8k 准确率与 H200 基线（97.27%）偏差 ≤ 1 pp，截断率 ≤ 2% |
| **Phase 2：RDMA 传输打通** | 1–2 周 | 1. 核对 400G→2×200G Breakout、RS-FEC、16 子口 PFC/ECN、MTU 与 NUMA 绑定；<br>2. 实施传输引擎收敛（推荐燧原接入 Mooncake 0.3.14）；<br>3. 启用 PP4 逐层异步传输、ESL 广播优化及 KV TTL/Router 背压保护。 | 网络运维 + 算能 + 燧原 | 跨节点 RDMA 带宽达线速 80%+（180+ Gb/s）；同负载 TTFT 显著下降、零丢包、长跑无 OOM |
| **Phase 3：性能压测与扩容** | 2–3 周 | 1. 对齐 `block_size=256` 与 Prefix Cache（验证跨机哈希复用）；<br>2. 联调开启 MTP=3（验证 accept length ≈ 3.85）；<br>3. 按统一 Agent 72k 口径拆解三段耗时压测 1P1D，规划 2P1D 冲刺 3,262+ tok/s。 | 性能测试团队 + 双方原厂 | 满足 `p90 TTFT ≤ 5,000 ms` 且 `p90 TPOT ≤ 30 ms`；拒绝计数 = 0；明确 2P1D 拐点 |

## 五、参考资料与数据来源

1. 内部实测报告：《混合 PD 推理测试报告（H200 P + L600 D.pdf）》，覆盖 GLM-5.3 FP8 精度（gsm8k / GPQA-Diamond）及 Agent 72k 性能压测数据。
2. 内部实测报告：《算能 RH12 运行 GLM5.3 模型测试报告 v1.2.0-20261119.docx》（测试时间 2026-10-29），覆盖 RH12 PP4 预填充吞吐、缓存命中曲线及后续优化计划。
3. [LMCache 官方文档 — 文件系统后端（FSConnector）](https://docs.lmcache.ai/zh_CN/kv_cache/storage_backends/fs.html)
4. [LMCache 官方文档 — vLLM and LMCache Compatibility](https://docs.lmcache.ai/getting_started/compatibility.html)
5. [LMCache 官方博客 — A Joint Effort Between LMCache and Mooncake](https://blog.lmcache.ai/en/2026/05/26/when-open-source-meets-open-source-a-joint-effort-between-lmcache-and-mooncake/)
6. [Mooncake GitHub 仓库（kvcache-ai/Mooncake）](https://github.com/kvcache-ai/Mooncake)
7. [LMCache 官方文档 — Disaggregated Prefill](https://docs.lmcache.ai/mp/disaggregated_prefill.html)
8. [vLLM 官方文档 — Engine Arguments](https://docs.vllm.ai/en/stable/configuration/engine_args/)
9. [Aditya Kumar — The KV Cache Has No ABI](https://hiraditya.github.io/posts/the-kv-cache-has-no-abi/)
