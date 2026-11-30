# Atlas 800 A2 双机 GLM-5.2：用 vLLM Benchmark 验证最大上下文

版本：V2.3，2026-10-14。新增第 11 节：固定输入 8K、输出 1K，逐步增加并发测吞吐。保留此前的上下文扩容验证流程。

**测 8K 输入 + 1K 输出吞吐，直接看第 11 节。第 0～10 节用于长上下文容量测试。**

适用环境：两台各 8 张 64 GB NPU，`quay.io/ascend/vllm-ascend:v0.23.0.post1`，GLM-5.2-w4a8c8，DP=2 / TP=8 / EP，容器 `glm52`，模型 `/models/glm52`，宿主机部署目录 `/data/glm52-deploy`。

**本次要回答的问题：在当前部署配置、客户端并发 8、每请求输出 1K 的条件下，服务最多能稳定承载多大的输入+输出上下文？** 如果还需要单请求极限，可以最后另测并发 1，不影响本轮主流程。

所有命令在对应 Linux 服务器的**宿主机 Bash** 执行。本文已做命令语法与辅助逻辑检查；第 0 节记录你提供的 128K 实测结果，更大窗口仍待现场验证。使用镜像内已有的 `vllm bench serve`，不再使用上一版的自编压力请求脚本，也不要求先排查 harness。

**已按旧版操作的用户：**重新执行第 5.1 节，覆盖服务器上的 `bench-one.sh`；两台 `case.env` 的 CASE_ID 改用本版的 `O1024` 名称。原 `serve-bench.sh` 无需重新生成。先确认旧压测已经结束、请求已排空；需要重启时按第 3 节操作。仅修改这份 Markdown 不会改变服务器上已有脚本或正在运行的测试。旧结果保留，勿与本版混用。

## 0. 从你已经完成的 128K 测试继续扩大窗口

**这轮已经跑完，不需要再执行同一条命令。** 本节直接承接你提供的现场结果，先固定 **4 个请求、每请求输出 1024 tokens** 向上探索；不把补测 8 并发作为进入 160K 的前置条件。候选窗口确定后，再按后文补 8 并发验收。

### 0.1 保存这轮基线结果

已完成命令：

```bash
# 已完成的历史命令，仅作记录，不要原样重跑。
# bash /data/glm52-deploy/ctx-bench/bench-one.sh 4 101 quick-1k-r2
```

| 项目 | 已收到的现场结果 |
| --- | --- |
| 服务窗口 | 131072 tokens（128K） |
| 单请求输入 / 输出目标 | 129792 / 1024 tokens |
| 成功 / 失败 | 4 / 0 |
| 客户端并发上限 / 实际峰值在途请求 | 8 / 4 |
| 总输入 / 总输出 | 519168 / 4096 tokens |
| Benchmark 总耗时 | 230.27 秒 |
| 请求吞吐 | 约 0.01737 req/s，界面显示 0.02 |
| 输出总吞吐 / 输入输出总吞吐 | 17.79 / 2272.36 tokens/s |
| 平均 / P95 TTFT | 80.54616 / 149.78285 秒 |
| 平均 / P95 TPOT | 121.82 / 190.10 毫秒 |
| 平均 / P95 端到端耗时 | 205.17270 / 226.99244 秒 |
| Speculative acceptance rate / length | 20.34% / 1.61 |
| 两台日志关键词检查 | 你反馈未匹配到所查 OOM、异常退出、抢占/重算关键词 |
| 当前结论 | 128K 档的本轮 4 请求完成；8 并发、长稳和性能阈值验收尚未完成 |

原始结果保留在：

```text
/data/glm52-deploy/ctx-bench/results/L131072-C8-O32768-r1/quick-1k-r2-n4-seed101-margin256/result.json
```

路径中的 `O32768` 是旧 CASE_ID 标签，本轮实际输出配置已经是 `1024`；不要修改原始记录假装标签当时已更新。新档位统一使用 `O1024`。上表是用户提供结果的整理，不代表本文作者已远程操作服务器，也不凭日志关键词检查就宣布完整硬件验收通过。

### 0.2 开始下一档前，确认没有旧测试干扰

停止其他 agent/网关向服务发新请求；停止旧监控循环，下一档重新启动监控。**不要只改 case.env 后直接跑 benchmark：case.env 本身不会改变已经运行的模型窗口。**

node0 查看运行和排队请求，必须确认两侧都已归零；如无法排空，保存旧日志并按下一步重启两侧服务：

```bash
docker exec glm52 bash -lc '
curl -fsS http://127.0.0.1:8000/metrics |
grep -E "^vllm:num_requests_(running|waiting)\{"
'
```

node0 确认 benchmark 输出是 1K：

```bash
grep -n '^OUT_LEN=' /data/glm52-deploy/ctx-bench/bench-one.sh
```

应为 `OUT_LEN=1024`。若还是旧值，修改后检查：

```bash
sed -i.bak 's/^OUT_LEN=.*/OUT_LEN=1024/' /data/glm52-deploy/ctx-bench/bench-one.sh
bash -n /data/glm52-deploy/ctx-bench/bench-one.sh
```

两台确认测试启动脚本已经存在、窗口由 CTX_LEN 控制：

```bash
bash -n /data/glm52-deploy/serve-bench.sh
grep -nF 'CTX_LEN' /data/glm52-deploy/serve-bench.sh
```

预期看到 `--max-model-len "${CTX_LEN:?请传入CTX_LEN}"`。若脚本缺失或仍硬编码长度，先按第 3.1 节生成/核对；已有正确脚本不需要重复生成。

### 0.3 两台设置下一档 160K

**910B-1 和 910B-2 都执行相同内容：**

```bash
cat > /data/glm52-deploy/ctx-bench/case.env <<'ENV'
CTX_LEN=163840
CASE_ID=L163840-C8-O1024-r1
ENV
```

CASE_ID 中的 C8 表示 benchmark 客户端配置上限；本节 N=4，因此最多只有 4 个在途请求，不能按 8 请求解释。首次使用该 CASE_ID；如果已经试过，应把两台末尾同步改成 `r2` 等新编号，避免启动日志重名。

### 0.4 两台重启，清理旧 worker

先在 **两台都执行完**：

```bash
docker stop -t 60 glm52 && docker start glm52
```

这一步会中断服务，容器起来后还必须执行下面两条模型启动命令。

**910B-1 执行：**

```bash
docker exec -d glm52 bash -c '
set -eu
set -a
source /deploy/ctx-bench/case.env
set +a
mkdir -p /deploy/ctx-bench/logs
LOG=/deploy/ctx-bench/logs/${CASE_ID}-node0.log
test ! -e "$LOG"
exec bash /deploy/serve-bench.sh 0 10.157.64.7 bond0 10.157.64.7 > "$LOG" 2>&1
'
```

**随后立即在 910B-2 执行：**

```bash
docker exec -d glm52 bash -c '
set -eu
set -a
source /deploy/ctx-bench/case.env
set +a
mkdir -p /deploy/ctx-bench/logs
LOG=/deploy/ctx-bench/logs/${CASE_ID}-node1.log
test ! -e "$LOG"
exec bash /deploy/serve-bench.sh 1 10.157.64.8 bond0 10.157.64.7 > "$LOG" 2>&1
'
```

IP/网卡沿用原部署。不要重复提交启动命令，也不要等待 node0 单独就绪。

### 0.5 确认 160K 已生效，再开始测试

两侧日志查看命令分别为：

```bash
# 910B-1
source /data/glm52-deploy/ctx-bench/case.env
tail -n 80 -F "/data/glm52-deploy/ctx-bench/logs/${CASE_ID}-node0.log"
```

