# examples/offline_decoder — D 侧解耦（离线）运行副本

本目录是 D 侧离线交付的运行脚本，**起服务 + 发请求 + 题目**三件套齐备，可独立工作：

| 文件 | 用途 |
|---|---|
| `start_decoder_offline.sh` | 启动离线 decoder（无 mooncake/proxy/P/RDMA 依赖，fs:// 读本地 KV cache） |
| `lmserver-decoder-fs.yaml` | decoder 配置（`remote_url: fs://host:0{CACHE_DIR}/kv_cache`） |
| `send_questions.py` | 逐题流式发请求，机器可核：**全量输出** + ttft/tps/total/n_out_tokens 存 JSON；**默认 chat 模式**，支持 `--limit N` 单题冒烟 |
| `test_questions.txt` | 题目文件（与生成 cache 时所用一致，20 题，128~16384 tokens） |

## 导出/导入 KV cache 的配置一致性

导出的 `kv_cache/*.data` 与**生成 cache 时的推理配置强绑定**——下列任一项与生成时不一致，
轻则命中失败（该题退化为本地 prefill，输出仍正确），重则装载报错。使用/交付前请逐项核对。

| 配置项 | 生成 cache 时的取值 | 说明 / 不一致的后果 |
|---|---|---|
| 模型 | **GLM-5.3** | 模型路径是 KV key 第一段（`/data/GLM-5.3@1@0@…`）；路径不同 ⇒ key 全 miss |
| 模型精度 | FP8 权重 + `--kv-cache-dtype fp8_ds_mla`（KV 以 fp8 字节存储） | dtype 参与 key；换 bf16/fp16 ⇒ 全 miss |
| KV dtype | `uint8` | key 第 5 段 `@uint8@`，由 fp8_ds_mla 决定 |
| 分词器 | `AutoTokenizer.from_pretrained(model_path, use_fast=True)`，`encode(text, add_special_tokens=False)` | 分词结果不同 ⇒ 前缀哈希链不同 ⇒ 全 miss |
| prompt tokens | 与发题时**逐 token 一致**（chat 模式含模板 `<\|user\|>\n题干\n<\|assistant\|>\n`，约 +4 token） | 从首个不同 token 所在 chunk 起 miss |
| 哈希算法 | `sha256_cbor_64bit` 前缀链：`hash((prefix, chunk_tokens, ()))` 取前 8 字节大端 | 算法/输入结构不同 ⇒ 全 miss |
| PYTHONHASHSEED | `100126`（NONE_HASH = hash("100126")，作为链初值） | 与生成侧不同 ⇒ 全 miss（启动脚本已内置） |
| LMCache chunk_size | **1024 token** | 命中粒度；D 侧 lookup 只查整 chunk，尾段 <1024 token 本地重算 |
| vLLM block_size | 64 | 不参与 key；由模型/MLA 结构决定的分块大小 |
| layer 数 | 78 model 层 + 21 indexer 层 | 层信息在文件字节布局中（不进 key）；布局不符 ⇒ 报错或输出错乱 |
| P 侧并行策略 | **PP4**：每个 stage 内 attention 采用 **SP32**、MoE 采用 **TP4 × EP8** | P 侧每 stage 内部并行策略不影响 D 侧使用 |
| PP stage / 分区 | **4**，分区 **`18,20,20,20`**；full-indexer 层按绝对编号落点 6/5/5/5） | key 带 `@pp_stage%0..3`；**`PP_STAGE_COUNT=4` 与 `PP_LAYER_PARTITION=18,20,20,20` 必须设置**（脚本已内置默认值），否则 per-stage 层计数错 ⇒ 装配错乱 |
| TP | D 侧 **TP8**（H200 8 卡）；key 中 world_size 已折叠为 **1**（MLA `save_only_first_rank`） | 与 D 侧 TP 配置无关，任意 TP 都能用同一份 cache |
| KV shape | 每对象 `[1, T, 13780]` uint8：每 token 一行 13780 B，行内两大段 = model 段（n_model×656）+ indexer 段（n_full×132）；统一满行取各 stage 最大 = 20×656+5×132，stage0（18+6 层）有效内容 12,600 B/行，行尾 1,180 B 不写 | 与 P 侧存储逐字节一致（fs 与 mooncake 路径已做指纹级比对） |
| 文件大小 | 满 chunk = 1024 × 13780 = **14,110,720 B**；尾 chunk = tokens × 13780（stage0 按 12,600/行有效） | 大小不符 ⇒ 数据不完整 |
| 启动参数（生成 cache 的 D 侧） | `TP8 / fp8_ds_mla / max-model-len 180288 / PP_STAGE_COUNT=4 / PP_LAYER_PARTITION=18,20,20,20 / PYTHONHASHSEED=100126 / served-model-name vllm` | 均已内置在 `start_decoder_offline.sh`，勿改 |

