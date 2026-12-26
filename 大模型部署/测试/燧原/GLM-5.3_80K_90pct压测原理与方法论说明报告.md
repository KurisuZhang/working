# GLM-5.3 长上下文（80K / 90% 缓存命中）性能压测原理、数据集规范与抗质疑答辩说明

> **适用对象**：技术评审会 / 跨团队对标 / 硬件厂商技术质询  
> **关联实测报告**：[glm5.3_路线A_80k90pct压测报告.md](file:///Users/lin/Desktop/%E7%87%A7%E5%8E%9F/glm5.3_%E8%B7%AF%E7%BA%BFA_80k90pct%E5%8E%8B%E6%B5%8B%E6%8A%A5%E5%91%8A.md)  
> **压测套件与产物路径**：`10.157.64.7:/data/catl/glm53_bench/`（基于 `/data/catl/bench-kit/` 独立克隆并修复共享池后缀串缓存 Bug，未改动原 DeepSeek-V4.1 资产）

---

## 一、压测总体原理：为什么拆成 Pure-P / Pure-D / Colocated 三种模式？

在 **80K 输入 / 1K 输出 / 90% 前缀缓存命中**（典型 Agent 多轮对话、超长代码库/知识库问答场景）下，LLM 推理存在两类截然不同的硬件负载：

1. **Prefill 阶段（首 Token 计算密集型）**：对未命中缓存的 `8K` 新算输入执行大矩阵运算（GEMM）与 80K 上下文 MLA Attention，受限于 **FP8 矩阵算力** 与调度参数 `--max-num-batched-tokens (mbt)`。
2. **Decode 阶段（逐 Token 访存带宽密集型）**：每步仅输入 1 个（或开启 `MTP=5` 后 `1+5=6` 个）token，却需要完整读取 80K 长度的 KV Cache 与 MoE 专家权重，受限于 **HBM 显存带宽、并发 Batch Size 与 MTP 投机接受长度**。
3. **混跑叠加干扰（DP=8 + EP=8 锁步同步效应）**：在 `DP=8 + EP=8`（DeepEP All2All）架构下，8 张卡每个前向步必须全局同步。混跑时只要任意 1 张卡在执行 Prefill Chunk（`mbt=192` 下约 `250~340ms`），其余 7 张正在做 Decode（正常仅 `~64ms/步`）的卡全部必须陪等，导致 TPOT/ITL 剧烈抖动。

因此，本压测体系采用 **“三模式解耦 + 真实自然语言语料”** 设计：

| 压测模式 | 精确负载构造（GLM-5.3 Tokenizer） | 测量的核心物理量 | 对应架构角色 |
|---|---|---|---|
| **Pure-P（纯预填充）** | `72,000` 缓存命中 + `8,000` 独立新算 → **`1` token 输出** | 首字延迟 **TTFT**、最大请求准入速率 **$R_P$ (req/s)**、等效输入吞吐 | PD 分离中的 **P 节点**（只做首字预填充，不带 Decode 拖累） |
| **Pure-D（纯解码）** | `80,000` 缓存命中 + `64` 独立新算 → **`1,024` token 输出** | 逐字延迟 **TPOT / ITL**、**MTP 接受长度**、最大解码吞吐 **$R_D$ (req/s)** | PD 分离中的 **D 节点**（在真实 80K KV 显存带宽压力下测纯解码上限） |
| **Colocated（P+D 混跑）** | `72,000` 缓存命中 + `8,000` 独立新算 → **`1,024` token 输出** | 真实端到端吞吐、P/D 互相干扰幅度（ITL 劣化）、KV 峰值占用 | 传统单实例 **P+D 混部基线**（用于和 PD 分离推算作直接收益对比） |

### 为什么必须使用真实语料（`nvidia/SPEED-Bench`），而不能用随机 Token？
- **MTP=5 投机解码对文本分布极度敏感**：GLM-5.3 生产配置开启了 5 步多 Token 预测（MTP）。若使用 `vllm bench serve --dataset-name random / prefix_repetition` 生成随机 token，模型输出语义崩坏或高频复读，MTP 接受长度会严重失真（要么暴跌至 `~1.0` 压低真实性能，要么陷入死循环复读虚高至 `~6.0` 造假）。
- **本方案采用 `nvidia/SPEED-Bench (throughput_100k)`**：共 384 篇真实长文档（经典著作、代码与技术长文，合计 9,187 万字符），实测 `Pure-D` 下 MTP 接受长度稳定在 **`3.33 ~ 3.54`**（各草稿位接受率自然衰减：`Pos0 ≈ 82% → Pos1 ≈ 61% → Pos2 ≈ 44% → Pos3 ≈ 31% → Pos4 ≈ 22%`），且高并发输出文本经人工抽检完全切题、流畅，可同时防御“高吞吐但精度静默崩坏”的作弊风险。

---

## 二、数据集构造算法与 JSONL 文件格式

整个数据流分为 **两级构建**：离线一次性生成主库（`master/*.jsonl`）→ 每个压测点位动态切分并注入防串缓存标签（`<run_dir>/{warmup,eval}.jsonl`）。

### 2.1 词表对齐与 BPE 精确长度切片（`make_exact_text`）
1. **严格使用被测模型真实词表**：从服务端 `10.157.64.51:/data/models/glm-5.3/` 拷贝真实 tokenizer（`vocab_size = 154,820`，而非原 `/data/catl/tokenizer` 中的 DeepSeek-V4.1 `129,280` 词表），消除跨词表导致的 10%~20% 长度误差。
2. **消除 BPE `decode → re-encode` 长度漂移**：对长文档 token 序列直接切片再解码成文本后，再次分词往往会因相邻子词合并导致 token 数漂移。`build_dataset.py` 的 `make_exact_text()` 函数执行最多 **6 轮闭环重分词微调**，将每一段前缀与后缀都精确控制在 `|len(encode(text)) - target_len| <= 2` 以内。
3. **阻断前/后缀交界处的 BPE 合并**：构造前缀时强制设 `trailing_newline=True`（即 `prefix_text` 末尾必为 `\n`），且后缀以 `[Q=xxxx]` / `[T=xx]` 开头，从根本上杜绝前缀末尾字符与后缀开头字符被 BPE 合并成一个新 token 而破坏前缀匹配。

### 2.2 一级主库格式（`/data/catl/glm53_bench/datasets/track_b_speedbench/master/`）

主库按 16 个独立会话（`session_id = 0..15`）构建，校验清单记录在 `manifest.json` 中（所有文件均附带 SHA-256 哈希防篡改）：

- **`pure-p_warmup.jsonl`**（16 行，共享给 `colocated_warmup.jsonl`）：
  ```json
  {
    "session_id": 0,
    "prompt": "[DSV41|S=0000|M=pure-p]\nI want you to act as a book author...\n",
    "output_tokens": 1,
    "prefix_tokens": 72000
  }
  ```
  > 实测样例 `warmup[0]`：`296,388 chars`，GLM-5.3 重分词精确 **`72,000 tokens`**。

- **`pure-p_eval.jsonl`**（96 行 = 16 会话 × 6 轮）与 **`colocated_eval.jsonl`**（48 行 = 16 会话 × 3 轮）：
  ```json
  {
    "session_id": 0,
    "turn_id": 0,
    "prompt": "<完整 72,000 token 前缀>\n[T=00|S=0000]\n<8,000 token 独立后缀>",
    "prefix_char_len": 296388,
    "output_tokens": 1   // colocated 中为 1024
  }
  ```
  > 实测样例 `eval[0]`：`329,583 chars`，重分词精确 **`80,000 tokens`**；`manifest.json` 校验均值 `verified_avg_input_tokens = 79,999.6`，`verified_avg_prefix_ratio = 0.9000`。

- **`pure-d_warmup.jsonl`**（16 行，每条精确 **`80,000 tokens`**）与 **`pure-d_eval.jsonl`**（48 行，每条 `80,000` 前缀 + `64` 独立指令后缀 `[T=00] Summarize and analyze in detail:\n...` = 精确 **`80,064 tokens`**，`output_tokens = 1024`，`verified_avg_prefix_ratio = 0.9992`）。

### 2.3 二级点位切片格式（`<run_dir>/{warmup.jsonl, eval.jsonl}`）

每次压测具体点位（如 `pure-p C=64`）前，`run_bench_suite.sh` 调用 `build_dataset.py slice` 实时生成仅包含 vLLM `CustomDataset` 标准两字段的切片文件：

- **`warmup.jsonl`**（`ACTIVE_SESSIONS=1, WARMUP_COPIES=8` → 生成 **8 条** 完全相同的前缀请求）：
  ```json
  {"prompt": "[R=3293696195] [DSV41|S=0000|M=pure-p]\nI want you to act as a book author...\n", "output_tokens": 1}
  ```
  > 实测 `296,403 chars` = **`72,010 tokens`**（比主库多 10 tokens 的 `[R=3293696195] ` 隔离头）。

- **`eval.jsonl`**（`C=64, TURNS=2` → 生成 **`128` 条** 评测请求）：
  ```json
  {"prompt": "[R=3293696195] [DSV41|S=0000|M=pure-p]\n...A captain of a ship from Barbary\n[Q=0000] [T=00|S=0000]\n him up tame...", "output_tokens": 1}
  {"prompt": "[R=3293696195] [DSV41|S=0000|M=pure-p]\n...A captain of a ship from Barbary\n[Q=0001] [T=01|S=0000]\n pointed out to naturalists...", "output_tokens": 1}
  ```
  > 实测 `eval[0]` 与 `eval[1]` 均为 **`80,017 tokens`**（`72,010` 共享前缀 + `7` token 边界打断标签 `[Q=xxxx] ` + `8,000` 独立后缀）。

### 2.4 发压客户端参数与 Chat Template 处理细节
发压命令固定为：
```bash
vllm bench serve \
  --backend openai-chat --endpoint /v1/chat/completions \
  --dataset-name custom --dataset-path <eval.jsonl> \
  --custom-output-len -1 --skip-chat-template --disable-shuffle --ignore-eos \
  --extra-body '{"temperature":0,"chat_template_kwargs":{"enable_thinking":false}}'
```
- `--custom-output-len -1`：强制严格读取 JSONL 中每条样本自带的 `output_tokens`（`pure-p` 强制 `1`，`pure-d`/`colocated` 强制 `1024`）。
- `--ignore-eos`：禁止模型提前遇到 EOS 结束，确保每次解码都是满额 1,024 tokens（21/21 点位实测均值偏差 **`0.00%`**）。
- `--disable-shuffle`：严格保持轮转顺序，防止打乱会话分布。
- `--skip-chat-template` + `/v1/chat/completions`：客户端不重复套模板，而是将 `prompt` 作为单轮 `user` 消息发给服务端，由服务端统一渲染 GLM-5.3 的 `chat_template.jinja`（头部统一追加 `[gMASK]<sop><|system|>Reasoning Effort: Max<|user|>`，尾部追加 `<|assistant|>`，并关闭思考链）。**由于 `warmup` 与 `eval` 经过完全一致的服务端模板渲染，模板头部 100% 共享，不会破坏任何 KV Block 匹配**（实测总长度仅增加 `~12 tokens`，占比 `0.015%`）。

---

## 三、如何“铁板钉钉”地保证每次压测精准 90% 缓存命中率？（五重硬机制）

本方案绝不靠“运气”或客户端估算，而是通过 **四道构造与调度机制 + 一道服务端 Prometheus 真值闭环审计**，确保每一次压测都数学必然地落在 **`89.89%`**（理论 `90.0%` 扣除 `block_size=64` 整块对齐误差）。

### 机制 1：吃透 vLLM APC 链式块哈希（`block_size=64`）与精确 Token LCP 验证
vLLM 的自动前缀缓存（Automatic Prefix Caching, APC）将 KV Cache 按固定块大小 `B = 64 tokens` 切分，每一块的缓存键采用**链式哈希**：
$$H_0 = \text{Hash}(\text{tokens}[0:64]), \qquad H_k = \text{Hash}\big(H_{k-1},\; \text{tokens}[64k : 64(k+1)]\big)$$
这意味着：
1. **前缀完全一致的前 $N$ 个完整块**（$0 \dots N-1$）必 100% 命中；
2. **只要在第 $N$ 块内出现哪怕 1 个不同的 token**，从第 $N$ 块起的**所有后续块**哈希值全部雪崩分叉，**绝对不可能**发生误命中。

我们对本次实测落盘的 `pure-p C=64` 原始文件直接执行 GLM-5.3 分词器 **Token 级最长公共前缀（LCP）审计**，实证如下：
- `warmup[0]` 与 `eval[0]` 的原始 Token LCP = **`72,010 / 80,017`（`89.9934%`）**；
- 经服务端模板包装后，`warmup` 共 `72,021` tokens，`eval` 共 `80,029.6` tokens，共同前缀覆盖 **`1,124` 个完整 64-token KV Block**；
- 每条请求服务端实际命中块数精确恒定为：**`1,124 × 64 = 71,936 tokens`**；
- 服务端真实命中率 = **`71,936 / 80,029.6 = 89.887% ≈ 89.89%`**，未命中新算量精确为 **`8,093.6 tokens`（`10.11%`）**！

### 机制 2：两段式压测 + `DP=8` 显式多副本并行预热（`WARMUP_COPIES=8`）
- **为什么必须分 Stage A（Warmup 不计时）与 Stage B（Eval 正式计时）？**
  若跳过预热直接发压，首波请求必须对 72K 做冷 Prefill（单卡需 `~93s`），会把冷启动耗时混入 TTFT 与吞吐统计，导致不同并发与轮次下的命中率大幅漂移。
- **为什么 `DP=8` 必须显式设 `WARMUP_COPIES=8` 且以 `max_concurrency=8` 并发预热？**
  在 `DP=8` 架构下，8 个引擎进程（`engine="0".."7"`）各自持有**独立的本地 HBM KV Cache**。若只发 1 条预热请求，仅 1 张卡缓存了 72K，其余 7 张卡全是 `0%` 命中！
  通过同时下发 `8` 条相同的 `warmup` 请求（`max_concurrency=8`），vLLM API Server 的 DP 负载均衡器会将 8 条请求 1:1 均匀分发到全部 8 张卡。
- **自动均衡审计**：每次预热完成后，脚本立即抓取 `metrics_pre_warmup.json` 与 `metrics_before.json` 计算 `warmup_delta.json`，逐 engine 核验 `min/max` 比例。本次 **21/21 个点位** 实测 8 张卡各自精确落盘 `72,021`（或 `80,021`）tokens，均衡度 **`1.000`**！

### 机制 3：跨点位绝对零串缓存（头部 `[R=<run_tag>]` 隔离）
- 每次点位切换（如从 `C=32` 到 `C=64`，或从 `pure-p` 到 `colocated`）都会生成全局唯一的 `run_tag`（如 `[R=3293696195] `）并拼接到 **Prompt 最开头（第 0 个 Block）**。
- 由链式哈希公式可知，第 0 块改变即意味着整条 80K 哈希链彻底重置：**上一轮残留的 KV Cache 绝对不可能被下一轮误命中**，全程无需重启推理服务，也不依赖引擎私有的 `cache_salt` 扩展。

### 机制 4：同点位内杜绝 8K 后缀误缓存（修复原脚本共享池 Bug）
- **原版脚本隐患**：原 `/data/catl/bench-kit/build_dataset.py` 在 `ACTIVE_SESSIONS < C` 模式下，曾将去重标签 `\n[REQ=idx]` 拼在 **80K 文本的最后末尾**。当并发超过主库样本数或进入第 2 轮重复抽取后缀时，8K 后缀的前 `7,990` tokens 完全相同，导致连 8K 后缀也被 KV 缓存命中，命中率虚高至 `99.9%`！
- **本次修复方案**：
  1. 在 `master` 构建阶段额外记录每条样本的 `prefix_char_len`；
  2. 在 `slice` 阶段，从全量 16 个会话的所有独立后缀池中轮询抽取 `suf_part`，并将唯一标签 **`[Q={idx:04d}] `**（`idx = 0, 1, 2, ...`）精准插在 **72K 前缀与 8K 后缀的交界处**：
     `prompt = "[R=<run_tag>] " + prefix_part(72K) + "[Q=0000] " + suf_part(8K)`
  3. 实测 `eval[0]` 与 `eval[1]` 的 Token LCP 精确终止在 `72,014` token（即第 1,125 块内的 `0` vs `1`），从第 1,125 块开始的所有 ~126 个后缀块哈希全部雪崩分叉 → **跨请求 8K 后缀误命中率严格为 `0.00%`**！

### 机制 5：服务端 Prometheus `/metrics` 铁证审计闭环
客户端 `vllm bench serve` 无法感知服务端是否真实命中缓存，因此每个点位都在 Stage B 前后自动抓取服务端 `/metrics`，并后台每 2 秒轮询 `metrics_probe.py watch`：
1. **真实缓存命中率**：
   $$\text{srv\_cache\_hit\_rate} = \frac{\Delta(\texttt{vllm:prefix\_cache\_hits\_total})}{\Delta(\texttt{vllm:prefix\_cache\_queries\_total})}$$
   - 实证（以 `pure-p C=64` 128 条请求为例）：`Δhits = 9,207,808`，`Δqueries = 10,243,786` → **`0.8989 (89.89%)`**；全部 13 个 `pure-p`/`colocated` 点位**全部精确为 `0.8989`**，8 个 `pure-d` 点位全部为 **`0.9980 ~ 0.9981`**。
2. **零 KV 抢占/驱逐审计（新增监测）**：
   $$\text{delta\_preemptions} = \Delta(\texttt{vllm:num\_preemptions\_total})$$
   - 本次 21/21 点位全流程累计抢占次数严格为 **`0.0`**，证明热前缀从未在压测中途被 KV 淘汰重算。
3. **在途真实 KV / 排队峰值**：后台 `watch` 捕获真实在途 `kv_cache_usage_perc` 峰值、`running` 与 `waiting` 峰值，避免压测结束归零误判。

---

## 四、明日评审最可能被挑战的 12 个尖锐问题与标准应答

### Q1（最高概率炮火）：你们用了 `ACTIVE_SESSIONS=1`（共享 1 份 72K 热前缀），而 910B 测的是 `ACTIVE_SESSIONS=0`（每并发独立 72K 前缀），这公平吗？算不算“作弊”？
- **回答要点（坦诚 + 算账 + 等价性 + 对齐方案）**：
  1. **首先透明披露**：我们在报告中已显式标明该口径差异，绝不混为一谈。
  2. **物理显存硬约束不可违背**：燧原当前配置权重占 107.45 GiB，每卡仅剩 **`14.7 GiB = 326,016 tokens/卡`** KV Cache。1 份 80K 上下文就占 `24.5%`，单卡物理极限最多只能同时容纳 **4 条独立 80K 会话**（`4 × 80K = 320K = 98%`）。若强行用 `ACTIVE_SESSIONS=0`，在整机 `C ≥ 40`（每卡 5 并发）时必然撞 KV 墙发生大规模淘汰与重算，测出来的不再是算力和调度性能，而是“KV 抖动崩盘”。
  3. **单请求计算量与 HBM 访存量完全真实、未减半毫**：
     - 在 `Pure-P`（`72K 命中 + 8K 新算`）中，每条请求的 8K 新算后缀都是独立不可复用的（服务端计数器铁证 `89.89%` 命中），且计算 8K Attention 时依然要完整读取 `72K + 8K = 80K` 的 KV Cache；
     - 在 `Pure-D`（`80K 命中 + 1K 输出`）中，每步 Decode 依然要对每条并发请求完整执行 80K 长度的 MLA Attention 访存与计算；
     - 真实业务中（如企业统一超长 System Prompt、同一代码仓/知识库多用户并发问答），多并发共享热前缀本身就是典型生产模式。
  4. **差异边界与 1:1 绝对公平对标建议**：`ACTIVE_SESSIONS=1` 相比 `0` 的唯一红利在于共享前缀的 HBM/L2 Cache 空间局部性略好且规避了 KV 显存墙。若需与 910B 做绝对 1:1 同口径 PK，有两种标准做法：① 在双方均不触墙的低并发区间（如 `C ≤ 24`）统一用 `ACTIVE_SESSIONS=0` 对照；② 或者在 910B 上也跑同一份 `ACTIVE_SESSIONS=1` 切片，实现 100% 同构对比。

---

### Q2：你怎么证明 90% 命中率是真的，而不是 8K 后缀也串缓存了，或者全在空转？
- **回答要点（三重交叉铁证）**：
  1. **服务端引擎原生计数器**：Prometheus 增量 `Δhits / Δqueries = 9,207,808 / 10,243,786 = 89.89%`（完全由 vLLM 内核实时上报，客户端无法伪造）。
  2. **物理耗时交叉反证**：实测 Stage A 冷预热 `72K`（`0%` 命中）耗时 **`92.1s`**（单卡实算速率 `782 tok/s/卡`）；Stage B 正式评测 `72K 命中 + 8K 新算` 耗时 **`10.56s`**（单卡新算速率 `758 tok/s/卡`），耗时精确缩小为 **1/8.7**！如果 8K 后缀被误缓存，TTFT 会直接掉到像 `Pure-D` 一样的 `~0.7s` 而绝不会是 `10.56s`；如果 72K 没命中，TTFT 会高达 `~101s`。
  3. **离线 Token LCP 审计**：直接读取落盘 `warmup.jsonl` 与 `eval.jsonl` 用 GLM-5.3 分词器核验，前 `72,010` tokens 完全一致，第 `72,011` 位插入 `[Q=xxxx]` 强制分叉。

---

### Q3：为什么服务端命中率是 `89.89%` 而不是整数 `90.00%`？差的 `0.11%` 去哪了？
- **回答要点（精确到单个 KV Block）**：
  - `server_glm.sh` 配置 `--block-size 64`，APC 仅对**完整 64-token 块**建索引。
  - 加上 `[R=<run_tag>]` 隔离头（10 tokens）、`[Q=xxxx] ` 边界标签（7 tokens）以及 GLM-5.3 Chat Template 头尾（~12 tokens），每条请求实际输入为 `80,029.6` tokens，其中前 `1,124` 个完整块（`1,124 × 64 = 71,936 tokens`）100% 命中，剩余不足 1 块的尾数与 8K 后缀合计 `8,093.6` tokens 执行新算。
  - `71,936 / 80,029.6 = 89.887%`（四舍五入 `89.89%`），偏差仅 `0.11%`（且实际新算量 `8,094` 比标称 `8,000` 略多 94 tokens，属于**略微从严**测试，绝无水分）。

---

### Q4：`DP=8` 有 8 张卡，怎么保证预热真的把 8 张卡都热起来了，没有出现有的卡命中 90%、有的卡 0%？
- **回答要点**：
  - 预热阶段显式设 `WARMUP_COPIES=8` 且并发度 `max_concurrency=8`，8 条相同的 72K 请求同时抵达 API Server 并被均匀路由到 `engine="0".."7"`。
  - 每次预热后自动生成 `warmup_delta.json` 并读取 `per_engine_delta_prompt_tokens`：本次 21 个点位全部实测 `engine 0 ~ 7` 各自精确等于 `72,021.0`（或 `80,021.0`），均衡度 **`1.000`**；如果任何点位出现 `< 0.75` 不均衡，脚本会自动报错告警。

---

### Q5：为什么不用 `vllm bench serve` 原生的 `--dataset-name prefix_repetition`？
- **回答要点**：
  1. 原生 `prefix_repetition` 使用随机 token，会彻底破坏 GLM-5.3 的 **MTP=5 投机解码接受率**，测出的 `Pure-D` 和 `Colocated` 吞吐完全失真；
  2. 原生模式没有独立的“不计时预热阶段”，首轮冷启动耗时混入正式结果，无法保证稳定 90% 命中；
  3. 原生模式无法针对 `DP=8` 显式做 8 副本均匀预热和逐 engine 审计。

---

### Q6：发压命令带了 `--skip-chat-template`，却又走 `/v1/chat/completions`，不会导致模板错乱或破坏缓存吗？
- **回答要点**：
  - `--skip-chat-template` 是 `vllm bench serve` 客户端的本地参数，含义是“客户端解析 `CustomDataset` 时不再提前套一次模板（避免和服务端重复套两次模板）”；
  - 请求发到 `/v1/chat/completions` 后，由服务端按 GLM-5.3 的 `chat_template.jinja` 统一渲染一次，并通过 `extra_body={"chat_template_kwargs":{"enable_thinking":false}}` 关闭思考链。
  - `warmup` 和 `eval` 走完全一样的接口与模板，模板头完全一致，经 `delta_prompt_tokens` 和 `delta_prefix_cache_hits` 验证完全正常。

---

### Q7：`Pure-D` 为什么需要 `64` 个独立新算 token（`80,000 + 64`），不能只算 `1` 个（或 `0` 个）？
- **回答要点**：
  1. **1 个 token 装不下差异化问题，会触发 `temperature=0` 同质化失真**：压测固定使用确定性贪婪解码（`temperature=0`）。若 256 条并发请求连尾部都雷同（或只差 1 个无意义 token），所有并发将生成几乎完全相同的输出序列，导致 **MoE 专家路由每步集中撞向同一批专家**、MTP 接受率退化为单一样本的偶然值，无法反映真实并发解码负载；而保留一段差异化指令+文本碎片（如 `[Q=0000] [T=00] Summarize and analyze in detail:\n<不同文档片段>`）本身就需要约 64 tokens。
  2. **对齐 1 个 KV Block（`block_size=64`），且耗时与算 1 个 token 基本无差**：在 `block_size=64`、`mbt=192` 下，新算 1 个 token 与新算 64 个 token 均只占 **1 个 KV Block、1 个前向 Step**（都要完整读一遍 80K MLA KV Cache + 过一遍 8 卡 DeepEP All2All）；实测 `C=8` 下 64 token 的 P50 TTFT 仅 `0.69s`，对比 1024 token 生成耗时 `21.2s` 仅占 ~3%，总输入占比仅 `0.08%`（命中率 `99.80%~99.81%`）。
  3. **规避全命中特殊路径**：vLLM 开启 APC 时即使全命中也必须至少重算最后一个 token 才能出首 logit，留 64 个独立 token 既保证 80K KV 显存带宽压力 100% 生效，又让每路并发稳定进入真实独立的解码分支（实测 MTP `accept_len = 3.33 ~ 3.54`）。

---

### Q8：每个并发点只跑了 `TURNS=2`（`2 × C` 条请求），样本够不够？会不会虚高？
- **回答要点**：
  - `C=64~256` 时 `TURNS=2` 对应 `128~512` 条 80K 长文请求，单点持续 3~8 分钟，统计极其平稳；
  - 从稳态动力学看，第 1 轮全程满并发维持在 `C`，仅最后 1 轮收尾存在短尾排空（tail drain）拉低均值——因此 `TURNS=2` 测得的吞吐只会**略微偏保守（下界）**，绝不可能虚高。

---

### Q9：`Pure-P` 峰值只有 `60.7K tok/s`（净新算 `6.1K tok/s`），会不会是你们 910B CPU 客户端发压太慢或网络瓶颈？
- **回答要点（直接拿出服务端队列与卡利用率铁证）**：
  1. **网络带宽微不足道**：单条 80K 文本仅 `~320 KB`，`0.76 req/s` 仅占 `~2 Mbps`（千兆/万兆内网几乎无负载）。
  2. **服务端排队铁证**：`Pure-P` 在 `C=16, 32, 64, 96, 128` 时，服务端 Prometheus 精确记录 `peak_waiting_requests = 8, 24, 56, 88, 120`（精确等于 `C - 8`），说明客户端早已把请求瞬时灌进服务端等待队列，是服务端来不及处理！
  3. **硬件利用率铁证**：压测期间 `tfsmi` 实测 8 张 TokenForce 460 算力利用率 `87%~100%`、功耗 `345~414W`，根因 100% 定位在服务端启动参数 `--max-num-batched-tokens 192`。

---

### Q10：压测后有没有验证模型没跑崩？有没有发生 KV 抢占导致的数据污染？
- **回答要点**：
  - **零失败**：全部 21 个点位（累计超过 3,000 条 80K 级请求）`failed = 0`。
  - **零抢占**：服务端 `vllm:num_preemptions_total` 8 个 engine 全程增量严格为 **`0.0`**。
  - **输出长度与质量双检**：所有点位 `avg_output_tokens` 严格为 `1024.0` / `1.0`；抽检 `pure-d C=256`、`colocated C=128` 输出文本均语法流畅、切合原文内容；压测结束后复测 `17 * 23` 精确返回 `391`；8 张卡温度待机回落至 `28~32℃`，无 OOM/Hang/Reset 故障。

---

### Q11：跨点位“绝对零串缓存”为什么只在头部加一个 `[R=<run_tag>] ` 标签就能做到？
- **回答要点**：
  1. **为什么必须隔离**：21 个点位是在不重启 `9090` 服务的同一实例上连续压测的（例如跑完 `C=32` 马上跑 `C=64`，跑完 `pure-p` 马上跑 `colocated`）。如果不隔离，上一轮残留在显存 LRU 池中的 72K 前缀或 8K 后缀会被下一轮误命中，既会破坏预热阶段的 DP=8 均衡度校验，也会导致跨模式/跨并发的命中率虚高漂移。
  2. **为什么头部加 1 个标签就 100% 零串缓存**：vLLM 的自动前缀缓存（APC）采用**链式块哈希**（`Key(Block k) = Hash(Key(Block k-1), tokens[64k..64k+63])`）。把本轮独一无二的 `[R=<run_tag>] ` 插在 **Prompt 第 0 个字符位置**，会直接改变 **Block 0 的哈希**，进而像多米诺骨牌一样令 Block 1 ~ Block 1,250 全部哈希雪崩重置——哪怕后面 79,990 个 token 一字不差，在新点位中也 100% 查不到上一轮缓存，无需重启服务，旧缓存自然按 LRU 淘汰。
  3. **实测铁证**：所有 21 个点位的 `warmup_delta.json` 中，预热阶段 `prefix_cache_hit_rate` 全部严格为 **`0.0`**，直接证明上一轮缓存零泄漏。

---

### Q12：每次不同并发，是不是只生成了 1 条数据、在 8 个 DP 上预热完，就拿这同一条数据跑所有并发？
- **回答要点（务必精确区分“前缀”与“后缀”，避免口误）**：
  - **不是用同一条数据跑！准确说法是：“72K/80K 前缀共用 1 份（`ACTIVE_SESSIONS=1`），但每条正式评测请求的 8K/64 后缀与整体 Prompt 各不相同。”**
  - 以 `pure-p C=64, TURNS=2`（共 128 条请求）为例：
    1. **共享部分（1 份前缀）**：Warmup 将这 **1 份** 72K 共享前缀复制 8 份（`WARMUP_COPIES=8`），并发 8 均匀预热到 8 个 DP rank（每卡各缓存 1 份，占 `22.1%` 显存）。
    2. **独立部分（128 条请求条条不同）**：主库已从 `SPEED-Bench` 384 篇真实长文档中切出 96 段（`colocated`/`pure-d` 各 48 段）完全不同的真实后缀；切分 `eval.jsonl` 时，第 `idx` 条请求拼装为：
       `[R=本轮标签] ` + **`72K 共享前缀`** + **`[Q={idx:04d}] `（0000~0127 每条唯一）** + **`轮询抽取的 8K 真实后缀`**。
    3. **最终效果**：128 条请求模拟的是“128 个并发用户同时基于同一份 72K 超长知识库/代码库提出 128 个完全不同的长问题”——前 72K 全部精准命中（`89.89%`），后 8K 因为文本不同 + 交界处 `[Q=idx]` 打断链式哈希，**彼此 0% 串缓存且输出完全不同**（实测抽检 `colocated C=128` 中，第 0 条输出维多利亚博物学续写，最后一条输出 Python 代码 Bug 分析）。
  - **一句话对照**：`ACTIVE_SESSIONS=0` = `C` 份不同前缀 + `C×TURNS` 份不同后缀（单卡 326K KV 最多装 4 份）；本次 `ACTIVE_SESSIONS=1` = **1 份共享前缀（8 卡各热 1 份）** + **`C×TURNS` 份独立不串缓存后缀**。

---

## 五、现场快速核验命令（明天评审会 10 秒自证）

若评审现场有专家希望抽查原始文件或复核数据，在 `10.157.64.7` 上直接执行以下只读命令即可现场举证：

```bash
# 1. 核验主数据集真实分词均值与 90% 前缀占比（含 SHA-256）
cat /data/catl/glm53_bench/datasets/track_b_speedbench/manifest.json

# 2. 核验任意点位（如 pure-p C=64）DP=8 预热均衡度、服务端真实命中率与 0 抢占
cat /data/catl/glm53_bench/results/route_a/speed_bench/pure-p/c64/warmup_delta.json
cat /data/catl/glm53_bench/results/route_a/speed_bench/pure-p/c64/metrics_delta.json

# 3. 现场用 GLM-5.3 真实分词器校验 warmup[0]、eval[0]、eval[1] 的精确公共前缀 Token 数
docker exec vllm-bench-cpu python3 -c '
import json
from transformers import AutoTokenizer
tok = AutoTokenizer.from_pretrained("/data/catl/glm53_bench/tokenizer", trust_remote_code=True)
w0 = json.loads(open("/data/catl/glm53_bench/results/route_a/speed_bench/pure-p/c64/warmup.jsonl").readline())["prompt"]
f = open("/data/catl/glm53_bench/results/route_a/speed_bench/pure-p/c64/eval.jsonl")
e0, e1 = json.loads(f.readline())["prompt"], json.loads(f.readline())["prompt"]
wid, e0id, e1id = [tok.encode(x, add_special_tokens=False) for x in (w0, e0, e1)]
lcp = lambda a, b: next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
print("warmup vs eval0 LCP:", lcp(wid, e0id), "/", len(e0id), f"({lcp(wid, e0id)/len(e0id):.4%})")
print("eval0  vs eval1 LCP:", lcp(e0id, e1id), "/", len(e0id), f"({lcp(e0id, e1id)/len(e0id):.4%})")
'

# 4. 查看全量 21 点位汇总表与 PD 配比测算表
cat /data/catl/glm53_bench/results/route_a/summary.csv
cat /data/catl/glm53_bench/results/route_a/report/pd_sizing_table.csv
```