```bash
# 910B-2
source /data/glm52-deploy/ctx-bench/case.env
tail -n 80 -F "/data/glm52-deploy/ctx-bench/logs/${CASE_ID}-node1.log"
```

启动失败就记录失败原因，不提交 benchmark。日志查看终端 Ctrl+C 只退出 tail。

在 node0 压测终端，若新开了 Bash，先重新输入/导出 Key：

```bash
read -r -s -p '输入当前服务 API Key: ' OPENAI_API_KEY
printf '\n'
export OPENAI_API_KEY
curl -fsS --max-time 10 http://127.0.0.1:8000/health
curl -fsS --max-time 30 http://127.0.0.1:8000/tokenize \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"glm-52","prompt":"hello"}'
```

返回必须包含 **`"max_model_len":163840`**。若仍是 131072，说明服务窗口没有生效，不能继续。随后按第 4 节开启本轮两侧监控，确保 source 的是新 case.env。

### 0.6 在 node0 跑 160K / 4 请求 / 输出 1K

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 4 101 explore160-1k
```

开头必须打印：

```text
L=163840 P=162560 O=1024 C=8 N=4 seed=101 margin=256
```

初测使用与 128K 基线相同 seed=101，重启后缓存已重新建立；不同长度的数据不保证逐 token 相同，仍需记录前缀命中情况。复测时更换 seed。

完整跑满的预期统计为：

```text
Successful requests: 4
Failed requests: 0
Total input tokens: 650240       # 实际分词可能有少量偏差，要核对逐请求明细
Total generated tokens: 4096
```

结果路径：

```text
/data/glm52-deploy/ctx-bench/results/L163840-C8-O1024-r1/explore160-1k-n4-seed101-margin256/result.json
```

用第 6.1 节的检查脚本验证时，设置为本轮路径，EXPECTED 从 32 改为 **4**，CTX_LEN 为 **163840**，margin 仍为 **256**。再按第 6 节核对两台日志、排队/抢占与测后恢复。**只有本轮正常结束后再进入下一档。**

若同一目录已经存在，不删除旧结果；改阶段名如 `explore160-1k-r2`。不要原样重跑你消息末尾的历史命令，那只会碰到旧结果目录，并不会扩大窗口。

### 0.7 160K 完成后测 192K，再测 256K

160K 正常完成后，**两台**更新：

```bash
cat > /data/glm52-deploy/ctx-bench/case.env <<'ENV'
CTX_LEN=196608
CASE_ID=L196608-C8-O1024-r1
ENV
```

重复 **0.4 两侧重启/启动 → 0.5 核对窗口=196608、开启新监控**，然后只在 node0 执行：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 4 101 explore192-1k
```

192K 正常完成后，**两台**更新：

```bash
cat > /data/glm52-deploy/ctx-bench/case.env <<'ENV'
CTX_LEN=262144
CASE_ID=L262144-C8-O1024-r1
ENV
```

再次重复 **0.4 → 0.5，核对窗口=262144**，然后 node0 执行：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 4 101 explore256-1k
```

每一档只是候选配置，必须在模型有效窗口和当前后端支持范围内。启动拒绝目标长度、KV 不足、OOM、引擎错误或持续重算时，停止递增，按第 8 节分类并回退/细测；不要强制绕过模型限制。

| 档位 | 单请求目标输入 | 单请求输出 | 4 请求预期输入合计 | 4 请求预期输出合计 | 状态 |
| --- | ---: | ---: | ---: | ---: | --- |
| 128K | 129792 | 1024 | 519168 | 4096 | 已收到本轮成功结果 |
| 160K | 162560 | 1024 | 650240 | 4096 | 待测 |
| 192K | 195328 | 1024 | 781312 | 4096 | 待测 |
| 256K | 260864 | 1024 | 1043456 | 4096 | 待测 |

本节保持输出 1K、请求数 4，输入随窗口增加；不是把同一份 128K 输入在更大上限下重复运行。仅增大服务窗口却不加长实际输入，不能验证更长上下文。

### 0.8 探索完成后再补 8 并发验收

如果目标仍是 8 并发，选择已通过的候选档位（先按同样步骤启动该档并确认窗口），再执行：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 8 303 verify8-1k
```

通过后再执行：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 32 404 confirm8-1k
```

输出仍固定 1024。这两步结果与 4 请求探索分别记录。若 4 请求能完成而 8 并发不满足性能/容量要求，分别给出两种负载下的结论，不要求你在探索每一档之前反复补测 128K。

---

## 1. 测试方法与统一口径

### 1.1 先固定输出和并发，只增加窗口

本文 K=1024 tokens。“128K 上下文”指输入与输出合计 131072；如果你要的是 **128K 纯输入再输出 1K**，总窗口至少需要 132096 tokens；本文仍按输入+输出合计的窗口档位测试。

本版按你的要求固定每请求输出为 **1K（1024 tokens）**。随机数据经解码/重新分词后可能略有偏差，第一轮每请求输入先预留 `256` token 余量：

```text
L = 服务端 --max-model-len
O = 1024                         # 每个请求的输出长度
P = L - O - 256                   # benchmark 的目标输入长度
客户端并发 = 8
```

| 窗口档位 | L：服务端窗口 | 输入理论上限 L−O | 本文初测输入 P | 输出 O | 客户端并发 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 128K | 131072 | 130048 | 129792 | 1024 | 8 |
| 160K | 163840 | 162816 | 162560 | 1024 | 8 |
| 192K | 196608 | 195584 | 195328 | 1024 | 8 |
| 224K，边界细测用 | 229376 | 228352 | 228096 | 1024 | 8 |
| 256K | 262144 | 261120 | 260864 | 1024 | 8 |

256 token 是测试构造余量，**不是 OOM 安全余量，也不是生产 agent 的预算策略**。结果必须记录实际输入/输出长度；不能把接近窗口的测试声称为精确填满每一个 token。最终候选可以把余量缩小到 0 复测，见第 7 节。

### 1.2 8 并发验收流程（当前继续探索先按第 0 节）

```text
设置窗口并重启两节点
        ↓
检查启动成功、实际窗口正确
        ↓
启动两节点监控
        ↓
8 个请求 / 最大并发 8：初筛
        ↓ 通过
32 个请求 / 最大并发 8：持续补位确认
        ↓ 通过
记录容量与性能 → 增加窗口 → 重复以上步骤
        ↓ 某档失败
