# GLM-5.3 80K 输入 / 90% 缓存命中 — 路线 B 服务端调优对比与异构 PD 极限压测报告

> **测试时间**：2026-12-22  
> **被测主机**：燧原 TokenForce 460 × 8（`10.157.64.51:9090`，容器 `test_glm`，单卡 144 GiB HBM，驱动 `4.1.19`，`vllm 0.26.0` + `vllm_ttcu 0.26.0+4.1.20261111` + `deep_ep 1.2.1`）  
> **压测客户端**：`10.157.64.7` 纯 CPU 容器 `vllm-bench-cpu`（`vllm/vllm-openai-cpu:catl-v0.32.0-arm64`，与生产容器零干扰）  
> **测试口径**：与 [路线 A 基线报告](file:///Users/lin/Desktop/燧原/glm5.3_路线A_80k90pct压测报告.md) 和 [压测原理与方法论说明报告](file:///Users/lin/Desktop/燧原/GLM-5.3_80K_90pct压测原理与方法论说明报告.md) 100% 一致：`speed_bench` 真实长文本配对集、`80K input / 1K output / 90% Prefix Cache 命中`、`ACTIVE_SESSIONS=1`（显式披露：因可用 KV 受限采用单共享热前缀 + 8 DP 均衡预热 `WARMUP_COPIES=8`）、`TURNS=2`、SLA 阈值 `TTFT ≤ 10s`、`TPOT ≤ 30ms`。  
> **安全与基线约束**：官方基线脚本 `/data/andrew.geng/server_glm.sh` 及原始压测套件全程未做任何修改；全部路线 B 实验脚本均独立存放于 `test_glm:/tmp/route_b*.sh`。

---

## 一、执行摘要（核心结论一页看懂）

本次路线 B 围绕 **DeepEP All2All 后端切换、`--max-num-batched-tokens (mbt)` 放开、MTP 投机解码步数（`MTP=5` vs `MTP=3` vs `无 MTP`）及 CUDA Graph 捕获模式**四大维度，完成了 **B1 / B2 / B3** 三套服务端调优方案共 **25 个新点位**（叠加路线 A 21 个点位合计 **46/46 点位全绿：`0` 失败、`0` KV 抢占、全部 DP 预热均衡度 `warmup_bal=1.000`**）的系统实测。

### 1.1 四大核心突破与颠覆性发现

| 维度 | 路线 A 基线 (`LL + mbt=192 + MTP=5`) | 路线 B 调优后最优结果 | 提升幅度 | 对应配置 |
| :--- | :--- | :--- | :---: | :--- |
| **Pure-P 达标吞吐 (`TTFT≤10s`)** | `0.491 req/s` (`39.3K tok/s`, TTFT `8.01s`) @ C=4 | **`1.799 req/s` (`144.0K tok/s`, TTFT `7.89s`)** @ C=16 | **`3.67×`** | **B1** (`HT + mbt=4096`) |
| **Pure-P 峰值吞吐** | `0.759 req/s` (`60.7K tok/s`) @ C=96 | **`2.059 req/s` (`164.8K tok/s`)** @ C=64 | **`2.71×`** | **B2** (`HT + mbt=8192 + noMTP`) |
| **80K 冷启动 Prefill (`0%` 命中)** | `6,318 tok/s`（Mean TTFT `100.9s`） | **`17,606 tok/s`（Mean TTFT `36.14s`）** | **`2.79×`** | **B2** (`HT + mbt=8192`) |
| **Pure-D 严格达标 (`TPOT≤30ms`)** | **`1,363.3 tok/s`** (`170.4/卡`, TPOT `28.73ms`) @ C=48 | `1,363.3 tok/s`（MTP=5 更优）；放宽至 `31.1ms` 达 **`1,730.5 tok/s`** @ C=64 | 严守维持 / 放宽 `+26.9%` | **A (D 节点 SLA)** / **B3** |
| **Pure-D 峰值吞吐** | `2,991.9 tok/s` (`374.0/卡`, 封顶 C=256) | **`4,065.6 tok/s` (`508.2/卡`, C=512)** | **`+35.9%`** | **B3** (`LL + mbt=384 + MTP=3`) |
| **单机 Colocated 峰值** | `515.5 tok/s` (`64.4/卡`, TTFT `133.7s`) @ C=128 | **`547.1 tok/s` (`68.4/卡`, TTFT `26.8s`)** @ C=64 | 吞吐 `+6.1%` / TTFT 降 **`80%`** | **B3** (`LL + mbt=384 + MTP=3`) |
| **PD 分离达标单卡吞吐 (`η=0.85~0.90`)** | `36.2 ~ 38.3 tok/s/卡`（同构 `3P1D`, 32 卡） | **`72.4 ~ 76.7` (`1P1D`) / `82.8 ~ 87.6 tok/s/卡` (`3P4D`)** | **`2.00× ~ 2.29×`** | **异构 PD：B1-P + A-D** |
| **PD 分离极限单卡吞吐 (`η=0.85~0.90`)** | `63.6 ~ 67.3 tok/s/卡`（同构 `4P1D`, 40 卡） | **`144.0 ~ 152.5 tok/s/卡`**（异构 `2P1D`, 24 卡） | **`2.26×`** | **异构 PD：B2-P + B3-D** |

### 1.2 为什么必须采用“异构 PD 分离”？（`vllm_ttcu` 底层机理铁证）

路线 B 压测彻底揭开了燧原 `vllm_ttcu` + `DeepEP` 架构下 **P 节点与 D 节点不可用同一套参数兼得**的硬件/软件根因：

1. **`deepep_high_throughput`（HT 后端）与 CUDA Graph 互斥**：
   - `vllm` 检测到 `deepep_high_throughput` 时会自动强制关闭 CUDA Graph（`cudagraph_mode=NONE`）。
   - 对 **Prefill（大块计算密集型）** 毫无负面影响且收益巨大：`mbt=4096` 下 Pure-P 达标吞吐暴涨 **`3.67×`**，可用 KV 甚至比路线 A 还多出 `0.7 GiB`（`15.4 GiB` vs `14.7 GiB`）。
   - 但对 **Decode（小步访存/调度密集型）** 是灾难性的：关闭 CUDA Graph 后，B1 在 `Pure-D C=8` 吞吐从路线 A 的 `358.8 tok/s` 断崖式暴跌至 **`35.4 tok/s`（`10.1×` 退化，TPOT 从 `19.66ms` 飙升至 `212.87ms`）**。因此 **`deepep_high_throughput` 严格仅供 Pure-P 节点使用**。
2. **`deepep_low_latency`（LL 后端）RDMA 缓冲随 `mbt` 线性膨胀**：
   - LL 后端支持 `FULL` CUDA Graph（保住 Decode 高速），但其静态分配的对称 RDMA 缓冲区由 `deep_ep.Buffer.get_low_latency_rdma_size_hint(mbt, hidden=6144, ranks=8, experts=256)` 决定，与 `mbt` 严格线性正比：
     - `mbt=192 → 2.27 GiB`（官方 `server_glm.sh` 的选择）
     - `mbt=256 → 3.02 GiB`
     - `mbt=384 → 4.54 GiB`（**B3 甜点**）
     - `mbt=512 → 6.05 GiB`
     - `mbt=1024 → 12.09 GiB`（挤干 KV）
     - `mbt=4096 → 48.38 GiB`（直接 OOM，无法启动）
   - 因此，**单靠调大 `LL` 模式的 `mbt` 永远无法追上 `HT` 模式的 Prefill 算力**，而 `HT` 模式又无法跑 Decode——**异构 PD 分离（P 节点用 `HT + mbt=4096 + 无 MTP`，D 节点用 `LL + CUDA Graph + MTP`）是当前软件栈下唯一能同时打满 TF460 Prefill FP8 算力与 Decode HBM 带宽的最优架构**。

---

## 二、四套服务端配置全景对比（A / B1 / B2 / B3）

| 配置代号 | 定位 | All2All 后端 | `mbt` | `max_num_seqs` | MTP | CUDA Graph 模式 | `max_model_len` | `gpu_mem` | 模型显存 | 可用 KV / 卡 | 每卡 KV Token 数 | 单卡并发上线 (Decode) |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **路线 A** | 官方基线（最佳 SLA D 节点） | `deepep_low_latency` | `192` | `64` | `5` | `FULL_AND_PIECEWISE` | `320,000` | `0.96` | `107.48 GiB` | **`14.70 GiB`** | **`326,016`** | `32 seq/卡 (C=256)` |
| **路线 B1** | **推荐 Pure-P 专家基线** | `deepep_high_throughput` | `4096` | `64` | `5` | 自动 `NONE` | `262,144` | `0.94` | `107.48 GiB` | **`15.40 GiB`** | **`337,984~352,064`** | 不用于 Decode (`10×` 慢) |
| **路线 B2** | Pure-P 极速摸顶 / 冷启动 | `deepep_high_throughput` | `8192` | `64` | **关** | 自动 `NONE` | `131,072` | `0.90` | **`106.56 GiB`** | `6.93 GiB` | `155,904~156,096` | 不用于 Decode |
| **路线 B3** | **峰值 Decode & 混部专家** | `deepep_low_latency` | `384` | `64` | **`3`** | `FULL_DECODE_ONLY`（步长 4 精确 64 图） | `102,400` | `0.955` | `107.48 GiB` | `7.36 GiB` | `163,264` | **`64 seq/卡 (C=512)`** |

> **显存关键观察**：
> - **B1 比路线 A 多出 `+0.7 GiB` 可用 KV**（`15.4 GiB` vs `14.7 GiB`）：因为 `HT` 关闭了 CUDA Graph，直接省下了 ~7.5 GiB 的图捕获显存；生产部署 P 节点时只需在 B1 基础上**关闭 MTP**（如 B2 实测再省 `0.89 GiB` 权重显存），即可得到约 **`16.3 GiB`（~360K tokens/卡）** 的超大 KV 池，同时保持 `1.80 req/s` 达标 / `~2.0 req/s` 峰值的 Pure-P 吞吐！
> - **B2 (`mbt=8192`) 相比 B1 (`mbt=4096`) 得不偿失**：MLA workspace 翻倍吞掉 `8.5 GiB` 显存（KV 从 `15.4 GiB` 暴跌至 `6.93 GiB`），但 Pure-P 峰值仅多 `+4.0%`（`2.059` vs `1.979 req/s`），且低并发（`C=4/8/16`）TTFT 反而略慢于 B1。这证明 **`mbt=4096` 已经打满 TF460 的 FP8 Prefill 计算单元**，是 P 节点的绝对最优甜点。

---

## 三、分场景详细实测对比（全量 Prometheus 审计通过）

> 所有表格中的 `命中率`、`KV 峰值`、`抢占` 均采自服务端 `/metrics` 前后差分；**所有 46 个点位 `failed=0`、`delta_preemptions=0`、`warmup_bal=1.000`**。

### 3.1 Pure-P（80K 输入 / 1 输出 / 90% 命中，SLA：`Mean TTFT ≤ 10s`）

| 并发 C | 指标 | 路线 A (`LL, mbt=192`) | 路线 B3 (`LL, mbt=384, MTP=3`) | 路线 B1 (`HT, mbt=4096`) | 路线 B2 (`HT, mbt=8192, noMTP`) | B1 vs A 倍数 |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| **C=4** | Req/s / Total tok/s | `0.491` / `39,260` | `0.533` / `42,622` | **`0.962`** / **`76,967`** | `0.849` / `67,950` | **`1.96×`** |
| | Mean / P99 TTFT (s) | `8.01` / `8.58` (**达标**) | `7.34` / `7.92` (**达标**) | **`3.97`** / **`4.27`** (**达标**) | `4.38` / `4.85` (**达标**) | 延迟 **`-50.4%`** |
| **C=8** | Req/s / Total tok/s | `0.711` / `56,933` | `0.950` / `76,011` | **`1.436`** / **`114,882`** | `1.408` / `112,702` | **`2.02×`** |
| | Mean / P99 TTFT (s) | `10.92` / `11.89` (超标) | `8.08` / `8.99` (**达标**) | **`5.01`** / **`5.73`** (**达标**) | `5.44` / `5.94` (**达标**) | 延迟 **`-54.2%`** |
| **C=16** | Req/s / Total tok/s | `0.741` / `59,332` | `1.013` / `81,080` | **`1.799`** / **`143,977`** | `1.584` / `126,750` | **`2.43×`** |
| | Mean / P99 TTFT (s) | `18.69` / `22.67` (超标) | `13.64` / `17.25` (超标) | **`7.89`** / `10.31` (**Mean 达标**) | `8.33` / `12.34` (**Mean 达标**) | 延迟 **`-57.8%`** |
| **C=32** | Req/s / Total tok/s | `0.749` / `59,911` | `1.080` / `86,437` | `1.905` / `152,437` | **`1.938`** / **`155,128`** | **`2.54×`** |
| | Mean TTFT (s) / Wait | `34.55` / `24` | `23.93` / `24` | `13.91` / `16` | `13.33` / `11` | 延迟 **`-59.7%`** |
| **C=64** | Req/s / Total tok/s | `0.754` / `60,320` | — | `1.979` / `158,400` | **`2.059`** / **`164,786`** | **`2.63×`** (B2 **`2.73×`**) |
| | Mean TTFT (s) / KV% | `66.27` / `24.6%` | — | `25.39` / **`24.1%`** | `24.56` / `52.9%` | 延迟 **`-61.7%`** |
| **冷启动 `cold-p`** | `0%` 命中 80K (C=8) | `6,318 tok/s` (`TTFT 100.9s`) | `~9,000 tok/s` (`TTFT ~64s`) | — | **`17,606 tok/s` (`TTFT 36.14s`)** | B2 **`2.79×`** |

**Pure-P 结论**：
1. 路线 A 的 `mbt=192` 严重锁死了 Prefill 计算并行度（单卡仅能同时处理 `192` token 切片），放开至 `HT + mbt=4096`（B1）后，**单节点 Pure-P SLA 达标吞吐从 `0.491 req/s` 跃升至 `1.799 req/s`（`3.67×`）**，相当于把原本需要 **3.7 台** 8 卡机干的 Prefill 活压缩到 **1 台** 8 卡机！
2. 即使在保留 `LL` 后端的 B3（`mbt=384`）上，将 `mbt` 翻倍也带来了 **`1.93×` 的 Pure-P 达标吞吐提升**（`0.491 → 0.950 req/s`），但仍明显受制于 `LL` 后端与 `384` 分块上限，约为 B1（`HT + mbt=4096`）的一半。
3. B2 `cold-p` 测出 TF460×8 实打实的 **80K 全冷启动 Prefill 净算力上限约为 `17,606 tok/s`（`2,201 tok/s/卡`）**；在 90% 缓存命中下，仅需重算 10%（8K）后缀，对应理论等效总输入吞吐约为 `17.6K / 0.10 = 176K tok/s`，B2 实测 `164.8K tok/s` 已达到硬件算力天花板的 **93.6%**！

---

### 3.2 Pure-D（80K 输入 / 1K 输出 / 99.8% 命中，SLA：`Mean TPOT ≤ 30ms`）

| 并发 C | 每卡并发 | 路线 A (`LL, mbt=192, MTP=5`) | 路线 B1 (`HT, mbt=4096, MTP=5`) | 路线 B3 (`LL, mbt=384, MTP=3`) | 对比结论 |
| :---: | :---: | :--- | :--- | :--- | :--- |
| **C=8** | `1` | `358.8 tok/s`, TPOT `19.66ms`, ITL50 `64.1ms`, acc `3.47` | **`35.4 tok/s`, TPOT `212.87ms`, ITL50 `735.7ms`** | — | **B1 暴跌 `10.1×`（HT 禁图铁证）** |
| **C=48** | `6` | **`1,363.3 tok/s`** (`170.4/卡`), TPOT **`28.73ms`**, ITL50 `76.9ms`, acc `3.34` (**严守达标最优**) | — | `1,151.2 tok/s` (`143.9/卡`), TPOT `29.87ms`, ITL50 `66.4ms`, acc `2.95` | 中并发访存受限，**MTP=5 优于 MTP=3** |
| **C=56** | `7` | — | — | `1,509.7 tok/s` (`188.7/卡`), TPOT `30.99ms`, ITL50 `70.5ms`, acc `2.92` | 紧贴 30ms 红线 |
| **C=64** | `8` | `1,580.5 tok/s` (`197.6/卡`), TPOT `33.23ms`, ITL50 `82.2ms`, acc `3.33` | — | **`1,730.5 tok/s`** (`216.3/卡`), TPOT **`31.14ms`**, ITL50 `71.6ms`, acc `2.95` | **交叉拐点！B3 反超 `+9.5%` 且 TPOT 更低** |
| **C=256** | `32` | `2,991.9 tok/s` (`374.0/卡`), TPOT `62.01ms`, ITL50 `206.8ms`, KV `33.7%` (**路线 A 硬封顶**) | — | **`3,230.2 tok/s`** (`403.8/卡`), TPOT **`61.47ms`**, ITL50 `118.6ms`, KV `69.6%` | 同并发 B3 再胜 **`+8.0%`**，ITL50 降 **`42.6%`** |
| **C=384** | `48` | *超 `192/6=32` 上限，排队锁死* | — | **`3,731.5 tok/s`** (`466.4/卡`), TPOT `77.45ms`, ITL50 `163.9ms`, KV `76.2%` | **突破封顶，`+24.7%` 超路线 A 峰值** |
| **C=512** | `64` | *超 `192/6=32` 上限，排队锁死* | — | **`4,065.6 tok/s`** (**`508.2/卡`**), TPOT `91.35ms`, ITL50 `254.4ms`, KV `82.4%` | **全机破 4K、单卡破 500，`+35.9%` 超路线 A 峰值！** |

**Pure-D 深度机理洞察（`MTP=5` vs `MTP=3` 拐点规律）**：
- **低/中并发区（`C ≤ 48`）—— 权重 HBM 带宽主导**：TF460 每步解码必须扫描 `107.5 GiB` 权重，此时 `MTP=5` 相比 `MTP=3` 多校验 2 个草稿 token 仅增加约 `15.8%` 的单步延迟（P50 ITL `66.4ms → 76.9ms`），却换回 `+13%~17%` 的接收长度（`2.95 → 3.34~3.47`），总步数更少，因此 **严格 `TPOT≤30ms` 的 SLA D 节点仍首选路线 A（`LL + mbt=192 + MTP=5`，同时保有 `14.7 GiB` 超大 KV 池）**。
- **中高并发区（`C ≥ 64`）—— 算力/MoE 通信与批大小主导**：从 `C=64` 开始，校验 `6×` token（`MTP=5`）带来的 Attention/MoE 计算量与 DeepEP 通信量显著放大，P50 ITL 急剧攀升（`C=256` 时路线 A 达 `206.8ms`，而 B3 仅 `118.6ms`）；叠加 `mbt=384 + MTP=3` 将单卡并发上限从 `32` 翻倍至 **`64`（整机 `C=512`）**，B3 一举把单机 80K Decode 峰值从 `2,991.9 tok/s` 推高至 **`4,065.6 tok/s`（`508.2 tok/s/卡`，`+35.9%`）**！

---

### 3.3 单机混部 Colocated（80K 输入 / 1K 输出 / 90% 命中）

| 并发 C | 路线 A (`LL, mbt=192, MTP=5`) | 路线 B3 (`LL, mbt=384, MTP=3`) | B3 vs A 变化 |
| :---: | :--- | :--- | :---: |
| **C=8** | `139.8 tok/s` (`17.5/卡`), TTFT `12.92s` (超), TPOT `42.31ms` (超) | **`167.1 tok/s` (`20.9/卡`), TTFT `8.89s` (P99 `9.52s`, 达标!), TPOT `36.77ms` (超)** | 吞吐 **`+19.5%`** / TTFT **`-31.2%`** / TPOT **`-13.1%`** |
| **C=32** | `300.8 tok/s` (`37.6/卡`), TTFT `27.46s`, TPOT `74.78ms`, wait `24` | **`360.9 tok/s` (`45.1/卡`), TTFT `16.26s`, TPOT `69.14ms`, wait `24`** | 吞吐 **`+20.0%`** / TTFT **`-40.8%`** / TPOT **`-7.5%`** |
| **C=64** | `461.0 tok/s` (`57.6/卡`), TTFT `46.20s`, TPOT `81.78ms`, KV `46.3%` | **`547.1 tok/s` (`68.4/卡`), TTFT `26.78s`, TPOT `85.66ms`, KV `92.6%`** | 吞吐 **`+18.7%`** / TTFT **`-42.0%`** |
| **峰值对比** | `515.5 tok/s` (`64.4/卡`) @ `C=128`（TTFT `133.7s`） | **`547.1 tok/s` (`68.4/卡`) @ `C=64`（TTFT `26.8s`）** | 峰值 **`+6.1%`** 且 TTFT 暴降 **`80.0%` (`5.0×`)** |

**Colocated 结论**：
- B3 将 `mbt` 从 `192` 提到 `384` 后，单机混部在全并发区间实现了 **`+19%~20%` 吞吐提升** 与 **`31%~42%` 的 TTFT 锐减**，并在 `C=8` 首次把混部 TTFT 压入 `10s` 以内（`8.89s`）。
- **但单机混部依然无法同时满足 `TTFT≤10s & TPOT≤30ms`**：即使在最低并发 `C=8`，由于 Prefill 分块与 Decode 互相抢占，`P95 ITL` 飙升至 `397.7ms`，拉高 Mean TPOT 至 `36.77ms`。这从反面再次印证了 **80K 长上下文场景必须走 PD 分离架构**。

---

## 四、异构 PD 分离配比测算表（路线 A 同构 vs 路线 B 异构）

沿用与路线 A 完全一致的工程折损模型（`output_len = 1,024`，KV 跨机传输与调度折损系数 $\eta \in [0.85, 0.90]$）：

$$R_{\text{sys}} = \eta \cdot \min(N_P \cdot R_P,\; N_D \cdot R_D), \qquad T_{\text{card}} = \frac{R_{\text{sys}} \times 1024}{8 \cdot (N_P + N_D)}$$

| 部署方案与 SLA 口径 | P 节点配置 & $R_P$ | D 节点配置 & $R_D$ | 理论最优 P:D | 推荐配比（总卡数） | 整机输出吞吐 ($\eta=0.85\sim0.90$) | **单卡有效吞吐** | 相对路线 A 同构 PD |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **路线 A 同构 PD（严格 SLA）** | A (`LL+mbt192`, C=4)<br>`0.491 req/s` (`TTFT 8.01s`) | A (`LL+mbt192+MTP5`, C=48)<br>`1.331 req/s` (`TPOT 28.73ms`) | `2.71 : 1` | **`3P1D`**（32 卡） | `1,159 ~ 1,227 tok/s` | **`36.2 ~ 38.3 tok/s/卡`** | `1.00×`（基线） |
| **路线 B 异构 PD（严格 SLA，最小集群）** | **B1** (`HT+mbt4096`, C=16)<br>**`1.799 req/s`** (`TTFT 7.89s`) | **A** (`LL+mbt192+MTP5`, C=48)<br>**`1.331 req/s`** (`TPOT 28.73ms`) | `0.74 : 1` | **`1P1D`**（16 卡） | `1,159 ~ 1,227 tok/s` | **`72.4 ~ 76.7 tok/s/卡`** | **`2.00×`**（省一半卡！） |
| **路线 B 异构 PD（严格 SLA，最优配比）** | **B1** (`HT+mbt4096`, C=16)<br>**`1.799 req/s`** (`TTFT 7.89s`) | **A** (`LL+mbt192+MTP5`, C=48)<br>**`1.331 req/s`** (`TPOT 28.73ms`) | `0.74 : 1` | **`3P4D`**（56 卡） | `4,634 ~ 4,907 tok/s` | **`82.8 ~ 87.6 tok/s/卡`** | **`2.29×`** |
| **路线 B 异构 PD（微放宽 TPOT≈31ms）** | **B1** (`HT+mbt4096`, C=16)<br>**`1.799 req/s`** (`TTFT 7.89s`) | **B3** (`LL+mbt384+MTP3`, C=64)<br>**`1.690 req/s`** (`TPOT 31.14ms`) | `0.94 : 1` | **`1P1D`**（16 卡） | `1,471 ~ 1,557 tok/s` | **`91.9 ~ 97.3 tok/s/卡`** | **`2.54×`** |
| **路线 A 同构 PD（无 SLA 极限峰值）** | A (`LL+mbt192`, C=96)<br>`0.759 req/s` | A (`LL+mbt192+MTP5`, C=256)<br>`2.922 req/s` (`TPOT 62.0ms`) | `3.85 : 1` | `4P1D`（40 卡） | `2,543 ~ 2,693 tok/s` | `63.6 ~ 67.3 tok/s/卡` | `1.00×`（峰值基线） |
| **路线 B 异构 PD（无 SLA 极限峰值）** | **B2** (`HT+mbt8192+noMTP`, C=64)<br>**`2.059 req/s`** | **B3** (`LL+mbt384+MTP3`, C=512)<br>**`3.970 req/s`** (`TPOT 91.4ms`) | `1.93 : 1` | **`2P1D`**（24 卡） | `3,456 ~ 3,659 tok/s` | **`144.0 ~ 152.5 tok/s/卡`** | **`2.26×`**（且省 40% 卡） |

> **关键商业价值**：
> - 在严格 SLA（`TTFT≤10s, TPOT≤30ms`）下，路线 A 同构 PD 需要 **32 张卡（`3P1D`）** 才能产出 `~1,200 tok/s`；切换到路线 B 异构 PD（**B1-P + A-D**）后，**仅需 16 张卡（`1P1D`）即可产出完全相同的 `~1,200 tok/s`，硬件采购/集群成本直接腰斩（`50%` 降本）！** 扩展至 `3P4D` 时单卡有效输出更可达 **`82.8 ~ 87.6 tok/s/卡`**（为单机混部达标前水平 `17.5 tok/s/卡` 的 **`5.0×`**）。

---

## 五、深度排障记录：`vllm_ttcu` 编译器缺陷定位与零改包规避方案

在推进 B3（放开 `deepep_low_latency` 的 `mbt`）过程中，我们定位并彻底解决了一个极具价值的 `vllm_ttcu 0.26.0` 底层 Bug，建议同步反馈给燧原软件团队修复：

### 5.1 现象与单卡算子复现
当在 `deepep_low_latency + FULL_AND_PIECEWISE` 模式下将 `mbt` 调大至 `512` 时，服务虽能正常启动并通过短 prompt 冒烟测试，但在 72K 长文本分块预热末尾稳定崩溃：
```text
/builds/workspace/turboop/turboop/lib/ops/aten/op_aten_extensions/op_aten_rope_with_kv_cache.cc:162, error=2
RuntimeError: rotary_embedding_with_kv_cache: TURBOATEN_STATUS_BAD_PARAM
```
通过单卡直接调用 `torch.ops._C.rotary_embedding_with_kv_cache` 编写单元测试，**精确复现了同一文件同一行错误**：当 `kv_lora.shape[0] != slot_mapping.shape[0]` 时（例如 `352 vs 341` 或 `24 vs 20`），算子必然返回 `error=2`。

### 5.2 源码级三层根因链
1. `vllm_ttcu/compilation/passes/pass_manager.py:57` **无条件硬编码注入**了 `MLARoPEWithKVCacheFusionPass`（即使在 CLI 传入 `pass_config: {"fuse_rope_kvcache_cat_mla": false}` 也会被忽略），把 KV cache 写入从 Attention 内部提前到了 RoPE 融合算子中；
2. `TTCUMLABackend.forward_includes_kv_cache_update` 却保持了基类默认值 **`True`**（正确值应为 `False`）；
3. 因此在 `vllm/v1/worker/gpu_model_runner.py:4311-4314` 中，只要当步处于非 `FULL` 模式（`PIECEWISE` 或跨 DP 同步降级为 `NONE`）且发生了本地 token 长度 padding（如 `72021 % 512 = 341 → 352`，或 `MTP=3` 5 条序列 `20 → 24`），`kv_lora` 按 `num_tokens_padded` 分配而 `slot_mapping` 按 `num_tokens_unpadded` 切片，必然触发 `TURBOATEN_STATUS_BAD_PARAM` 崩溃。

### 5.3 零入侵规避方案（已通过 13/13 点位、3,000+ 请求长稳验证）
在不修改容器内任何 `vllm` / `vllm_ttcu` 源码的前提下，通过两项启动参数联合彻底规避：
1. **`cudagraph_mode: "FULL_DECODE_ONLY"`**：Prefill 与 Mixed 步走 `NONE`（永不触发 `PIECEWISE` padding），纯 Decode 步保持 `FULL` CUDA Graph（`pad_attn=True`，速度零损失）；
2. **精确步长对齐的 `cudagraph_capture_sizes`**：针对 `MTP=3`（每序列 `4` token），传入 `[1,2,3,4,8,12,...,256]`（67 个尺寸，覆盖 `1~64 seq/卡` 全部可能批大小，且实测图捕获显存与 11 个图持平均为 `6.82 GiB`），数学上杜绝任意 DP rank 在跨步降级时发生本地 padding 错位。

> **给燧原厂商的一行永久修复建议**：在 `vllm_ttcu/attention/backends/flashmla.py` 的 `TTCUMLABackend`（及 `TTCUMLASparseBackend`）中显式声明 `forward_includes_kv_cache_update: bool = False`，同时在 `TTCUPostGradPassManager` 中尊重 `pass_config.fuse_rope_kvcache_cat_mla` 开关。

---

## 六、生产推荐部署模板（三类角色一键选用）

| 角色 | 推荐启动参数核心差异 | 预期显存与 KV | 核心性能 |
| :--- | :--- | :--- | :--- |
| **① 生产 Pure-P 节点（强烈推荐，当前在线）** | `--all2all-backend deepep_high_throughput`<br>`--max-num-batched-tokens 4096`<br>**不启用 `--speculative-config`**（省 `1.23 GiB` 权重）<br>`--gpu-memory-utilization 0.94 --max-model-len 262144`<br>脚本：`test_glm:/tmp/prod_b1_pure_p.sh` | 实测 KV **`16.83 GiB`**<br>(`378,880~378,944 tokens/卡`) | SLA 达标 **`1.80 req/s`** (`TTFT 7.89s`)<br>峰值 **`~2.0 req/s`** (`160K tok/s`) |
| **② 生产 SLA Pure-D 节点（严守 `TPOT≤30ms`）** | 直接沿用官方 `/data/andrew.geng/server_glm.sh`<br>`--all2all-backend deepep_low_latency`<br>`--max-num-batched-tokens 192 --speculative-config mtp=5` | KV **`14.7 GiB`**<br>(`326K tokens/卡`) | SLA 达标 **`1,363 tok/s`** (`TPOT 28.73ms`)<br>KV 池最大，可承载更多独立长会话 |
| **③ 离线/高吞吐 Pure-D 或单机混部节点** | 使用 `test_glm:/tmp/route_b3_final_ll_mbt384_mtp3.sh`<br>`--all2all-backend deepep_low_latency`<br>`--max-num-batched-tokens 384 --speculative-config mtp=3`<br>`FULL_DECODE_ONLY` + 步长 4 图列表 (`4..256`) | KV **`7.36 GiB`**<br>(`163K tokens/卡`) | Pure-D 峰值 **`4,066 tok/s`** (`508/卡`)<br>`C=64` 达 **`1,731 tok/s`** (`TPOT 31.1ms`)<br>混部峰值 `547 tok/s` / TTFT 降 42% |

---

## 七、压测后硬件与环境核验

- **8× TF460 硬件状态（`tfsmi` 21:07 CST 实采）**：8 张卡温度 `29~34℃`、待机功耗 `177~182W / 700W`、利用率 `0%`、ECC 正常、`dmesg` 无任何硬件/PCIe/XID 异常。
- **原始文件完整性**：`/data/andrew.geng/server_glm.sh`（1556 字节，Dec 22 03:33）及 `10.157.64.7:/data/catl/{bench-kit,datasets,tokenizer}` 均保持原样未修改；生产容器 `dsv41-032-node0` 全程未触碰。
- **当前在线服务状态**：`10.157.64.51:9090` 已切换为生产推荐的 **B1 Pure-P 配置**（`test_glm:/tmp/prod_b1_pure_p.sh`，`/health -> 200 OK`，实测可用 KV `16.83 GiB / 378,880~378,944 tokens/卡`，冒烟测试 `17×23=391` 通过），所有原始压测数据归档于 `10.157.64.7:/data/catl/glm53_bench/results/{route_a,route_b1,route_b2,route_b3}/summary.csv`。
