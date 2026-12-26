# GLM-5.3 离线 KV + Mooncake —— 启动与冒烟

> **执行场景：全部命令在容器内直接执行**（已在 8 卡容器上实测跑通）。
> 不涉及任何远程登录、宿主机操作或跨机拷贝。
>
> 实测结果：688 个 chunk 灌入 mooncake → GLM-5.3（TP=8）加载 405 秒 →
> 离线推理 Q3/Q5/Q8 全部命中 mooncake 并输出正确结果。

---

## 一、前置条件

在容器内先确认三件事：

```bash
# 1) 能看到 8 张卡
python3 -c "import torch, torch_ttcu; print(torch.ttcu.device_count())"
#    期望输出 8

# 2) mooncake 组件已装
python3 -c "from mooncake.engine import TransferEngine; print('OK')"
command -v mooncake_master mooncake_http_metadata_server xpyd

# 3) 离线 KV 导出存在（688 个 .data + manifest.json）
ls ${EXPORT_DIR:-/data/ningde/cache_code/d_decouple_export/kv_cache}/*.data | wc -l
#    期望输出 688
```

若第 1 项输出 `0`，说明容器没映射 TTCU 设备节点，见 **§六.6**。
若第 2 项失败，先装组件（见 **§二**）。

---

## 二、组件安装（离线）

```bash
# 离线包解压后，脚本会自动找到同级的 wheels/ 目录
bash /root/pd_offline/install_pd_extra.sh

# 只查状态
bash /root/pd_offline/install_pd_extra.sh --check
```

期望输出：

```
  ✅ 离线 wheel 目录可用：/root/pd_offline/wheels（3 个文件，40M）
  ✅ 模式：完全离线（--no-index，不访问网络）
  ✅ 已齐全（libibverbs1 / rdma-core / ibverbs-providers）
Successfully installed colorlog-6.12.0 mooncake_transfer_engine_non_cuda-0.3.14 xpyd-proxy-1.8.0
  ✅ 全部就绪
```

> **容器重建后需要重跑这一步**（包装在容器可写层里）。

---

## 三、快速开始

```bash
# 一键起全部：mooncake 服务 → 灌 KV → decoder
cd /root/deploy && bash start_all.sh

# 只查状态（不会启动任何东西）
bash start_all.sh --check

# 跳过灌 KV（store 里已有数据时）
bash start_all.sh --skip-load

# 单独冒烟（不加载模型、不占 GPU，约 5 秒）
bash smoke.sh
```

`start_all.sh --check` 输出示例：

```
=== 状态 ===
  mooncake master  : 1 个进程
  metadata server  : 1 个进程
  loader(常驻)     : 2 个进程
  master_key_count : 688
  decoder health   : 200
  GPU 进程数       : 10
```

`smoke.sh` 输出示例（实测约 5 秒）：

```
=== mooncake 单机冒烟 ===
  PASS  服务在运行: mooncake_master
  PASS  服务在运行: mooncake_http_metadata
  info  master_key_count = 688
  PASS  store 内有 key（688）
  PASS  loader 常驻中
  样本: -SEP-data-SEP-GLM-5.3@1@0@10e668721edeeefb@uint8@pp_stage%0.data  14110720 B
  段  : 1 GiB  (小段以加快 setup)
  PASS  setup rc=0  hostname=127.0.0.1:12737  (0.1s)
  PASS  is_exist = 1
  PASS  跨进程 get  14110720 B  字节一致
  PASS  batch_get_into [14110720]  内容一致=True
  skip  并发测试（默认关闭，需 CONC=N 显式打开）
  结果: 全部通过（4 项）
=== 结果: 全部通过 ===
```

---

## 四、文件清单

| 文件 | 用途 |
|---|---|
| `start_all.sh` | **一键启动**：mooncake → 灌 KV → decoder，含状态检查 |
| `smoke.sh` | **单机独立冒烟**：验证存储链路，不加载模型、不占 GPU |
| `smoke_mooncake.py` | 冒烟的 python 实现（被 `smoke.sh` 调用） |
| `start_mkc.sh` | 只起 mooncake master + metadata server |
| `start_decoder.sh` | 只起 decoder（GLM-5.3, TP=8, port 26300） |
| `decoder-mooncake.yaml` | LMCache 配置（`remote_url=mooncakestore://`） |
| `load_keepalive.py` | 把 FS 格式导出灌进 mooncake（**必须常驻**） |
| `test_offline.py` | 按题号测离线推理 |