在最后通过档与失败档之间细测 → 确认候选 → 写结论
```

32 个请求、最大并发 8 表示最多 8 个在途请求，完成一个后补上一个，直到 32 个结束；不是同时发送 32 个请求。8/32 是本文实验安排，不是厂商验收标准。输出改为 1K 后，长输入预填充仍可能耗时较久；本轮结果只覆盖 1K 输出负载。

### 1.3 什么条件固定不动

原文档的以下参数保持不变：

| 项目 | 固定值 |
| --- | --- |
| DP / TP / EP | 2 / 8 / 开启 |
| `--max-num-seqs` | **16**，不采用上一版手册的 2 |
| `--max-num-batched-tokens` | 4096 |
| `--gpu-memory-utilization` | 0.95 |
| MTP | 原配置 3 个 speculative tokens |
| 图模式 | 原配置 `FULL_DECODE_ONLY` |
| Prefix cache | 保留原配置开启；测试数据固定前缀长度为 0，各轮使用不同 seed |
| 请求接口 | 直连 node0 的 `/v1/completions` |
| 输入/输出分词器 | 当前挂载模型的 tokenizer |

新测试脚本显式开启 chunked prefill，所有档位一致。`max-num-seqs=16` 是引擎调度参数；benchmark 的并发 8 是客户端参数，两者不是同一个设置。

保持其他条件不变，才能把结果变化归因于上下文长度。若必须改变 batch、内存比例、MTP 或拓扑，应结束当前系列，另起一组结果，不能与前一组混用。

## 2. 一次性准备

### 2.1 确认模型窗口与软件支持

两台宿主机分别执行：

```bash
npu-smi info
docker exec glm52 python3 -c 'import json; c=json.load(open("/models/glm52/config.json")); print({k:c.get(k) for k in ["architectures","max_position_embeddings","rope_scaling","rope_parameters"]})'
docker exec glm52 python3 -c 'import importlib.metadata as m; print({p:m.version(p) for p in ["vllm","vllm-ascend","torch","torch-npu"]})'
```

现场量化模型的有效窗口必须允许目标长度。不要通过改模型 config 或设置 `VLLM_ALLOW_LONG_MAX_MODEL_LEN=1` 绕过限制。

作为范围依据：查阅时官方原始模型 config 标注 `max_position_embeddings=1048576`；Ascend v0.23.0 的 A2 双机 w4a8c8 示例使用 `40000`，1M 场景仅在 A3 验证。因此本手册的更长窗口都是**待实测候选**，不预设 A2 一定能到 256K 或 1M。[官方模型配置](https://huggingface.co/zai-org/GLM-5.2/blob/main/config.json)、[Ascend GLM-5.2 部署说明](https://docs.vllm.ai/projects/ascend/en/v0.23.0/tutorials/models/GLM5.2.html)

### 2.2 两台备份原入口和版本

```bash
umask 077
mkdir -p /data/glm52-deploy/ctx-bench
BASELINE=/data/glm52-deploy/ctx-bench/baseline-$(date +%Y%m%d-%H%M%S)
mkdir -p "$BASELINE"
cp -p /data/glm52-deploy/serve.sh "$BASELINE/serve.sh"
docker inspect --format '{{.Image}}' glm52 > "$BASELINE/image-id.txt"
docker image inspect --format '{{json .RepoDigests}}' \
  quay.io/ascend/vllm-ascend:v0.23.0.post1 > "$BASELINE/image-digest.txt"
sha256sum /data/models/GLM-5.2-w4a8c8/config.json > "$BASELINE/config.sha256"
npu-smi info > "$BASELINE/npu-before.txt"
printf '%s\n' "$BASELINE"
```

记录两节点组件版本、模型来源/修订号并比较一致性。原启动脚本含凭据，按内部配置文件保管。确保没有其他业务占用测试服务；将正常流量从入口摘除。

### 2.3 在 node0 检查 benchmark 参数

```bash
docker exec glm52 vllm bench serve --help \
  > /data/glm52-deploy/ctx-bench/bench-help.txt
```

确认支持本文使用的 `--backend`、`--tokenizer`、`--served-model-name`、`--dataset-name`、`--random-input-len`、`--random-output-len`、`--random-range-ratio`、`--random-prefix-len`、`--num-prompts`、`--max-concurrency`、`--request-rate`、`--ignore-eos`、`--seed`、`--save-result`、`--save-detailed` 和结果路径参数。

v0.23.0 的 `--random-range-ratio 0` 表示长度不随机浮动，语义不要照搬旧版本教程。若镜像内参数不同，以其 help 和实际版本为准；不要为跑 benchmark 单独升级镜像内的 vLLM。[v0.23.0 benchmark 参数](https://docs.vllm.ai/en/v0.23.0/cli/bench/serve/)

## 3. 每个档位：只改窗口，启动两台服务

### 3.1 一次性生成测试启动入口，两台执行

从**原始 `serve.sh`** 生成 `serve-bench.sh`，不使用上一版的 `serve-context.sh`。原入口保留供回退。

```bash
docker exec -i glm52 python3 - <<'PY'
from pathlib import Path
import re
src = Path('/deploy/serve.sh')
dst = Path('/deploy/serve-bench.sh')
if dst.exists():
    raise SystemExit('serve-bench.sh 已存在；请检查现有文件，不自动覆盖')
s = src.read_text()
s, n = re.subn(r'--max-model-len\s+[0-9]+(?=\s|$)',
    lambda m: '--max-model-len "${CTX_LEN:?请传入CTX_LEN}"', s)
if n != 1:
    raise SystemExit('原脚本 max-model-len 格式与部署文档不一致，请核对')
for flag, value in [('--max-num-seqs', '16'),
                    ('--max-num-batched-tokens', '4096'),
                    ('--gpu-memory-utilization', '0.95')]:
    if not re.search(re.escape(flag) + r'\s+' + re.escape(value) + r'(?=\s|$)', s):
        raise SystemExit(f'{flag} 不等于基线 {value}，请先确认实际基线')
if '--no-enable-chunked-prefill' in s:
    raise SystemExit('原脚本显式禁用分块预填充，请先核对')
if '--enable-chunked-prefill' not in s:
    if s.count('--enable-prefix-caching') != 1:
        raise SystemExit('prefix caching 参数与原文不一致')
    s = s.replace('--enable-prefix-caching',
                  '--enable-chunked-prefill --enable-prefix-caching')
dst.write_text(s)
dst.chmod(0o700)
print('已生成 serve-bench.sh；原 serve.sh 未修改')
PY
bash -n /data/glm52-deploy/serve-bench.sh
```

### 3.2 两台写入相同的本轮窗口

首次从 128K 开始。每次重启实验使用新的 CASE_ID；两台 CASE_ID 与 CTX_LEN 必须相同。

```bash
cat > /data/glm52-deploy/ctx-bench/case.env <<'ENV'
CTX_LEN=131072
CASE_ID=L131072-C8-O1024-r1
ENV
```

先在**两台都执行**下面命令清理旧 worker，然后提交两侧启动命令：

```bash
docker stop -t 60 glm52 && docker start glm52
```

### 3.3 启动 node0，再立即启动 node1

node0（910B-1）：

```bash
docker exec -d glm52 bash -c '
set -eu
set -a
source /deploy/ctx-bench/case.env
set +a
mkdir -p /deploy/ctx-bench/logs
LOG=/deploy/ctx-bench/logs/${CASE_ID}-node0.log
test ! -e "$LOG"
exec bash /deploy/serve-bench.sh 0 10.157.64.7 bond0 10.157.64.7 > "$LOG" 2>&1
'
```

随后 node1（910B-2）：

```bash
docker exec -d glm52 bash -c '
set -eu
set -a
source /deploy/ctx-bench/case.env
set +a
mkdir -p /deploy/ctx-bench/logs
LOG=/deploy/ctx-bench/logs/${CASE_ID}-node1.log
test ! -e "$LOG"
exec bash /deploy/serve-bench.sh 1 10.157.64.8 bond0 10.157.64.7 > "$LOG" 2>&1
'
```

IP 和网卡沿用原文；现场不同则替换。不要等待 node0 单独就绪。后台命令返回成功仅代表提交成功；如果 CASE_ID 日志已存在，后台命令会退出，应换新 CASE_ID。

两台各查本轮日志：

```bash
source /data/glm52-deploy/ctx-bench/case.env
grep -Ei 'max_model_len|chunked|KV cache|concurrency|error|traceback|memory' \
  /data/glm52-deploy/ctx-bench/logs/"$CASE_ID"-node*.log | tail -n 100