## KV cache 字节排布（wire 布局）

### 总原则

- model 层 656B = [512B fp8 c_kv | 16B fp32 scale（4×4B） | 128B bf16 k_pe]
- indexer 层 132B = [128B fp8 k | 4B fp32 scale]
- 每 stage 行内两大段：**[model 段 n_model×656][indexer 段 n_idx×132]**，
  按 (model, indexer) 分段而非层对交错；object 形状 [1,1,T,row]

### GLM-5.3（不等段，PP=[18,20,20,20]）

| stage | 层窗口 | model 段 | indexer 段（full 层落点） | stage 内容 | 统一满行 |
|---|---|---|---|---|---|
| stage0 | [0,18) | 18×656=11,808 | 6×132=792（0,1,2,6,10,14） | **12,600** | 13,780 |
| stage1 | [18,38) | 20×656=13,120 | 5×132=660（18,22,26,30,34） | 13,780 | 13,780 |
| stage2 | [38,58) | 20×656=13,120 | 5×132=660（38,42,46,50,54） | 13,780 | 13,780 |
| stage3 | [58,78) | 20×656=13,120 | 5×132=660（58,62,66,70,74） | 13,780 | 13,780 |

- 统一满行 = max(stage 内容) = **13,780B**；stage0 行尾 1,180B 不写
- model 块 656B = model 页内本 token 的完整语义行；indexer 块 132B =
  本 token 的语义 **[k 128B | scale 4B]**——P 页内平面布局（k 区
  [0, 64×128) 连排 + scale 区 [64×128, 64×132) 连排）的两个对齐视图，
  D 侧按同样偏移拆写回页。满页整页还原；部分页（尾 chunk tokens%64≠0
  的末页）覆盖全部有效区（k [0,128m) + scale [8192,8192+4m)），页内
  垃圾区不写不读

## 运行环境安装（基线镜像内装三件套）

无需专门构建镜像：直接在基线镜像 `vllm/vllm-openai:v0.26.0-cu129` 的容器内安装
**LMCache / LMCache-GPU / mooncake-transfer-engine** 三个组件即可。

### 1. 启动容器（挂载两个代码库与模型/缓存目录）

```bash
docker run -d --name {DECODE_CONTAINER} --runtime nvidia --gpus all --privileged \
  --net host --entrypoint /bin/bash \
  -v /path/your/LMCache:/workspace/LMCache \
  -v /path/your/LMCache-GPU:/workspace/LMCache-GPU \
  -v /path/your/models:/data \
  -v /path/your/d_decouple_export:/data/d_decouple_export \
  vllm/vllm-openai:v0.26.0-cu129 -c 'sleep infinity'
```

### 2. 容器内安装三件套

```bash
pip install wheel grpcio-tools grpcio-observability     # lmcache 构建期依赖

# LMCache 0.5.6（源码构建）
cd /workspace/LMCache && rm -rf build dist *.egg-info
SETUPTOOLS_SCM_PRETEND_VERSION=0.5.6 \
  pip install . --no-build-isolation --no-deps

pip install mooncake-transfer-engine==0.3.14

# lmcache-gpu（editable：指向挂载的本仓库，改代码免重装）
pip install -e /workspace/LMCache-GPU --no-build-isolation --no-deps
```

### 3. 验证

```bash
python3 -c "import lmcache, lmcache.cuda_ops, lmcache_gpu; print('ok')"
```

注意：
- 模型权重挂载到容器 /data，路径须与生成 cache 时的 {MODEL_PATH} 一致（GLM-5.3 为 `/data/GLM-5.3`）
- `SETUPTOOLS_SCM_PRETEND_VERSION=0.5.6` 必须设置（源码无 tag 时 setuptools_scm 需要）
- 基线镜像已含 RDMA 动态库（缺失时 `apt install libibverbs1 rdma-core`）


## 快速用法（cache 目录 `d_decouple_export` 已放到容器 /data 下）

```bash
# ① 宿主机：后台启动 decoder（当前目录输出 decoder_offline.log）
docker exec -d {DECODE_CONTAINER} bash -c \
  'cd /workspace/LMCache-GPU/examples/offline_decoder && bash start_decoder_offline.sh \
     --cache-dir /data/d_decouple_export --port 26300'

# ② 容器内：发请求（默认 chat 模式；单题测试可 --limit 1）
cd /workspace/LMCache-GPU/examples/offline_decoder
python3 send_questions.py --questions {question-file} --out results.json
```