### 手动分步（等价于 `start_all.sh`）

```bash
# 1) 起 mooncake 服务
bash /root/deploy/start_mkc.sh

# 2) 灌 KV（注意：进程必须常驻）
setsid python3 -u /root/deploy/load_keepalive.py \
  /data/ningde/cache_code/d_decouple_export/kv_cache 32 --keep-alive \
  > /root/mkc/load.log 2>&1 < /dev/null &

# 3) 起 decoder（约 6-7 分钟加载模型）
bash /root/deploy/start_decoder.sh

# 4) 等就绪
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:26300/health
#    200 即就绪

# 5) 跑题
python3 /root/deploy/test_offline.py 26300 3,5,8
```

---

## 五、环境变量

所有路径都通过环境变量覆盖，不写死在脚本里：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `EXPORT_DIR` | `/data/ningde/cache_code/d_decouple_export/kv_cache` | 688 个 chunk 的位置 |
| `PORT` | `26300` | decoder 端口 |
| `META` | `http://127.0.0.1:58180/metadata` | metadata server |
| `MASTER` | `127.0.0.1:50151` | mooncake master |
| `SEG_GB` / `BUF_GB` | `1` / `1` | 冒烟用的内存段（小段才快） |
| `CONC` | `0` | 并发测试数，0=关闭 |

用法示例：

```bash
EXPORT_DIR=/other/path/kv_cache bash smoke.sh
PORT=26400 bash start_decoder.sh
```

---

## 六、必须知道的六个坑

### 1. `local_hostname` —— 最贵的一个坑

`decoder-mooncake.yaml` 的 `extra_config` **必须**有这一行：

```yaml
local_hostname: "127.0.0.1"
```

它是 mooncake `setup()` 的第一个必需参数。缺了它：

- `store.setup()` **仍然返回成功**，日志还打印 `Mooncake store setup completed successfully`
- 但 C++ client 根本没建出来
- 之后**所有**调用返回 `-600 (Client is not initialized)`
- 表现：lookup 认为命中（expected 1024 tokens），retrieve 拿到 0

> **排查要点**：当一个 API 的**所有**调用统一返回同一错误码时，先怀疑客户端初始化，而不是数据。
> 判断方法：打印 `is_exist` 的返回值，若是 `-600` 而不是 `0/1`，就是 client 没建起来。

### 2. mooncake 数据存在客户端内存段里

灌数据的进程**一退出**，segment 被回收 → master 只剩 key 索引 →
`master_key_count` 掉回 0、数据读不到。

所以 `load_keepalive.py` 灌完会 `while True: sleep(3600)` 常驻。
`start_all.sh` 和 `smoke.sh` 都会检查它是否还在。

自查：

```bash
pgrep -f load_keepalive            # 应该有进程
curl -s http://127.0.0.1:9003/metrics | grep master_key_count   # 应该是 688
```

### 3. 不要看 `cached_tokens`

`usage.prompt_tokens_details.cached_tokens` **恒为 0**，这是测量假象——
LMCache 走外部 KV，不写入 vLLM 自己的 prefix-cache 统计。

正确判据：

```bash
# 命中日志
grep -a 'LMCache hit' /root/pd/decoder_mooncake.log | tail -3

# mooncake 侧确实被查过
curl -s http://127.0.0.1:9003/metrics | grep master_exist_key_requests_total
```

### 4. metadata server 必须绑 127.0.0.1

绑 `0.0.0.0` 会被安全策略拒绝启动：

```
RuntimeError: HTTP Metadata Server refuses to bind 0.0.0.0:58180 without an
authentication token ...
```

三个办法任选：`--host 127.0.0.1`（推荐）/ 设 `MC_METADATA_HTTP_TOKEN` /
`MC_METADATA_HTTP_ALLOW_INSECURE=1`。

另外**必须用 `setsid` 启动**，否则启动它的 shell 退出会把子进程带走。
`start_mkc.sh` 已处理这两点。

### 5. `pgrep` 匹配长进程名要用 `-f`

`mooncake_http_metadata_server` 超过 15 字符，
`pgrep -c mooncake_http_metadata` **永远返回 0**（会误判为"服务没起"）。