```

记录每侧 KV 容量和估算并发，不把不同 rank 的 token 数直接相加。初始化时目标单请求 KV 就装不下，也属于该档容量失败，无需等压测 OOM。

### 3.4 node0 确认服务生效

以下变量在当前宿主机 Bash 设置；新开压测终端需重新输入 Key。Key 不写入脚本。

```bash
read -r -s -p '输入当前服务 API Key: ' OPENAI_API_KEY
printf '\n'
export OPENAI_API_KEY
curl -fsS --max-time 10 http://127.0.0.1:8000/health
curl -fsS --max-time 10 http://127.0.0.1:8000/v1/models \
  -H "Authorization: Bearer $OPENAI_API_KEY"
curl -fsS --max-time 30 http://127.0.0.1:8000/tokenize \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"glm-52","prompt":"hello"}'
```

`/tokenize` 返回的 `max_model_len` 必须等于本轮 CTX_LEN。若不一致，先解决旧进程、路由或配置未生效问题，不开始测试。

## 4. 每个档位：同时开监控

### 4.1 两节点分别采集 HBM 与主机内存

两台各开一个终端，在 Bash 执行，保持运行：

```bash
source /data/glm52-deploy/ctx-bench/case.env
while true; do
  date -Is
  npu-smi info
  free -h
  sleep 5
done >> /data/glm52-deploy/ctx-bench/logs/"${CASE_ID}-$(hostname)-memory.log" 2>&1
```

### 4.2 node0 采集 KV、排队和性能指标

在另一个已设置 `OPENAI_API_KEY` 的 node0 Bash 终端：

```bash
source /data/glm52-deploy/ctx-bench/case.env
while true; do
  date -Is
  curl -fsS --max-time 10 http://127.0.0.1:8000/metrics \
    -H "Authorization: Bearer $OPENAI_API_KEY" || echo METRICS_FETCH_FAILED
  sleep 5
