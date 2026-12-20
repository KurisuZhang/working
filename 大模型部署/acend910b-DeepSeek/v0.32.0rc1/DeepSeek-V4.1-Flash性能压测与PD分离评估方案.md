# DeepSeek-V4.1-Flash 性能压测、跨卡对比（910B vs 燧原 L600）与 PD 分离推算方案

- **编写日期**：2026-12-20（审计修订版 v2）
- **对比目标**：华为昇腾 **Atlas 800 A2 双机（16 × 910B4-1 64GB，现网生产基线）** vs **燧原 L600 单机 8 卡（8 × 144GB HBM3）**
- **测试模型**：`DeepSeek-V4.1-Flash`（910B 现网运行 `Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8`；L600 使用同款模型原生 FP8）
- **核心口径**：**80K 输入 / 1K 输出 / 90% 前缀缓存命中率（多会话独立历史型：每会话 72K 历史 + 8K 新增）**
- **SLA 目标**：**`Mean TTFT < 10s` 且 `Mean TPOT < 30ms`**（PoC 对表主判据；同步记录 P50 / P95 / P99 与 ITL 作长尾风险提示）
- **配套工具包**：[`bench-kit/`](file:///Users/lin/Desktop/work/大模型部署/acend910b-DeepSeek/v0.32.0rc1/bench-kit/README.md)

---

## 1. 910B 实机核查与全量「固定变量核对表」

经登录 `910B-1`（`10.157.64.7`）实机核查进程命令行、启动日志（`2026-12-19.log`）与实时 `/metrics`，确认当前双机 910B 线上服务已开启 **Prefix Cache**、**MTP（DSpark 投机解码）** 与 **Chunked Prefill**。

> [!IMPORTANT]
> **910B 实机关键基线事实（实测前务必知晓）**：
> 1. **线上流量状态**：核查时 `10.157.64.2` 有实时业务流量，累计输入/输出比约 `175:1`，线上 Prefix Cache 命中率约 `97.2%`，DSpark 实测 `Mean acceptance length ≈ 3.25`。正式压测前须切出**摘流独占窗口**。
> 2. **KV Cache 物理容量墙**：启动日志确认每 DP rank 可用 KV 为 `9.72 GiB / 卡` = **`1,453,056 tokens`（双机 DP2 合计 `2,906,112 tokens`）**。按每会话 80K（81,920）tokens 计算，单 DP rank 最多常驻 **~17.7 条独立 80K 会话**（双机理想分区上限约 35 条）；超过此并发将触发 LRU 淘汰，导致命中率跌破 90%。
> 3. **已知 TPOT 紧约束**：历史 [更新后测试结果](file:///Users/lin/Desktop/work/大模型部署/acend910b-DeepSeek/v0.32.0rc1/deploy-kit/更新后测试结果) 显示 `1→1024` 在并发 1 时 `Mean TPOT = 22.36 ms`，并发 8 时已升至 `32.43~32.75 ms`。80K 上下文下 910B 满足 `TPOT < 30ms` 的合规并发区间预计很窄（1~6 并发），扫点务必覆盖 `1, 2, 4, 6, 8, 12, 16`。
> 4. **硬件链路提示**：`910B-1` NPU 4 的 `roce_tx_err_pkt_num` 已由 12-04 报告的 `1` 增至 `16`（`mac_rx_fcs_err_pkt_num=52`），12-19 有过一次重启。长时压测前后建议检查 `hccn_tool -i 4 -stat -g` 及日志异常，避免硬件抖动混入性能数据。

### 1.1 跨平台固定参数与对齐核对表（下次测 910B & L600 逐项打勾）

对比原则：**业务口径与功能开关严格固定，硬件栈各自取优；同时输出「整套部署（910B 双机 16 卡 vs L600 单机 8 卡）」与「单卡归一化（每卡产出）」双视角。**

| 维度 | 参数项 | 910B 实机当前取值（已锁死） | 燧原 L600 对齐要求 | 对性能的影响与备注 |
|---|---|---|---|---|
| **核心加速开关（必对齐）** | **Prefix Cache** | **已开启**（`--enable-prefix-caching`，`block_size=128`） | **必须开启**（记录 block/page 大小；如用 SGLang 即 RadixAttention） | 决定 90% 命中率能否生效，直接影响 TTFT 与有效输入吞吐 |
| | **MTP / 投机解码** | **已开启**（`method=dspark`，`num_speculative_tokens=5`，3 层 draft，`enforce_eager=true`） | **必须开启同等 DSpark/MTP=5**；若 L600 暂不支持，须显式标注并记录接受长度差异 | 线上实测加速 ~3.25×，直接决定 TPOT 与 Decode 吞吐 |
| | **Chunked Prefill** | **已开启**（vLLM V1 默认开，`max_num_batched_tokens=8192`） | 混部基线**必须开启**；L600 专职 P 档（`pure-p-tuned`）可额外测放大 `batched_tokens` 或关闭 | 控制混部时 Prefill 对 Decode 的抢占抖动（ITL/TPOT） |
| | **Async Scheduling** | **已开启**（`--async-scheduling`） | 建议开启（引擎默认异步调度） | 隐藏 CPU 调度与 GPU/NPU 执行之间的气泡 |
| **硬件栈（允许各自取优，须如实登记）** | 硬件规格 | 2 × Atlas 800 A2（16 × 910B4-1 64GB，总 1024GB HBM） | 1 × L600 8 卡服务器（8 × 144GB HBM3，总 1152GB HBM，3.6 TB/s/卡） | 报告同时给整套对比与单卡归一化（÷16 vs ÷8） |
| | 推理引擎与版本 | `vllm-ascend:v0.32.0rc1`（vLLM 0.32.0 / CANN 9.2.1） | 登记实际引擎与精确镜像 digest（vLLM / SGLang / 燧原优化版） | 影响算子融合与调度效率 |
| | 权重精度与 KV 精度 | 权重 `W8A8`（`--quantization ascend`），KV `auto`（BF16） | 原生 `FP8`（登记权重与 KV Cache 实际 dtype，是否开启 FP8 KV） | 若 L600 开 FP8 KV Cache，容量翻倍且带宽减半，报告中须显式标注 |
| | 并行拓扑 | `DP2 / TP8 / EP16`、`flashcomm1=true`、`shared_expert_dp=true`、`HCCL_INTRA_ROCE=1` | 登记单机最优拓扑（如 TP8 / EP8 / DP 等） | 决定单步通信开销与单卡权重占用 |
| | 图捕获与卸载 | `FULL_DECODE_ONLY`（capture≤384）、`npugraph_ex=true`、`engram cpu_offload=true` | 登记图捕获开关及 Engram 表存放位置（HBM vs CPU offload） | 显著影响小并发 Decode 单步耗时 |
| **调度与边界（须对齐或登记）** | `max_model_len` | `262144`（256K） | **统一 ≥ 131072 或 262144**（确保不截断 80K+1K） | 影响位置编码与部分显存预分配 |
| | `max_num_seqs` / `mem_util` | `64`/DP（双机 128）、`0.90` | 登记实际值（建议 `max_num_seqs ≥ 64`、`mem_util` 取该卡稳定上限） | 决定排队门限与 KV 池容量 |
| | 迭代明细日志 | 910B 当前开启 `--enable-logging-iteration-details` | 910B 保持现状（或确认可关）；L600 正式压测**关闭**高频每步日志 | 每秒写 ~20 行日志有轻微 CPU 开销（约 1~3%），报告中如实记录 |
| **客户端请求口径（100% 强制锁死）** | 压测客户端 | 统一 **`vllm bench serve`**（官方纯 CPU 镜像 `v0.32.0`） | **完全同一个客户端镜像与版本** | 消除客户端计时/分词/统计分位实现差异 |
| | 采样与终止参数 | `temperature=0`，`ignore_eos=true`，`enable_thinking=false` | **100% 一致** | 防止提前 EOS 或随机采样改变 DSpark 接受率，并避免 reasoning 块干扰 TTFT |
| | 接口端点 | 默认统一 `/v1/chat/completions` + `--skip-chat-template`（也支持 `/v1/completions`） | **100% 一致** | 贴合生产对话路径与 DSpark 接受率；`--skip-chat-template` 避免客户端二次套模板 |
| | 压测数据集与顺序 | 同一份带 SHA-256 校验的 JSONL + `--disable-shuffle` + 相同并发阶梯 | **字节级完全一致** | 保证 910B 与 L600 吃完全相同的 80K 请求序列 |

---

## 2. 压测框架选型、双轨数据集与客户端部署方式

### 2.1 `vllm bench serve` vs `sglang.bench_serving` 选型结论

| 对比维度 | `vllm bench serve`（v0.32.0，**选用**） | `sglang.bench_serving` |
|---|---|---|
| **跨后端通用性** | 走标准 OpenAI API，同一纯 CPU 客户端可压 910B（vLLM）与 L600（vLLM / SGLang / 任意兼容网关） | 同样走 OpenAI API，但需额外准备 SGLang 环境 |
| **DeepSeek-V4.1 分词器** | **原生支持** `PreTrainedTokenizerFast`（`--tokenizer-mode auto` + `--skip-chat-template`）与 `deepseek_v41` | 自定义模板需额外适配验证 |
| **多会话 90% 缓存命中** | 内置 `prefix_repetition`（支持 `num_prefixes`）+ `custom` JSONL + `--disable-shuffle` + `--skip-chat-template` | 内置 `generated-shared-prefix`，但把首轮冷 miss 与后续 hit 混在一起计时 |
| **投机 & Goodput 指标** | 原生支持 `--goodput ttft:10000 tpot:30`、`--percentile-metrics ttft,tpot,itl,e2el`、自动拉取 `SpecDecodeMetrics` | 需手动解析服务端日志或额外采集指标 |

> [!WARNING]
> **源码级审计发现的 3 个关键陷阱（本工具包已全部规避）**：
> 1. **`CustomDataset` 必须加 `--skip-chat-template`**：vLLM 0.32.0 `datasets.py:2529` 中 `CustomDataset.sample()` 默认会对每条 prompt 调用 `tokenizer.apply_chat_template(...)`。不加该参数时：① 走 `/v1/chat/completions` 会触发客户端+服务端**双重套模板**；② 走 `/v1/completions` + `--tokenizer-mode auto` 会因 `tokenizer_config.json` 缺少 `chat_template` 字段直接报错崩溃！加上 `--skip-chat-template` 后两条路径均彻底干净。
> 2. **`--num-warmups` 不能用于多会话前缀预热**：vLLM 0.32.0 源码中 `--num-warmups N` 只会把**第 1 条请求**重复发 N 遍，不会预热第 2~C 条会话的 72K 前缀。因此必须采用「独立 `warmup.jsonl` 预热 → 独立 `eval.jsonl` 正式计时」两段式设计。
> 3. **原生 `prefix_repetition` 的冷启动混入与种子漂移**：`PrefixRepetitionRandomDataset` 在循环内交替生成 `prefix` 和 `suffix`，无法跨不同 `num_prompts` 复用前缀；且单次跑 `prompts_per_prefix=3` 时实际命中率仅 `(2/3)×90% = 60%`。因此 `build_dataset.py` 为双轨均生成**前缀字节一致的 `warmup.jsonl` + `eval.jsonl` 配对集**，实测精准命中 90%；同时保留原生 `prefix_repetition` 一键轨道供厂商对表。

### 2.2 双轨并行测试策略

| 轨道 | 数据源 | 核心目的 | 优势与关注指标 |
|---|---|---|---|
| **Track A：合成算力基线** | `prefix_repetition`（及同构配对随机前缀 JSONL） | 测 **纯硬件算力、显存带宽、调度器与 KV 访存上限** | 零外部数据依赖、业界通用、100% 跨团队可复现；对 **Pure Prefill** 最干净 |
| **Track B：真实投机业务线** | **`nvidia/SPEED-Bench`** 真实语料（优先取代码/混合熵长文本切片；离线支持本地代码仓/文档回退） | 还原开启 **DSpark/MTP=5** 后的真实接受率与 **MoE 真实路由分布** | 避免随机乱码导致 DSpark 接受率失真；可直接与 910B 现网 `3.25` 接受长度交叉校验 |

### 2.3 压测客户端部署方式：官方纯 CPU 镜像 vs 本机直接安装 `vllm bench`

**明确建议：不要复用 910B 生产的 `vllm-ascend:v0.32.0rc1` 镜像；首选「官方纯 CPU 镜像 `vllm/vllm-openai-cpu:v0.32.0-<arch>`（推荐常驻轻量容器 + `docker exec`，其次按轮 `docker run`）」。**

| 对比维度 | 方案 A：官方纯 CPU 镜像 `vllm/vllm-openai-cpu:v0.32.0-<arch>`（**推荐**） | 方案 B：本机 `pip / uv` 直接安装 `vllm` |
|---|---|---|
| **安装稳定性** | **极高（开箱即用）**：内置 Python 3.12 + CPU PyTorch + `vllm 0.32.0` + `pandas/transformers/datasets` | **踩坑风险高**：默认 `pip install vllm` 拉的是 **CUDA x86_64 wheel**（绑定数 GB CUDA/Triton），在 ARM64 或无 GPU 机易触发 C++ 源码编译失败；必须建独立 `venv` 并指定 vLLM CPU wheel 索引 |
| **910B & L600 一致性** | **100% 字节级一致**：联网机拉一次 `docker save`，910B 与 L600 压测机 `docker load` 跑同一份镜像 | 两台机器的 Python / glibc / 依赖版本容易漂移 |
| **生产环境隔离** | 彻底不碰 910B 生产容器与 CANN/NPU 驱动，零误初始化风险 | 若装在宿主机全局 Python 易污染系统环境（必须用独立 `venv`） |
| **启动速度优化** | 起一个**常驻纯 CPU 容器 `vllm-bench-cpu` + `EXEC_MODE=docker-exec`**，兼具零启停开销与完整隔离；连 `build_dataset.py` 也可直接在容器内跑 | 启动最快（无容器层开销） |
| **适用场景** | **绝大多数场景（首选）**，尤其适合跨 910B / L600 与离线内网搬运 | 仅限**无 Docker 权限**的独立 Linux x86_64 压测机（独立 `uv venv` + vLLM CPU wheel） |

> [!TIP]
> **实机核验的解耦利好**：经核查 `DeepSeek-V4.1-Flash` 的 `tokenizer_config.json`，其底层是标准 `PreTrainedTokenizerFast`（依赖 `tokenizer.json` 6.3 MB），**不依赖昇腾专有补丁**。配合 `--skip-chat-template`，纯 CPU 客户端用 `--tokenizer-mode auto` 即可精确分词，由服务端统一渲染对话模板，无缝兼容 910B（vLLM-Ascend）与 L600（vLLM / SGLang / 任意兼容引擎）！

---

## 3. 单机/非 PD 环境下逼近「PD 分离」性能的方法论

在只有一套混部环境（当前双机 910B、过两天单机 8 卡 L600）时，**绝不能用 `8K→1` 代替 80K/90% 纯 P，也绝不能用 `1→1024` 代替 80K 纯 D**：
- 90% 命中下的 Prefill 虽只算 8K 新 token 的 FFN/MoE，但 Attention 仍需读 72K 历史 KV；
- 80K 上下文下的 Decode 每步都要背着 80K KV 做访存与显存驻留，吞吐与显存上限远低于 `1→1024`。

### 3.1 四段式实测矩阵

每轮并发 `C` 均维护 `C` 个**彼此独立**的会话前缀（各会话前缀头部嵌入短轮次标记 `[R=<tag>]`，跨轮自动防串缓存，不依赖引擎专属 `cache_salt`）：

| 阶段 | 负载定义（每会话独立） | 预热阶段（不计时） | 正式计时阶段 | 测得的核心物理量 |
|---|---|---|---|---|
| **Stage 1 · 纯 P（90% 命中）** | `72K 命中 + 8K 新增 → 1 输出` | 预热 `C` 条 72K 历史（`output=1`） | 并发 `C` 发送 `72K+8K → 1`（自动动态 4~6 轮，保小并发样本量 ≥16） | **等效 P 节点上限 $R_P$**（`Mean TTFT < 10s` 下最大 `req/s` 与有效输入 `tok/s`） |
| **Stage 1b · 纯 P 冷对照（0% 命中）** | `80K 全新 → 1 输出`（仅抽 1, 4, 8 并发） | 无 | 并发 `1, 4, 8` 发送 `80K → 1` | 评估缓存抖动/首次冷启动的最差 TTFT 兜底能力 |
| **Stage 2 · 80K 上下文纯 D** | `80K 命中 + 64 token 新增 → 1024 输出` | 预热 `C` 条 **80K** 完整上下文（`output=1`） | 并发 `C` 发送 `80K+64 → 1024`（`ignore_eos=true`，2~3 轮） | **带 80K 真实 KV 负担的等效 D 节点上限 $R_D$**（`Mean TPOT < 30ms` 下最大并发与输出 `tok/s`） |
| **Stage 3 · 80K 混部基线** | `72K 命中 + 8K 新增 → 1024 输出` | 预热 `C` 条 72K 历史（`output=1`） | 并发 `C` 发送 `72K+8K → 1024`（`ignore_eos=true`，2~3 轮） | **当前混部真实产出 $R_{\text{coloc}}$**，量化 Prefill 对 Decode 的混部干扰损耗 |
| **Stage 4 · L600 专职 P 档（`pure-p-tuned`）** | 复用 Stage 1 数据集，设 `MODES=pure-p-tuned` | 同上 | L600 临时关投机 + 放大 `max_num_batched_tokens`（16384/32768）测纯 P，**保持同一 `HARDWARE_NAME`** | 自动与同硬件 Stage 2 纯 D 配对，测算未来 L600 PD 专职集群的上限 |

> [!TIP]
> **910B 双机 DP=2 确定性预热规则（审计已优化）**：
> 910B 有 2 个独立 DP rank（Engine 0 与 Engine 1），各自持有独立 KV Cache。脚本在 `DP_SIZE > 1` 且 `C <= 16` 时设 `WARMUP_COPIES=2`，**并将预热阶段的并发严格锁在 `max_concurrency = DP_SIZE`（即 2）**：每次只并发发送同一条前缀的 2 份副本，利用第 1 份正在 Engine 0 做 72K prefill（~4s）的时间窗，强制负载均衡器把第 2 份路由到 Engine 1，实现 **100% 确定性双 DP 预热**（避免高并发预热时两份副本因抖动落到同一 Engine）。若 `C > 16` 则降回 `WARMUP_COPIES=1`，并通过服务端 `/metrics` 增量审计实际命中率。L600 单机 DP1 直接 `WARMUP_COPIES=1`。

### 3.2 PD 分离集群产出与 `xP yD` 配比推算公式

从单节点（或单实例）实测得到两个 SLA 合规上限：
- **单 P 节点合规请求吞吐**：$R_P$（req/s，满足 `Mean TTFT < 10s`；以 `80K/90% hit` 为准）
- **单 D 节点合规请求吞吐**：$R_D = \frac{T_{D,\text{out}}}{1024}$（req/s，满足 `Mean TPOT < 30ms`，其中 $T_{D,\text{out}}$ 为 Stage 2 实测输出吞吐 `tok/s`）

**1. 跨节点 KV 传输开销校核（DeepSeek-V4.1-Flash MLA KV 极轻量）**：
- 按 910B 实机 KV 统计（`9.72 GiB / 1,453,056 tokens` ≈ `7.0 KB/token/卡`），若采用 **P→D 粘性路由（仅传 8K 新增 delta KV）**，RDMA 传输体量极小，在 200G/400G RoCE/IB 下耗时 `< 5 ms`；即便无粘性路由传全量 80K KV，传输耗时也仅数十毫秒级，远小于 `10,000 ms` TTFT 门限。

**2. 理论配比与集群有效产出（引入工程损耗系数 $\eta$）**：
考虑跨机 KV 传输、PD 路由器负载不均、流量波峰与长尾余量，保守取工程效率系数 **$\eta = 0.85 \sim 0.90$**：
- **理论最优 P:D 节点比**：$\frac{N_P}{N_D} \approx \frac{R_D}{R_P}$
- **给定集群配置 $N_P$ 台 P + $N_D$ 台 D**：
  - 集群合规请求吞吐：$R_{\text{cluster}} = \eta \cdot \min(N_P R_P,\; N_D R_D)$（req/s）
  - 集群合规输出吞吐：$T_{\text{cluster,out}} = R_{\text{cluster}} \times 1024$（tok/s）
  - **单卡归一化合规产出**：$\frac{T_{\text{cluster,out}}}{(N_P + N_D) \times \text{cards\_per\_node}}$（tok/s/card）
  - **PD 分离相对混部的单卡收益倍数**：$\text{Gain}_{\text{PD}} = \frac{\text{PD 单卡产出}}{\text{混部单卡产出}}$

---

## 4. 行业常用性能图表与曲线体系（共 6 张标准图）

仅画一张帕累托曲线不够支撑完整的硬件选型和 PD 扩容评审。`bench-kit/analyze_and_plot.py` 一键输出以下 **6 类标准图表**：

| # | 图表名称 | 横纵轴与核心元素 | 回答什么决策问题 / 给谁看 |
|---|---|---|---|
| **1** | **帕累托前沿曲线（Pareto Frontier）** | X 轴：单用户生成速度（`tok/s/user = 1000 / TPOT`）<br>Y 轴：系统总输出吞吐（`tok/s/card` 单卡归一化 & 整套总吞吐）<br>标注：`33.3 tok/s/user`（即 `TPOT=30ms`）SLA 竖向红线 + 实线包络帕累托前沿 | **老板/选型评审核心主图**：同等单用户体验下谁的吞吐最高、单卡效率最高；910B vs L600 谁在帕累托右上角全面占优 |
| **2** | **并发扫描双联图（Concurrency Sweep）** | 左图：Concurrency vs TTFT（主曲线与 `--sla-stat` 联动 + P95 阴影带 + `10s` 红线）<br>右图：Concurrency vs TPOT（混部 vs 80K 纯 D 解耦对照 + `30ms` 红线） | **工程定容必看**：直观看清 TTFT 拐点（排队爆炸点）和 TPOT 拐点（带宽打满点），精确读取最大合规并发 |
| **3** | **SLA 合规最大吞吐对比图（Goodput Bar Chart）** | 分组柱状图：在 SLA 约束下，对比 910B 双机(16卡) vs L600 单机(8卡) 的**整套产出**与**单卡产出**（并列展示混部实测 vs PD 分离推算、Track A vs Track B） | **采购与 ROI 对比图**：直接折算“同样业务吞吐需要买几台 910B vs 几台 L600” |
| **4** | **PD 分离配比与收益图（PD Projection & xP:yD Sizing）** | 左图：单实例纯 P vs 80K 纯 D vs 混部请求吞吐拆解（一眼看出谁是瓶颈）<br>右图：按 `D:P` 比单调排列的 `xP:yD` 配比单卡有效产出单峰曲线（含 $\eta=0.85/0.90$ 区间带）对比混部基线 | **架构规划核心图**：决定后续买 L600 组 PD 分离到底配 `1P2D`、`1P3D` 还是 `1P4D`，量化 PD 分离带来的真实提升 |
| **5** | **延迟分位与长尾风险图（TTFT / TPOT / ITL Tail Breakdown）** | 在合规最大并发点，分组展示 `Mean / P50 / P95 / P99` 柱状对比，并单独并列 **TPOT vs ITL** | **风险披露图**：PoC 用 Mean/P50 对表，但用这张图向团队透明展示 P95/P99 长尾和 DSpark 投机造成的 ITL 脉冲感 |
| **6** | **投机解码与缓存健康度诊断图（MTP & Prefix Cache Health）** | 左图：Concurrency vs `Mean Acceptance Length`（对比 `prefix_repetition` 与 `SPEED-Bench` 两条线 + 910B 线上 `3.25` 参考线）<br>右图：Concurrency vs 服务端实测 `Prefix Cache Hit Rate (%)`（标出 90% 目标线与 80% 淘汰预警线） | **数据可信度审计图**：证明测试期间真实缓存命中率稳在 ~90%（未因 KV 淘汰失效），且 DSpark 接受率真实无水分 |

---

## 5. 标准执行流程（纯 CPU 客户端，910B 与 L600 一键复现）

### 第零步：准备纯 CPU 压测客户端（推荐常驻容器，彻底解耦生产镜像）

在独立压测机（或宿主机）准备官方纯 CPU 镜像，并从 910B 模型目录拷贝 3 个 tokenizer 文件（`config.json`、`tokenizer.json`、`tokenizer_config.json`）到 `/data/bench-tokenizer/`：

```bash
# 1) 按架构拉取官方纯 CPU 镜像并统一打上 catl- 前缀 tag（离线内网可 docker save/load）
case "$(uname -m)" in
  x86_64|amd64) ARCH="x86_64" ;;
  aarch64|arm64) ARCH="arm64" ;;
esac
BENCH_IMAGE="vllm/vllm-openai-cpu:catl-v0.32.0-${ARCH}"
docker pull "m.daocloud.io/docker.io/vllm/vllm-openai-cpu:v0.32.0-${ARCH}"
docker tag  "m.daocloud.io/docker.io/vllm/vllm-openai-cpu:v0.32.0-${ARCH}" "$BENCH_IMAGE"

# 2) （推荐）启动一个常驻纯 CPU 压测容器，免去每轮 docker run 冷启耗时，所有文件统一放在 /data/catl
mkdir -p /data/catl
docker run -d --name vllm-bench-cpu --network host --restart unless-stopped \
  -e VLLM_PLUGINS= -e HF_ENDPOINT=https://hf-mirror.com -e HF_HOME=/data/catl/hf_cache \
  -v /data/catl:/data/catl \
  --entrypoint sleep "$BENCH_IMAGE" infinity
```

> 若无 Docker 权限、需在独立 Linux x86_64 压测机本机安装：请在独立 `venv` 中安装 vLLM CPU wheel（切勿直接 `pip install vllm` 拉 CUDA 版），并在执行压测时设 `EXEC_MODE=local`。

### 第一步：生成带指纹校验的统一压测数据集（生成一次，910B 和 L600 共用）

把 `bench-kit/` 拷到 `/data/bench-workspace/bench-kit/`，在纯 CPU 容器或联网机执行：

```bash
cd /data/bench-workspace/bench-kit

# 1) Track B：基于 nvidia/SPEED-Bench 真实语料生成 128 独立会话（覆盖 910B 1~16 与 L600 1~128 全并发阶梯）
docker exec vllm-bench-cpu python3 /data/catl/bench-kit/build_dataset.py build \
  --source speed-bench --speed-bench-subset throughput_100k \
  --hf-cache-dir /data/catl/hf_cache \
  --tokenizer /data/catl/tokenizer \
  --max-sessions 128 --turns-per-session 3 --pure-p-turns 6 \
  --prefix-len 72000 --suffix-len 8000 \
  --decode-prefix-len 80000 --decode-suffix-len 64 \
  --output-len 1024 --workers 8 \
  --out-dir /data/catl/datasets/track_b_speedbench

# 2) Track A：配对随机前缀算力基线（128 独立会话，与 Track B 同口径）
docker exec vllm-bench-cpu python3 /data/catl/bench-kit/build_dataset.py build \
  --source random \
  --tokenizer /data/catl/tokenizer \
  --max-sessions 128 --turns-per-session 3 --pure-p-turns 6 \
  --decode-suffix-len 64 --workers 8 \
  --out-dir /data/catl/datasets/track_a_random
```

> 生成完成后核对 `manifest.json` 里的 `sha256` 并把整个 `datasets/` 目录同步给 910B 和 L600 压测机。

### 第二步：在 910B 独占窗口执行全套基线测试

```bash
# 确认 10.157.64.2 已摘流，确认当前 running=0
curl -s http://10.157.64.7:7000/metrics | grep -E 'num_requests_(running|waiting)'

# 跑 Track B（SPEED-Bench 真实语料）：复用常驻纯 CPU 容器 vllm-bench-cpu
# （若未起常驻容器，改为 EXEC_MODE="docker-run" 即可自动使用官方纯 CPU 镜像）
HARDWARE_NAME="Ascend-910B-2x8" NUM_CARDS=16 NUM_NODES=2 DP_SIZE=2 \
  SERVICE_URL="http://10.157.64.7:7000" \
  MODEL="deepseek-v4.1-flash-1017" \
  TOKENIZER_DIR="/data/bench-tokenizer" \
  OPENAI_API_KEY="$VLLM_API_KEY" \
  EXEC_MODE="docker-exec" DOCKER_CONTAINER="vllm-bench-cpu" \
  TRACK="speed_bench" \
  DATASET_DIR="/data/bench-workspace/datasets/track_b_speedbench" \
  CONCURRENCIES="1,2,4,6,8,12,16" \
  MODES="pure-p,pure-d,colocated,cold-p" \
  PRECISION="W8A8" ENGINE="vllm-ascend-0.32.0rc1" \
  OUT_ROOT="/data/bench-workspace/results/910b" \
  bash /data/bench-workspace/bench-kit/run_bench_suite.sh

# 跑 Track A（合成算力基线）
# 方式 1：无冷污染配对随机前缀（推荐，与 Track B 完全同口径）
TRACK="prefix_rep_paired" DATASET_DIR="/data/bench-workspace/datasets/track_a_random" \
  CONCURRENCIES="1,4,8,16" MODES="pure-p,pure-d,colocated" \
  ... bash /data/bench-workspace/bench-kit/run_bench_suite.sh

# 方式 2：原生 vllm bench serve --dataset-name prefix_repetition（供跨团队/厂商直接复现）
TRACK="prefix_repetition_native" \
  CONCURRENCIES="4,8,16" MODES="pure-p,colocated" \
  ... bash /data/bench-workspace/bench-kit/run_bench_suite.sh
```

### 第三步：在燧原 L600 单机 8 卡执行同等测试 + 专职 P 档（复用已有 `sglang_client:v1`）

> 实机核查 `10.157.64.51` 根分区 `/` 已用 98%（仅剩 19 GB），`/data` 有 3.3 TB 可用，且本地已有纯 CPU 压测镜像 `sglang_client:v1`（内置上游 `sglang 0.5.19`、`transformers`、`pandas`、`matplotlib`）。**严禁新拉镜像或重命名原镜像**，直接外挂 `/data/catl/bench-kit/sglang_bench_adapter.py` 驱动容器内原生 `sglang.benchmark.serving.benchmark()` 发压：
> - 自动保序加载与 910B 字节级一致的 128 会话配对数据集（绕开内置 `custom.py` 强制 `random.shuffle` 和禁止 `output_len < 4` 限制）；
> - 自动补齐 `stream_options.include_usage=true` 与 `ignore_eos=true`（规避 `sglang 0.5.19` 流式缺 `usage` 时截断虚报），并将输出规范化为与 `vllm bench serve` 100% 同构的 `result.json`（拉齐后跨客户端 `TTFT / TPOT / Throughput` 误差 `< 1% ~ 2%`）；
> - 对接 vLLM 服务端（如 `vllm_ttcu_030`）默认用 `BACKEND=vllm-chat` 保持原始 SSE chunk ITL 口径一致；对接 SGLang 服务端可改 `BACKEND=sglang-oai-chat SGLANG_CACHE_REPORT=1`（`TPOT` 口径仍完全一致）。

```bash
# 0) 启动常驻无卡客户端容器（复用原镜像名 sglang_client:v1，注意覆盖 --entrypoint bash）
docker run -d --name sglang-bench-cpu --network host --restart unless-stopped \
  --entrypoint bash \
  -v /data/catl:/data/catl -v /data/models:/data/models:ro \
  sglang_client:v1 -c "sleep infinity"

# 自检 sglang 0.5.19 接口与 backend 列表
docker exec sglang-bench-cpu python3 /data/catl/bench-kit/sglang_bench_adapter.py self-check

# 1) 混部默认配置（与 910B 同数据集同口径对比，L600 扫 1~128 并发）
BENCH_CLIENT="sglang" BENCH_IMAGE="sglang_client:v1" BACKEND="vllm-chat" \
  EXEC_MODE="docker-exec" DOCKER_CONTAINER="sglang-bench-cpu" \
  HARDWARE_NAME="Enflame-L600-1x8" NUM_CARDS=8 NUM_NODES=1 DP_SIZE=1 \
  SERVICE_URL="http://127.0.0.1:8000" \
  MODEL="deepseek-v4.1-flash-1017" \
  TOKENIZER_DIR="/data/models/DeepSeek-V4.1-Flash-1017" \
  OPENAI_API_KEY="EMPTY" \
  TRACK="speed_bench" \
  DATASET_DIR="/data/catl/datasets/track_b_speedbench" \
  CONCURRENCIES="1,4,8,16,32,64,128" \
  MODES="pure-p,pure-d,colocated,cold-p" \
  PRECISION="FP8" ENGINE="vllm-ttcu-030" \
  OUT_ROOT="/data/catl/results/l600" \
  bash /data/catl/bench-kit/run_bench_suite.sh

# 2) L600 专职 P 档（关投机 + 放大 batched_tokens 后跑 MODES="pure-p-tuned"）
#    保持相同的 HARDWARE_NAME，analyze_and_plot.py 会自动与同硬件 pure-d 配对输出两组 PD 推算！
MODES="pure-p-tuned" CONCURRENCIES="4,8,16,32,64,128" \
  bash /data/catl/bench-kit/run_l600_sglang.example.sh

# 3) 可选：SGLang 原生 generated-shared-prefix 厂商对表轨（自动每轮派生唯一 seed 防串缓存）
TRACK="gsp_native" MODES="pure-p,colocated" CONCURRENCIES="4,16,64" \
  bash /data/catl/bench-kit/run_l600_sglang.example.sh
```

### 第四步：汇总分析、推算 PD 配比并一键出 6 张图

```bash
python3 /data/bench-workspace/bench-kit/analyze_and_plot.py \
  --inputs /data/bench-workspace/results/910b /data/bench-workspace/results/l600 \
  --out-dir /data/bench-workspace/report_charts \
  --ttft-sla-ms 10000 \
  --tpot-sla-ms 30 \
  --sla-stat mean \
  --pd-efficiency 0.85 \
  --pd-efficiency-opt 0.90
```

产出包括：
- `report_charts/01_pareto_frontier.png` ~ `06_mtp_and_cache_health.png`（6 张高清对比图）
- `report_charts/pd_sizing_table.csv`（各硬件 `xP:yD` 配比与单卡产出明细）
- `report_charts/report_summary.md`（可直接粘贴进评审文档的 Markdown 数据汇总表）