必须：`pgrep -f mooncake_http_metadata`

### 6. 容器必须映射 TTCU 设备节点

容器是 `--privileged` 但没映射设备时，容器内 `/dev/ttcu*` 为空：

```
torch.ttcu.device_count() = 0
报错：TOKENFORCE driver is not loaded
```

`--privileged` 只放开 cgroup 限制，**不会自动创建设备节点**。

自查：

```bash
ls /dev | grep -c ttcu     # 应为 9（8 卡 + ttcuctl）
```

若为 0，需要容器重建时显式映射设备（8 张卡 + `ttcuctl`）。

---

## 七、配置必须与 manifest 逐字对齐

对齐对象：`$EXPORT_DIR/../manifest.json`

```
[ ] chunk_size = 1024                       与 manifest 一致
[ ] pre_caching_hash_algorithm = sha256_cbor_64bit
[ ] PYTHONHASHSEED = 100126
[ ] PP_STAGE_COUNT = 4  (+ PP_LAYER_PARTITION=18,20,20,20)
[ ] extra_config.local_hostname = 127.0.0.1   ★ 最易漏
[ ] extra_config.master_server_address
[ ] extra_config.metadata_server
[ ] global_segment_size ≥ 导出总量（8.5 GiB）
[ ] 灌数据进程常驻
```

> **关于模型路径**：key 里的 `model_name` 取自**导出时**的路径（`manifest.json` 的
> `model_path` 字段），与启动命令里的 `--model` 参数无关。所以只要导出时是哪个路径，
> 配置里的 `chunk_size`/hash/seed 对齐就能命中，不必强求目录名一致。
> 实测确认：导出记录的是 `/data/GLM-5.3`，而实际加载 `/data/models/glm-5.3`，仍能命中。

---

## 八、实测数据

| 项 | 值 |
|---|---|
| chunk 数 | 688（8.50 GiB） |
| 灌入速度 | ~1100 MiB/s，7.8 秒 |
| decoder 加载 | 405 秒（141 个 safetensors） |
| KV 池 | 433,152 tokens（32K 上下文并发 13.54x） |
| 冒烟 setup | 0.1 秒（1 GiB 段） |
| 推理 Q3 (1848 tok) | 1.9 秒 / 64 token，命中 |
| 推理 Q5 (3563 tok) | 2.2 秒，命中 |
| 推理 Q8 (6136 tok) | 2.6 秒，命中 |

---

## 九、已知限制

- 只有 `prompt ≥ chunk_size(1024)` 的题才会命中。Q1（132 tok）、Q2（990 tok）天然 0 命中，
  这不是故障。
- `glm-5.3-flash` 无法在本栈运行：TTCU kernel `op_sparse_fwd_kvcache_mla` 要求
  `qk_head_size=576`，而该模型 `qk_rope_head_dim=0` 只能算出 512。
- `qwen3.8-27b-fp8` 加 LMCache connector 会报
  `Failed to promote local KV cache specs`（混合模型 GQA+GDN，KV spec 无法统一）。
- 并发测试默认关闭：mooncake 每个 client 都要注册内存段并向 master 注册，多开时
  master 易出现 `failed to deserialize rpc return value`。这是 client 侧压力问题，
  不影响单请求链路。需要时用 `CONC=N` 显式打开。

---

## 十、排障速查

| 现象 | 可能原因 | 检查点 |
|---|---|---|
| `device_count = 0` / `TOKENFORCE driver is not loaded` | 容器未映射设备 | `ls /dev \| grep -c ttcu` 应为 9 |
| `is_exist = -600` | `local_hostname` 缺失 | yaml 的 `extra_config` |
| `master_key_count = 0` | loader 退出了 | `pgrep -f load_keepalive` |
| lookup 命中但 retrieve 为 0 | 同 `-600` | 同上 |
| `cached_tokens` 一直 0 | 正常现象 | 改看 `LMCache hit` 日志 |
| metadata server 起不来 | 绑了 0.0.0.0 | `start_mkc.sh` 的 `--host` |
| 状态显示 metadata 0 个进程但实际在跑 | `pgrep` 未加 `-f` | 用 `pgrep -f` |
| 短 prompt 不命中 | 正常现象 | 用 ≥1024 token 的题 |