done >> /data/glm52-deploy/ctx-bench/logs/"${CASE_ID}-metrics.txt" 2>&1
```

每档结束后 Ctrl+C 停止监控；下一档重新 source 新配置再开始。5 秒采样可能遗漏瞬时峰值，日志中的 OOM 证据仍然有效。

重点观察 `kv_cache_usage_perc`、`num_requests_running`、`num_requests_waiting`、`num_preemptions` 和 `prefix_cache` 相关指标，以本镜像实际输出名称及 engine/rank 标签为准。[vLLM 指标定义](https://docs.vllm.ai/en/v0.23.0/design/metrics/)

HBM 可能因缓存池预分配而一直很高，不能只看 `npu-smi`。客户端 8 并发也可能在服务端排队；如果 8 个请求最终都完成但长期只在处理少量请求，应记录“8 并发入口下有排队”，不要称作“8 条满窗口同时驻留”。KV 不够时还可能抢占并重算，未必直接崩溃。[vLLM 调度与抢占说明](https://docs.vllm.ai/en/v0.23.0/configuration/optimization/)

## 5. 每个档位：运行 vLLM Benchmark

### 5.1 一次性保存 benchmark 启动脚本，仅 node0

这个脚本只是包装官方 CLI、传入参数和保存日志，不自行实现压测客户端。它固定并发 8、输出 1024，从当前 `case.env` 读取服务窗口。

```bash
cat > /data/glm52-deploy/ctx-bench/bench-one.sh <<'SH'
#!/usr/bin/env bash
set -euo pipefail
source /data/glm52-deploy/ctx-bench/case.env
: "${OPENAI_API_KEY:?请先设置OPENAI_API_KEY}"
NUM_PROMPTS=${1:?用法：bench-one.sh 请求数 seed 阶段名 [输入余量]}
BENCH_SEED=${2:?请填写seed}
STAGE=${3:?请填写阶段名，例如quick或confirm}
MARGIN=${4:-256}
[[ "$NUM_PROMPTS" =~ ^[1-9][0-9]*$ ]] || exit 2
[[ "$BENCH_SEED" =~ ^[0-9]+$ ]] || exit 2
[[ "$MARGIN" =~ ^[0-9]+$ ]] || exit 2
[[ "$STAGE" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
[[ "$CASE_ID" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
[[ "$CTX_LEN" =~ ^[1-9][0-9]*$ ]] || exit 2
OUT_LEN=1024
IN_LEN=$((CTX_LEN-OUT_LEN-MARGIN))
(( IN_LEN > 0 )) || exit 2
RUN_ID=${STAGE}-n${NUM_PROMPTS}-seed${BENCH_SEED}-margin${MARGIN}
HOST_RESULT=/data/glm52-deploy/ctx-bench/results/$CASE_ID/$RUN_ID
mkdir -p "$(dirname "$HOST_RESULT")"
# 防止覆盖同一轮证据；重跑请更换阶段名或seed。
mkdir "$HOST_RESULT"
printf 'L=%s P=%s O=%s C=8 N=%s seed=%s margin=%s\n' \
  "$CTX_LEN" "$IN_LEN" "$OUT_LEN" "$NUM_PROMPTS" "$BENCH_SEED" "$MARGIN" \
  | tee "$HOST_RESULT/case.txt"
cp /data/glm52-deploy/ctx-bench/case.env "$HOST_RESULT/case.env"
RESULT_DIR=/deploy/ctx-bench/results/$CASE_ID/$RUN_ID
export NUM_PROMPTS BENCH_SEED IN_LEN OUT_LEN RESULT_DIR
set +e
docker exec -e OPENAI_API_KEY -e NUM_PROMPTS -e BENCH_SEED \
  -e IN_LEN -e OUT_LEN -e RESULT_DIR glm52 bash -c '
exec vllm bench serve \
  --backend openai \
  --host 127.0.0.1 --port 8000 \
  --endpoint /v1/completions \
  --model /models/glm52 \
  --tokenizer /models/glm52 \
  --served-model-name glm-52 \
  --dataset-name random \
  --random-input-len "$IN_LEN" \
  --random-output-len "$OUT_LEN" \
  --random-range-ratio 0 \
  --random-prefix-len 0 \
  --num-prompts "$NUM_PROMPTS" \
  --max-concurrency 8 \
  --request-rate inf \
  --ignore-eos \
  --seed "$BENCH_SEED" \
  --percentile-metrics ttft,tpot,itl,e2el \
  --metric-percentiles 50,95,99 \
  --save-result --save-detailed \
  --result-dir "$RESULT_DIR" \
  --result-filename result.json
' 2>&1 | tee "$HOST_RESULT/benchmark.log"
BENCH_RC=${PIPESTATUS[0]}
set -e
printf '%s\n' "$BENCH_RC" > "$HOST_RESULT/exit-code.txt"
printf '结果目录：%s\n' "$HOST_RESULT"
exit "$BENCH_RC"
SH
bash -n /data/glm52-deploy/ctx-bench/bench-one.sh
```

`--backend openai` 在这里表示 OpenAI 兼容的 **Completions** 后端；模型仍是本地 GLM。使用该接口是为了减少 Chat 模板引入的长度变化，不需要更换原服务模型。

`--request-rate inf` 配合 `--max-concurrency 8` 持续补位；`--ignore-eos` 避免正常 EOS 提前结束输出，但仍须核对实际长度。鉴权由镜像内 benchmark 从 `OPENAI_API_KEY` 读取。[benchmark 请求实现](https://github.com/vllm-project/vllm/blob/v0.23.0/vllm/benchmarks/lib/endpoint_request_func.py)

### 5.2 先初筛：8 请求、最大并发 8

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 8 101 quick
```

运行时看双节点日志、KV 和排队。失败或长时间无进展就停止本轮；不要继续提交下一轮。如果打印在构造随机数据，可能是 tokenizer 处理长文本耗时，应区分数据准备时间与模型执行时间。

首次发现短接口/鉴权/参数错误，应修正测试配置后原档重测；这种失败不是 OOM 证据。若出现输入长度 400，按实际 token 校正余量，不能算作“已经压到了显存极限”。

### 5.3 再确认：32 请求、最大并发 8

初筛完成且第 6 节判定合格后执行：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 32 202 confirm
```

这不是循环自动跑所有窗口。**每次人工检查结果，再决定是否增加上下文。** 各轮 seed 不同、固定前缀为 0，减少跨轮缓存命中；仍要查看实际 prefix hit 情况。如果命中明显偏高，应更换数据并复测，或另建所有档位统一关闭 prefix caching 的系列。

随机数据存在 decode/re-encode 长度偏差的可能，不能只看命令上的输入长度。[随机数据构造源码](https://github.com/vllm-project/vllm/blob/v0.23.0/vllm/benchmarks/datasets/datasets.py)

## 6. 每个档位：判断是否真的通过

### 6.1 核对每条请求的实际 token 数

`--save-detailed` 用于保留每请求长度、错误和时延信息。CLI 退出码 0 不一定代表所有请求都成功，应读取 JSON 的 `completed`、`errors`、`input_lens` 和 `output_lens`。[结果统计与保存源码](https://github.com/vllm-project/vllm/blob/v0.23.0/vllm/benchmarks/serve.py)

下面检查 **confirm 的 32 个请求**。若检查 quick，改为对应结果路径、EXPECTED=8；余量也要与当次调用一致。

```bash
source /data/glm52-deploy/ctx-bench/case.env
RESULT=/data/glm52-deploy/ctx-bench/results/$CASE_ID/confirm-n32-seed202-margin256/result.json
python3 - "$RESULT" 32 "$CTX_LEN" 256 <<'PY'
import json, sys
path, expected, limit, margin = sys.argv[1:]
expected, limit, margin = map(int, (expected, limit, margin))
d = json.load(open(path))
p_target, out_target = limit-1024-margin, 1024
ins, outs, errors = d.get('input_lens'), d.get('output_lens'), d.get('errors')
if not all(isinstance(x, list) for x in (ins, outs, errors)):
    raise SystemExit('缺少每请求字段：确认 --save-detailed 和镜像版本；不能自动判通过')
lengths_ok = all(len(x) == expected for x in (ins, outs, errors))
no_errors = not any(errors)
# 初测允许输入构造产生最多128 token偏差；总窗口约束始终严格检查。
tolerance = min(128, margin)
input_ok = len(ins) == expected and all(
    isinstance(p, int) and abs(p-p_target) <= tolerance for p in ins)
output_ok = len(outs) == expected and all(o == out_target for o in outs)
window_ok = lengths_ok and all(p+o <= limit for p, o in zip(ins, outs))
passed = (d.get('completed') == expected and lengths_ok and no_errors
          and input_ok and output_ok and window_ok)
print('completed=', d.get('completed'), 'expected=', expected)
print('input_min/max=', (min(ins), max(ins)) if ins else None)
print('output_min/max=', (min(outs), max(outs)) if outs else None)
print('total_min/max=', (min(p+o for p,o in zip(ins,outs)),
                          max(p+o for p,o in zip(ins,outs))) if lengths_ok else None)
print('errors=', [e for e in errors if e][:3])
for k in ('duration', 'output_throughput', 'total_token_throughput',
          'p95_ttft_ms', 'p95_tpot_ms', 'p95_itl_ms', 'p95_e2el_ms'):
    print(k, '=', d.get(k, '未提供；查看原始结果'))
print('请求完整性检查=', 'PASS' if passed else 'FAIL')
print('还必须检查双节点日志、排队/抢占和性能阈值；此处不自动判容量验收通过')
raise SystemExit(0 if passed else 1)
PY
```

当前上游实现会读取 SSE usage 更新计数；如果现场镜像缺失 usage，客户端可能退回估算。若统计值异常，应核对该镜像实现或服务端 usage，不能以缺失、估算偏差或较短生成作为满载证据。保存明细可能较大，包含随机输出及逐 token 时延，提前确认磁盘空间。

### 6.2 “能完成”与“性能可用”分别记录

| 检查项 | 通过要求 |
| --- | --- |
| 完整性 | 8/8 初筛、32/32 确认完成，实际输出每条 1024，输入达到该轮目标 |
| 服务稳定性 | 两节点无 NPU OOM、引擎退出、异常断流、设备故障或主机 OOM |
| 调度 | 记录实际 running/waiting、抢占次数；不能因不断重算导致无法完成 |
| 首 token 延迟 | TTFT p95 在预先确定的阈值内 |
| 输出性能 | TPOT/ITL、输出吞吐与端到端时延满足阈值 |
| 测后恢复 | 请求队列可排空；短请求仍能完成 |

先填写业务阈值，例如“TTFT p95 ≤ ____ 秒，端到端 p95 ≤ ____ 秒”。尚无阈值时，可以先得出**该档完成测试且未观察到 OOM**，但性能可用性记作待判定，不因此停掉容量探索。8/32 请求的 p99 样本较少，主要作记录，候选档位要补重复测试。

集群 `Output token throughput` 是输出总吞吐，不能当成每个用户的输出速度。对于 8 并发入口，应同时看每请求 TPOT/ITL、TTFT 与排队情况。

### 6.3 测后发一个短请求

node0：

```bash
curl -sS --max-time 120 http://127.0.0.1:8000/v1/completions \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"glm-52","prompt":"用一句话介绍北京：","max_tokens":1024,"stream":false}'
```

必须收到正常 completion，结合 metrics 确认本轮负载已排空。测试中若客户端超时/中断，不要假定服务端请求已立即取消。

## 7. 增加窗口、寻找失败边界

当前已完成 4 请求基线，直接继续探索使用第 0 节的具体命令；本节保留完整 8 并发系列的通用边界查找方法。4 请求探索阶段无需先完成 8 并发验收。

### 7.1 按档位递增

128K 通过后，在**两台**修改 `case.env`：

```bash
cat > /data/glm52-deploy/ctx-bench/case.env <<'ENV'
CTX_LEN=163840
CASE_ID=L163840-C8-O1024-r1
ENV
```

然后重复 **第 3.2–3.4 节重启与检查 → 第 4 节监控 → 第 5 节 benchmark → 第 6 节判定**。不必重新生成两个脚本。

继续依次设置：

| 顺序 | CTX_LEN | CASE_ID 示例 |
| --- | ---: | --- |
| 1 | 131072 | L131072-C8-O1024-r1 |
| 2 | 163840 | L163840-C8-O1024-r1 |
| 3 | 196608 | L196608-C8-O1024-r1 |
| 4 | 262144 | L262144-C8-O1024-r1 |

若 256K 也通过，它只是“当前最大已测通过值”，还不能叫最大极限。可在模型有效窗口和后端允许范围内继续按 64K 等步长向上探索，直到找到失败档位，或明确记录测试终点/时间限制。

如果第一档 128K 就失败，不能得出“模型最多不支持 128K”的笼统结论。先分类：若确实是本系列配置在 8 并发下的容量/稳定性问题，可向下测试 112K、96K 等档位；若是 benchmark 参数、token 超限、鉴权或通信基础故障，应解决后重测。

### 7.2 在通过与失败之间缩小范围

示例：192K 通过、256K 失败：

```text
先测 224K
├─ 通过：继续测 240K
└─ 失败：继续测 208K

之后可按 8K 或 16K 精度停止细分。
```

每次仍固定输出 1K、并发 8 和其余服务参数。启动失败、OOM、执行失败和仅性能不达标应分别记录，不把所有问题都写成“崩了”。边界附近可能受碎片、实际调度和运行峰值影响，二分只是寻找候选的办法，需重复确认，不能假设一次通过就形成严格数学边界。

### 7.3 确认最终候选档位

选出候选 L 后，至少再做两次不同 seed 的 32 请求测试；连同最初确认，共三轮。每轮都检查完整性、两侧日志和性能：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 32 303 repeat1
bash /data/glm52-deploy/ctx-bench/bench-one.sh 32 404 repeat2
```

上面两条应逐条执行，第一条失败就不要继续。最终记录各轮的实际 token 范围，不只保存均值。

如果需要验证精确满窗口，将最后一个参数改成 `0`：

```bash
bash /data/glm52-deploy/ctx-bench/bench-one.sh 8 505 exact 0
```

这时要求实际 `P=L−1024`、`O=1024`；将第 6.1 节检查脚本的路径、EXPECTED 和 margin 改为本轮值，margin=0 会强制输入精确一致。若随机重分词产生超限 400，此次是输入构造失败，应调整数据后复测，不能记成 OOM。只有接近满窗口测试通过时，报告必须保留实际长度与余量，不夸大为精确满窗口。

对于生产选型，可再做更长时间的真实请求验证，并选择性能有余量的已通过档位；不需要为了本次容量探索先完成一整套 agent 验收。

## 8. 测试失败时怎么处理

| 现象 | 本轮如何归类 | 处理 |
| --- | --- | --- |
| 启动时 KV 容量不足以支持目标窗口 | 启动容量失败 | 保存日志，回到上一通过档并细测 |
| NPU out of memory / 内存分配失败 | 运行容量失败 | 停止发请求，保存两侧首个异常，重启两侧恢复 |
| HTTP 400 提示上下文超过窗口 | 测试输入/服务窗口不匹配 | 检查实际 P+O 与生效 L；修正后原档重测 |
| 鉴权、参数、模型名、接口错误 | 测试配置失败 | 修测试命令，不当作容量结论 |
| 不崩但大量抢占、重算、长时间排队 | 调度/性能受限 | 记录该档的完成能力与时延，判断是否超出 SLO |
| 长输出被截短 | 未达到测试目标 | 查 EOS、generation config、流错误或客户端超时；不可记通过 |
| 500/断流/HCCL timeout | 待定位执行故障 | 查两侧最早错误，可能是其他 worker 先 OOM 的次生现象 |
| 宿主机 OOM、共享内存不足 | 主机资源故障 | 与 NPU HBM 分开排查；增加 shm 不会增加 NPU KV 容量 |

出现故障，停止压测客户端和后续请求。`Ctrl+C` 可能只中断当前连接/日志管道，需核对仍在运行的 benchmark 与服务端 running/waiting。无法排空时，先保存日志，再在**两台**停止/启动容器，重新提交模型启动命令。

按需补采：

```bash
journalctl -k --since '30 min ago' --no-pager | \
  grep -Ei 'out of memory|oom|killed process|reset|fault'
docker inspect --format 'OOMKilled={{.State.OOMKilled}} ExitCode={{.State.ExitCode}}' glm52
```

Docker `OOMKilled=false` 不能排除 NPU OOM；容器的 sleep 主进程活着也不能证明模型 worker 活着。模型日志在本轮文件中，不是 `docker logs glm52`。

不要在同一系列中为了让某档通过临时把 0.95 改成 0.99、关闭 MTP 或降低 seqs；那是另一套配置。需要优化时另开测试系列，并对各窗口重新建立证据。

## 9. 最后得出结论

### 9.1 汇总表

第 0.1 节已单独记录现场 128K / 4 请求结果。下表为 **8 并发正式验收**，因此 128K 行仍为待测；两种负载结果不可混填。

| L | 实际输入范围 | 实际输出 | 并发/请求数 | 完成数 | TTFT p95 | TPOT p95 | 输出总吞吐 | 排队/抢占 | OOM/异常 | 结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 131072 | 待测 | 待测 | 8 / 32 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 163840 | 待测 | 待测 | 8 / 32 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 196608 | 待测 | 待测 | 8 / 32 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 262144 | 待测 | 待测 | 8 / 32 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |
| 边界细测档 | 待测 | 待测 | 8 / 32 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 | 待测 |

结论使用“完成且性能通过 / 完成但性能不达标 / 启动容量失败 / 运行失败 / 测试无效或待定位”，不要只写一个“通过/失败”掩盖原因。

### 9.2 可直接填写的结论模板

> 在双机 Atlas 800 A2、GLM-5.2-w4a8c8、镜像 digest ____、DP2/TP8/EP、seqs16、batch4096、memory utilization 0.95、原 MTP/图模式配置下：
>
> 客户端最大并发 8、每请求实际输出 1024 tokens，最大重复通过的服务窗口为 **____ tokens**；实际测试输入范围为 **____–____ tokens**，实际输入+输出范围为 **____–____ tokens**。共完成 ____ 轮、____ 个请求，未观察到 OOM/引擎退出。
>
> TTFT p95 为 ____，TPOT p95 为 ____，输出总吞吐为 ____；队列/抢占情况为 ____。性能阈值判定为 ____。
>
> 更高的 ____ 档位因 ____ 未通过。边界查找精度为 ____K，因此结论为“本配置和负载下最大已验证值”，不是模型架构或任何负载下的绝对极限。
>
> 建议实际使用窗口为 ____，依据为 ____；测试日志和 benchmark JSON 位于 ____。

如果没有测到失败档，只能写“至少支持到已测的 X 档”；若因时间限制结束，就写明未探索更高档。若实际只靠排队完成，请在结论中保留这一点。有限 benchmark 证明的是已测条件下的结果，不保证未来任意输入永不 OOM，也不验证长文回答质量。

## 10. 测完恢复或采用已通过配置

采用选定档位：两台把 `case.env` 设置为最终 L，按第 3 节重新启动，确认窗口和短请求正常后恢复入口流量。

恢复原部署：原 `serve.sh` 未改动。两台先执行：

```bash
docker stop -t 60 glm52 && docker start glm52
```

node0：

```bash
docker exec -d glm52 bash -c 'exec bash /deploy/serve.sh 0 10.157.64.7 bond0 10.157.64.7 >> /deploy/logs/node0.log 2>&1'
```

随后 node1：

```bash
docker exec -d glm52 bash -c 'exec bash /deploy/serve.sh 1 10.157.64.8 bond0 10.157.64.7 >> /deploy/logs/node1.log 2>&1'
```

检查就绪与请求成功后再恢复流量。`docker start` 只启动 sleep 容器，不自动启动模型。

测试完成后接回 agent 时，将它的窗口声明同步为已验收 L，仍须满足 `实际输入+请求输出上限≤L`。本版的容量结论对应 1024-token 输出；若实际 agent 使用更大的输出预算，应重新核算并验证。该事项放在测试完成后处理，不作为运行本手册 benchmark 的前置步骤。

## 11. 固定输入 8K、输出 1K，递增并发测吞吐

### 11.1 测试准备与口径

新脚本 `bench-throughput.sh` 与此前的 `bench-one.sh` 分开。每请求输入 **8192 tokens**、输出 **1024 tokens**，总预算 9216；不随 CTX_LEN 改变，也不再减去 margin。K 是 1024 tokens，不是字符数。

只在 **node0 宿主机**运行压测，双机服务照常运行。当前上下文窗口能容纳 9216 tokens 就无需为此修改窗口。整个系列保持窗口、DP/TP、max-num-seqs、batch tokens、MTP、缓存和显存配置不变。修改服务配置后，另建系列重新测试。客户端并发数不等于引擎同时执行的序列数，超过调度容量的请求可能排队。

先停止其他 benchmark 和业务流量，确认服务 ready、running/waiting 请求归零。宿主机需要 python3，并沿用此前已设置的 OPENAI_API_KEY。容器必须仍将 /data/glm52-deploy 挂载到 /deploy。

每轮使用独立 cache_salt，隔离不同轮次的前缀缓存，减少相同 seed 重跑的缓存影响；同轮内仍可能共享前缀。依据 [vLLM v0.23.0 completion 请求定义](https://github.com/vllm-project/vllm/blob/v0.23.0/vllm/entrypoints/openai/completion/protocol.py)。若镜像拒绝或忽略该字段，应核对缓存行为；必要时在整个新系列统一关闭前缀缓存并记录，不要静默删除参数后混入旧结果。

### 11.2 安装脚本

在 node0 执行下面整段，创建新脚本。它不会覆盖旧的 bench-one.sh。本地同名 .sh 与下面代码一致。

```bash
mkdir -p /data/glm52-deploy/ctx-bench
cat > /data/glm52-deploy/ctx-bench/bench-throughput.sh <<'SH'
#!/usr/bin/env bash
# 固定输入 8K、输出 1K；仅在 node0 运行。保持服务器配置不变。
set -euo pipefail
: "${OPENAI_API_KEY:?请先设置OPENAI_API_KEY}"
CONCURRENCY=${1:?用法：bench-throughput.sh 并发 [总请求数] [seed] [标签]}
[[ "$CONCURRENCY" =~ ^[1-9][0-9]*$ ]] || exit 2
(( CONCURRENCY <= 4096 )) || exit 2
NUM_PROMPTS=${2:-$((CONCURRENCY*8))}
BENCH_SEED=${3:-101}
TAG=${4:-measure}
SERIES=${THROUGHPUT_SERIES:-fixed8k1k-v1}
[[ "$NUM_PROMPTS" =~ ^[1-9][0-9]*$ ]] || exit 2
[[ "$BENCH_SEED" =~ ^(0|[1-9][0-9]*)$ ]] || exit 2
[[ "$TAG" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
[[ "$SERIES" =~ ^[A-Za-z0-9_-]+$ ]] || exit 2
if [[ $# -lt 2 ]] && (( NUM_PROMPTS < 64 )); then NUM_PROMPTS=64; fi
if (( NUM_PROMPTS < CONCURRENCY )); then
  echo '总请求数不能小于并发数。' >&2
  exit 2
fi
command -v python3 >/dev/null
IN_LEN=8192
OUT_LEN=1024
CACHE_SALT=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
RUN_ID=${TAG}-c${CONCURRENCY}-n${NUM_PROMPTS}-seed${BENCH_SEED}-$(date +%Y%m%d-%H%M%S)-${CACHE_SALT:0:12}
SERIES_DIR=/data/glm52-deploy/ctx-bench/throughput/$SERIES
HOST_RESULT=$SERIES_DIR/$RUN_ID
RESULT_DIR=/deploy/ctx-bench/throughput/$SERIES/$RUN_ID
mkdir -p "$SERIES_DIR"
mkdir "$HOST_RESULT"
printf 'P=%s O=%s C=%s N=%s seed=%s series=%s\n' \
  "$IN_LEN" "$OUT_LEN" "$CONCURRENCY" "$NUM_PROMPTS" "$BENCH_SEED" "$SERIES" | tee "$HOST_RESULT/case.txt"
# case.env 仅留档，不 source：该文件不会改变本脚本的输入、输出和并发。
if [[ -f /data/glm52-deploy/ctx-bench/case.env ]]; then
  cp /data/glm52-deploy/ctx-bench/case.env "$HOST_RESULT/case.env"
fi
cp "$0" "$HOST_RESULT/script.sh"
export CONCURRENCY NUM_PROMPTS BENCH_SEED IN_LEN OUT_LEN RESULT_DIR CACHE_SALT
set +e
docker exec -e OPENAI_API_KEY -e CONCURRENCY -e NUM_PROMPTS -e BENCH_SEED \
  -e IN_LEN -e OUT_LEN -e RESULT_DIR -e CACHE_SALT glm52 bash -c '
exec vllm bench serve \
  --backend openai \
  --host 127.0.0.1 --port 8000 \
  --endpoint /v1/completions \
  --model /models/glm52 \
  --tokenizer /models/glm52 \
  --served-model-name glm-52 \
  --dataset-name random \
  --random-input-len "$IN_LEN" \
  --random-output-len "$OUT_LEN" \
  --random-range-ratio 0 \
  --random-prefix-len 0 \
  --num-prompts "$NUM_PROMPTS" \
  --max-concurrency "$CONCURRENCY" \
  --request-rate inf \
  --ignore-eos --temperature 0 \
  --extra-body "{\"cache_salt\":\"$CACHE_SALT\"}" \
  --seed "$BENCH_SEED" \
  --percentile-metrics ttft,tpot,itl,e2el \
  --metric-percentiles 50,95,99 \
  --save-result --save-detailed \
  --result-dir "$RESULT_DIR" \
  --result-filename result.json
' 2>&1 | tee "$HOST_RESULT/benchmark.log"
PIPE_RC=("${PIPESTATUS[@]}")
BENCH_RC=${PIPE_RC[0]}
LOG_RC=${PIPE_RC[1]}
printf '%s\n' "$BENCH_RC" > "$HOST_RESULT/exit-code.txt"
python3 - "$HOST_RESULT" "$SERIES_DIR/summary.csv" "$CONCURRENCY" "$NUM_PROMPTS" "$BENCH_SEED" "$TAG" "$BENCH_RC" "$LOG_RC" <<'PY'
import csv
import json
import math
import sys
from pathlib import Path

folder, summary, concurrency, count, seed, tag, bench_rc, log_rc = sys.argv[1:]
p = Path(folder)
n = int(count)
problems = []
data = {}
if int(bench_rc): problems.append('benchmark exit=' + bench_rc)
if int(log_rc): problems.append('tee exit=' + log_rc)
try:
    data = json.loads((p / 'result.json').read_text())
except (OSError, ValueError) as exc:
    problems.append('无法读取 result.json: ' + str(exc))
inputs = data.get('input_lens', [])
outputs = data.get('output_lens', [])
errors = data.get('errors', [])
duration = data.get('duration', 0)
if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
    problems.append('duration 无效')
    duration = 0
if data.get('completed') != n or data.get('failed', 0) != 0:
    problems.append('成功请求数不足或有失败请求')
if len(errors) != n or any(errors): problems.append('errors 缺失或有错误')
if len(inputs) != n or any(not isinstance(x, (int, float)) or not 8176 <= x <= 8208 for x in inputs):
    problems.append('实际输入偏离 8192（允许 tokenizer 往返误差 ±16）')
if len(outputs) != n or any(x != 1024 for x in outputs):
    problems.append('并非每条输出都为 1024')
valid = not problems
# 从实际详细 token 数及整轮耗时计算吞吐，避免取瞬时 Peak 指标。
output_total = sum(x for x in outputs if isinstance(x, (int, float)))
input_total = sum(x for x in inputs if isinstance(x, (int, float)))
row = dict(run_id=p.name, tag=tag, valid=valid, concurrency=concurrency,
           num_prompts=n, seed=seed, completed=data.get('completed', ''),
           duration_s=duration, output_tok_s=output_total/duration if duration else '',
           total_tok_s=(input_total+output_total)/duration if duration else '',
           request_rps=data.get('completed', 0)/duration if duration else '',
           p95_ttft_ms=data.get('p95_ttft_ms', ''),
           p95_tpot_ms=data.get('p95_tpot_ms', ''),
           p95_e2el_ms=data.get('p95_e2el_ms', ''),
           reason='; '.join(problems), result_dir=folder)
# 同一系列串行运行，避免多个测试相互抢占资源或同时追加 CSV。
summary = Path(summary)
header = not summary.exists() or summary.stat().st_size == 0
with summary.open('a', newline='') as f:
    writer = csv.DictWriter(f, fieldnames=list(row))
    if header: writer.writeheader()
    writer.writerow(row)
(p / 'validation.json').write_text(json.dumps(row, ensure_ascii=False, indent=2) + '\n')
print('有效测试：', valid, '；输出吞吐：', row['output_tok_s'], 'tok/s')
if problems: print('原因：' + '; '.join(problems))
print('汇总：', summary)
sys.exit(0 if valid else 3)
PY
VALIDATE_RC=$?
set -e
printf '结果目录：%s\n' "$HOST_RESULT"
(( BENCH_RC == 0 )) || exit "$BENCH_RC"
(( LOG_RC == 0 )) || exit "$LOG_RC"
exit "$VALIDATE_RC"
SH
chmod +x /data/glm52-deploy/ctx-bench/bench-throughput.sh
bash -n /data/glm52-deploy/ctx-bench/bench-throughput.sh
```

### 11.3 参数与准备测试

用法：

```text
bash bench-throughput.sh 并发 [总请求数] [seed] [标签]
```

| 参数 | 含义 | 默认值 |
|---|---|---|
| 并发 | 客户端同时未完成请求的上限 | 必填 |
| 总请求数 | 整轮总共发送的请求数，不能小于并发 | max(64, 8×并发) |
| seed | 随机输入种子 | 101 |
| 标签 | 结果名称，允许英文、数字、下划线和短横线 | measure |

例如 `16 128 101 measure` 表示并发 16、总共 128 条。每条完成后继续补充请求，直到总量完成；收尾阶段并发自然下降。默认请求数是探索起点，短轮次或波动较大时应增大请求数。

在 node0 设置系列名，新终端需重新 export：

```bash
export THROUGHPUT_SERIES=8k1k-configA-r1
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 1 8 41 smoke
```

预期 8 条成功、总输出 8192 tokens，显示“有效测试：True”。这轮只做准备和参数兼容性检查，不计入最大吞吐。如果出现 400 或无效测试，先查看 benchmark.log、validation.json，不要提高并发。

### 11.4 逐档增加并发

下面命令**逐条执行**。每条结束后检查成功数、延迟、两节点日志和请求排空情况，再执行下一条。出现 OOM、引擎退出、通信错误或严重抢占，应停止加压，按前文恢复服务。

```bash
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 1
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 2
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 4
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 8
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 16
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 32
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 64
```

对应总请求数分别为 64、64、64、64、128、256、512。64 条请求的名义总输入为 524288 tokens、总输出为 65536 tokens；终端 Total 是整轮累计，不是单条长度。脚本检查每条实际输入在 8192±16 范围、输出恰为 1024；输入容差只用于 tokenizer 文本往返误差，吞吐按实际 token 数计算。

新脚本不 source case.env，仅复制留档，无需修改它来调整并发。每次结果目录自动增加时间戳和随机后缀，同一命令可以重跑，不覆盖旧结果。

观察两台日志时，使用实际启动服务的日志路径；不能把吞吐系列名当成旧的 CASE_ID。用 npu-smi info 观察两台 NPU，结合 KV 使用率、running/waiting 和抢占计数判断。预分配显存高不等于 OOM；累计计数器应比较本轮前后差值，避免算入旧测试。

若连续两个并发档位输出吞吐提升不足约 5%，而 TTFT/E2E 明显增加，先围绕平台区复测。5% 是本手册的探索阈值，并非引擎规定。若 64 并发仍明显增长且无错误、异常抢占或不可接受延迟，可再手动试 96、128；64 不是预设极限。

### 11.5 查看汇总与选择候选

结果位置：

```text
/data/glm52-deploy/ctx-bench/throughput/<系列名>/summary.csv
/data/glm52-deploy/ctx-bench/throughput/<系列名>/<自动生成的轮次目录>/
```

每轮保留 benchmark.log、result.json、脚本快照、退出码、validation.json。CSV 的 valid=True 表示数量、长度和退出状态通过检查；它不自动证明无抢占或延迟合格。

在 node0 排除 smoke 与无效测试，按输出吞吐排序：

```bash
python3 - <<'PY'
import csv, os
from pathlib import Path
series = os.environ.get('THROUGHPUT_SERIES', 'fixed8k1k-v1')
p = Path('/data/glm52-deploy/ctx-bench/throughput') / series / 'summary.csv'
with p.open() as f:
    rows = [r for r in csv.DictReader(f) if r['valid'] == 'True' and r['tag'] != 'smoke']
rows.sort(key=lambda r: float(r['output_tok_s']), reverse=True)
print('C  N  output_tok/s  total_tok/s  P95_TTFT_ms  P95_E2E_ms  run')
for r in rows:
    print(r['concurrency'], r['num_prompts'], round(float(r['output_tok_s']), 2),
          round(float(r['total_tok_s']), 2), r['p95_ttft_ms'], r['p95_e2el_ms'], r['run_id'])
if not rows:
    print('没有有效的正式测试，请检查各轮 benchmark.log 和 validation.json。')
PY
```

主指标 **Output token throughput** 是实际生成 token 数除以整轮耗时。次指标 **Total token throughput** 包含输入和输出；固定 8K:1K 时名义比例约 9:1，排序通常一致。Peak output token throughput 是瞬时峰值，不能代表持续吞吐。Request throughput 单位是请求/秒，不是 token/秒。字段依据 [vLLM v0.23.0 benchmark 源码](https://github.com/vllm-project/vllm/blob/v0.23.0/vllm/benchmarks/serve.py)。

TTFT 包含排队、prefill 等开销，不是纯 prefill 时间；总 token/s 也不是纯 prefill 吞吐。同时查看 P95 TTFT、TPOT、E2E，避免只看吞吐上涨而忽略排队恶化。

### 11.6 复测并形成结论

假设 16～32 并发接近最高吞吐，进一步试 16、24、32，每档至少三次，换 seed 并增大请求数。下面只演示 24 并发；相邻候选也应相同复测：

```bash
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 24 256 201 confirm
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 24 256 202 confirm
bash /data/glm52-deploy/ctx-bench/bench-throughput.sh 24 256 203 confirm
```

若仍只能运行很短时间，继续增大请求数，使每次持续数分钟以上，减小启动和收尾影响。比较三次输出吞吐的中位数和波动范围，不要只挑最高一次。选定档位再做更长测试验证稳定性；吞吐接近时优先选择延迟较低的小并发。

结论记录模板：

> 在当前双机配置、随机输入约 8192 tokens、固定输出 1024 tokens 下，已测试并发范围为……。并发……的三轮输出吞吐中位数为……tok/s，总吞吐为……tok/s；P95 TTFT/E2E 为……，失败数为……，日志异常和抢占增量为……。更高并发的吞吐/延迟表现为……，因此建议并发……。

保留服务启动配置、镜像版本、窗口和缓存策略。结论只适用于已测试的配置与负载；随机文本和真实 agent 消息的 MTP 接受率等可能不同，接入前还应使用真实业务样本验证。不同服务配置使用不同系列，不混成同一轮并发扫描。

