# DeepSeek-V4.1-Flash 双机服务崩溃排查汇报 {#dsv41-crash-report}

上线后两次非计划崩溃，根因均是 **910B-1 单卡 RoCE 光链路物理断链**。12-04 19:59:44 NPU 4 物理断链 36.39 秒，直接拉垮双机推理。该卡此刻仍在新增 FCS 错包，需在最近维护窗口更换 910B-1 NPU 4 与 NPU 6 光模块及跳线。

- 毫秒级铁证：12-04 19:59:44.140 CST NPU 4 触发 `0x81078603` 断链 36.39 秒，同日 14:08 两次光模块掉线。
- 精准锁定两卡：910B-2 全 8 卡 0 断链、0 错包，仅 910B-1 NPU 4 与 NPU 6 异常且同批出厂。
- 历史 100% 同源：11-15 调试、11-23 切网重启，上线后 2 次非计划崩溃均为 RoCE 物理断链。
- 排除软件与拥塞：KV Cache 仅占 4.24%，Watchdog 排除调度死锁，node0 实测 PFC 与 ECN 均为 0。

@answer scope="双机 Atlas 800 A2 · 16 卡实测 · 2026-12-04"
@meta locale=zh-CN style=clean

## 集群基线与当前风险水位如何？ {#cluster-baseline}

双机服务虽已于 12-04 21:48 CST 重启恢复，但底层物理故障未消除。

@facts
| 故障集群 | 双机 Atlas 800 A2（`910B-1 / 10.157.64.7` + `910B-2 / 10.157.64.8`，16 × 910B4-1） |
| 推理框架 | `vllm-ascend:v0.32.0rc1` · DeepSeek-V4.1-Flash · DP2 / TP8 / EP16 · CANN 9.2.1 |
| RoCE 交换机 | 锐捷 `RG-S6921-4C`（管理 IP `10.157.128.12`，400G 一分二接 16 × 200G） |
| 时区对齐 | 容器 `plog`、Watchdog、`host_kernel` 为 UTC；`hccn_tool`、交换机为 CST（UTC+8） |

@metric label="NPU 4 累计 MAC FCS 错包" value="51" unit="包" note="健康基线 0 包；22:19 至 23:26 仅 67 分钟又增 1 包，仍在劣化"
@metric label="NPU 6 Lane 0 通道光衰落差" value="4.6" limit="1.5" unit="dB" note="Lane 0 收光仅 0.29 mW，其余 3 通道 0.85 mW（低门限 0.1445 mW）"

@callout level=warning title="当前风险评级：高（随时可能再次中断）"
| 910B-1 NPU 4 在 22:19 至 23:26 实测对比中，`mac_rx_fcs_err_pkt_num` 从 50 增至 51（`mac_rx_bad_pkt_num` 达 64）。 |
| 物理链路此刻仍在持续误码，建议在最近维护窗口更换 910B-1 NPU 4 与 NPU 6 光模块及跳线。 |

## 12-04 崩溃如何从单卡断链演变为双机退出？ {#crash-chain}

NPU 4 物理口恢复 UP 时比 RDMA 重传超限晚了 0.2 至 1.5 秒，导致跨机 QP 全部损毁并卡死 EP16 融合算子。

@sequence id=crash-sequence title="2026-12-04 双机级联崩溃时序（CST 北京时间）"
| actor npu4 | 910B-1 NPU 4 | security |
| actor sw | 锐捷 1/6:2 | messagebus |
| actor node1 | 910B-2 全 8 卡 | backend |
| actor engine | 双机 EngineCore | frontend |
| phase | 14:08 劣化预警（光模块掉线重启） |
| npu4 | sw | 7 分钟断链 9 次；xsfp_ready 两次掉线 | dashed |
| phase | 19:59:44 物理断链（T+0s 精确零点） |
| npu4 | sw | 0x81078603 物理断链（持续 36.39s） | emphasis |
| phase | 20:00:19 RDMA 重传耗尽（T+35s） |
| node1 | sw | 跨机 EP16 写入发往 .15（无 ACK） |
| sw | node1 | 8 卡齐报 CQE status[12]（20:00:19~20） | emphasis |
| sw | npu4 | 20:00:20.528 恢复 UP（晚 0.2~1.5s） | return |
| phase | 20:00~20:09 算子错层死锁与级联退出 |
| npu4 | engine | 钉死 CombineV2 (task 1262) 无返回 | dashed |
| node1 | engine | 滑入 DispatchV2 (task 1311) 死等 rank 4 | dashed |
| engine | node1 | 20:04:47 Watchdog 落栈：阻塞在 shm_broadcast |
| node1 | engine | 20:08:57 超时 507011，20:09:11 双机退出 | emphasis |

@steps id=crash-steps
| step-zero | 910B-1 NPU 4 | 19:59:44.140 CST 触发 `0x81078603` 物理断链，双机推理在同一秒停滞。 | crash-sequence | npu4 |
| step-late | 锐捷 1/6:2 | 断链持续 36.39 秒至 20:00:20.528 CST 才 UP，已错过跨机重传窗口。 | crash-sequence | sw |
| step-cqe | 910B-2 全 8 卡 | 20:00:19.0 至 20.3 CST，`.21` 至 `.28` 集体对 `.15` 报 `CQE status[12]`。 | crash-sequence | node1 |
| step-exit | 双机 EngineCore | 阻塞约 9 分钟后 AIV 算子超时触发 `507011` 与 `ERR02005`，主进程退出。 | crash-sequence | engine |

@callout level=note title="为何 hccn_tool -link_stat 只看到 20:35 之后的断链？"
| `hccn_tool -link_stat` 仅保存最近 10 条（5 轮）环形记录。NPU 4 在 20:35 至 21:05 又闪断 5 次，将 19:59:44 记录顶出缓存。 |
| 通过 `msnpureport -f` 提取芯片侧 `dev-os-4` 事件日志，已拿到精确到毫秒的 19:59:44.140 CST 断链铁证。 |

## 物理拓扑与原始日志如何铁证锁定两张故障卡？ {#physical-topology}

`1/6` 与 `1/5` 两个 400G 一分二端口各有一条健康搭档链路，排除了交换机 400G 整口或主板故障。

@architecture id=roce-topology title="双机 16 卡与锐捷 RG-S6921-4C 物理链路健康拓扑"
| n0-03 | NPU 0~3 (4 卡) | backend |
| n0-5 | NPU 5 (.16) | backend |
| n0-4 | NPU 4 (.15 故障) | security |
| n0-6 | NPU 6 (.17 故障) | security |
| n0-7 | NPU 7 (.18) | backend |
| p78 | 口 1/7~1/8 | messagebus |
| p16 | 口 1/6 (一分二) | messagebus |
| p15 | 口 1/5 (一分二) | messagebus |
| sw | 锐捷 RG-S6921-4C | cloud |
| n1 | 910B-2 全 8 卡 | frontend |
| n0-03 > p78 | 0 错包 | default |
| n0-5 > p16 | 1/6:1 正常 | default |
| n0-4 > p16 | 1/6:2 断链25 | emphasis |
| n0-6 > p15 | 1/5:1 弱光 | emphasis |
| n0-7 > p15 | 1/5:2 正常 | default |
| p78 > sw | 正常 | default |
| p16 > sw | 仅:2异常 | emphasis |
| p15 > sw | 仅:1异常 | emphasis |
| sw > n1 | 1/1~1/4 正常 | default |

```text title="芯片侧铁证：dev-os-4 精确记录 19:59:44 CST 断链与 14:08 光模块本体掉线"
# 11:59:44.140 UTC (= 19:59:44.140 CST) NPU 4 物理断链，持续 36.39 秒
[EVENT] DRV(2662,dms_poll_task):2026-12-04-11:59:44.140.935 event_id=0x81078603; event_type=0x3[port link status change(up to down)]; assertion=1[Event occur]
[EVENT] DRV(2662,dms_poll_task):2026-12-04-12:00:20.528.184 event_id=0x81078603; event_type=0x3[port link status change(up to down)]; assertion=0[Event resume]

# 同日 14:08 CST 断链期间，dmp_daemon 两次捕获光模块本体掉线重启（每次 3.03 秒）
[EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:20.360.071 xsfp_optical_ready_flag has changed from 1 to 0.(dev_id=0)
[EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:23.390.744 xsfp_optical_ready_flag has changed from 0 to 1.(dev_id=0)
[EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:41.575.548 xsfp_optical_ready_flag has changed from 1 to 0.(dev_id=0)
[EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:44.606.161 xsfp_optical_ready_flag has changed from 0 to 1.(dev_id=0)
```

```text title="通信侧铁证：node1 全 8 卡在 20:00:19~20 CST 齐报 CQE status[12] 指向 .15"
[ERROR] HCCL(1052): 12:00:19.002 UTC [CQE ERROR] status[12], local[192.168.200.28], remote[192.168.200.15]
[ERROR] HCCL(933):  12:00:19.012 UTC [CQE ERROR] status[12], local[192.168.200.27], remote[192.168.200.15]
[ERROR] HCCL(695):  12:00:19.216 UTC [CQE ERROR] status[12], local[192.168.200.25], remote[192.168.200.15]
[ERROR] HCCL(456):  12:00:19.388 UTC [CQE ERROR] status[12], local[192.168.200.23], remote[192.168.200.15]
[ERROR] HCCL(814):  12:00:19.396 UTC [CQE ERROR] status[12], local[192.168.200.26], remote[192.168.200.15]
[ERROR] HCCL(575):  12:00:19.635 UTC [CQE ERROR] status[12], local[192.168.200.24], remote[192.168.200.15]
[ERROR] HCCL(329):  12:00:20.002 UTC [CQE ERROR] status[12], local[192.168.200.21], remote[192.168.200.15]
[ERROR] HCCL(337):  12:00:20.338 UTC [CQE ERROR] status[12], local[192.168.200.22], remote[192.168.200.15]
```

## 全集群 16 卡物理层与光模块体检对比如何？ {#health-matrix}

数据采自 12-04 23:26 CST。全集群唯二坏模块均为华工正源 `MTRQ-4S104`，出厂日同为 `2025.3.26`，序列号仅差 50 号，疑似批次缺陷。

```mermaid title="910B-1 各卡累计断链次数与 MAC FCS 错包对比（12-04 23:26 CST 实测）"
xychart-beta
  x-axis ["NPU0", "NPU1", "NPU2", "NPU3", "NPU4", "NPU5", "NPU6", "NPU7"]
  y-axis "次数 / 包数" 0 --> 60
  bar "link_down" [2, 4, 5, 3, 25, 4, 10, 6]
  bar "fcs_err" [0, 0, 0, 0, 51, 0, 9, 0]
```

```mermaid title="四通道 Rx 收光功率实测对比（单位 mW，低门限 0.1445 mW）"
xychart-beta
  x-axis ["Lane0", "Lane1", "Lane2", "Lane3"]
  y-axis "mW" 0 --> 1.2
  bar "910B-1 NPU 6 弱光" [0.29, 0.85, 0.85, 0.85]
  bar "910B-1 NPU 4 闪断" [0.85, 1.04, 0.99, 1.06]
  bar "910B-2 NPU 0 健康" [0.90, 0.91, 0.91, 0.91]
```

| 节点 / NPU | RoCE IP | 交换机口 | 光模块 S/N（出厂日） | Rx 4-Lane (mW) | 断链次数 | Bad / FCS | roce_tx_err | 体检结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 910B-1 NPU 0 | `192.168.200.11` | `1/8:2` | `7000090650595` (25.3.26) | `0.78 / 0.77 / 0.92 / 0.91` | 2（10-29 后 0） | `0 / 0` | 1 | 正常 {good:健康} |
| 910B-1 NPU 1 | `192.168.200.12` | `1/8:1` | `7000090631193` (25.3.20) | `0.64 / 0.71 / 0.76 / 0.85` | 4（10-29 后 0） | `0 / 0` | 1 | 正常 {good:健康} |
| 910B-1 NPU 2 | `192.168.200.13` | `1/7:1` | `3000182160414` (25.3.27) | `0.97 / 1.00 / 1.10 / 1.03` | 5（10-29 后 0） | `0 / 0` | 1 | 正常 {good:健康} |
| 910B-1 NPU 3 | `192.168.200.14` | `1/7:2` | `7000090020228` (25.3.27) | `0.86 / 1.06 / 1.06 / 0.98` | 3（10-29 后 0） | `0 / 0` | 1 | 正常 {good:健康} |
| 910B-1 NPU 4 | `192.168.200.15` | `1/6:2` | `7000090650814` (25.3.26) | `0.85 / 1.04 / 0.99 / 1.06` | 25（12-03~04 狂闪） | `64 / 51` | 1 | 12-04 主凶 {bad:P0 必换} |
| 910B-1 NPU 5 | `192.168.200.16` | `1/6:1` | `7000090651124` (25.3.26) | `1.02 / 0.87 / 1.04 / 1.04` | 4（10-29 后 0） | `0 / 0` | 1 | 1/6 搭档正常 {good:健康} |
| 910B-1 NPU 6 | `192.168.200.17` | `1/5:1` | `7000090650864` (25.3.26) | `0.29 / 0.85 / 0.85 / 0.85` | 10（11-30 连断） | `9 / 9` | 15 | 11-30 主凶 {bad:P0 必换} |
| 910B-1 NPU 7 | `192.168.200.18` | `1/5:2` | `7000090630400` (25.3.20) | `0.63 / 0.60 / 0.66 / 0.66` | 6（10-29 后 0） | `0 / 0` | 1 | 1/5 搭档正常 {good:健康} |
| 910B-2 NPU 0 | `192.168.200.21` | `1/4:2` | `7000090651879` (25.3.26) | `0.90 / 0.91 / 0.91 / 0.91` | 1（10-12 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 1 | `192.168.200.22` | `1/4:1` | `7000090650093` (25.3.26) | `0.80 / 0.81 / 0.79 / 0.87` | 1（10-12 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 2 | `192.168.200.23` | `1/3:2` | `7000090631113` (25.3.20) | `0.78 / 0.72 / 0.73 / 0.79` | 1（10-12 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 3 | `192.168.200.24` | `1/3:1` | `7000090652009` (25.3.26) | `0.74 / 0.84 / 0.71 / 0.71` | 1（10-12 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 4 | `192.168.200.25` | `1/2:2` | `7000090651651` (25.3.26) | `1.04 / 1.16 / 1.04 / 1.09` | 4（10-29 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 5 | `192.168.200.26` | `1/2:1` | `7000090020060` (25.3.27) | `0.98 / 1.06 / 1.00 / 0.98` | 4（10-29 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 6 | `192.168.200.27` | `1/1:1` | `7000090020209` (25.3.27) | `1.02 / 0.93 / 0.95 / 0.79` | 2（10-29 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |
| 910B-2 NPU 7 | `192.168.200.28` | `1/1:2` | `7000090650686` (25.3.26) | `0.87 / 0.94 / 0.87 / 0.89` | 2（10-29 后 0） | `0 / 0` | 2 | 2 次被动受害 {good:健康} |

## 历史 4 次记录如何归因，排除了哪些干扰项？ {#history-and-exclusions}

交叉核验全量历史 `plog` 与 `cluster.env` 变更时间后，上线后 2 次非计划崩溃全部指向 910B-1 物理光链路。

| 时间（CST） | 性质判定 | 根因与实测证据 |
| --- | --- | --- |
| `2026-11-15 07:10` | 初始调试重启 {good:非故障} | 当时仍在旧网段 `10.157.127.x` 调试，`node0` 进程退出致 `node1` 报 `LOST`。 |
| `2026-11-23 18:33` | 计划切网重启 {good:非故障} | `cluster.env` 改至 `10.157.64.x`，全程 0 条 `CQE ERROR` 且 0 份转储。 |
| `2026-11-30 17:04` | 非计划崩溃 #1 {bad:同源硬件} | `910B-1` NPU 6（`.17`）断链 6 分 31 秒，其余 15 卡齐报 `CQE status[12]`，全机超时退出。 |
| `2026-12-04 19:59` | 非计划崩溃 #2 {bad:同源硬件} | `910B-1` NPU 4（`.15`）断链 36.39 秒，`node1` 8 卡齐报 `CQE status[12]`，错层死锁退出。 |

| 干扰假设 | 判定 | 排除依据 |
| --- | --- | --- |
| 显存或内存 OOM | 已排除 {good:正常} | 崩溃前 KV Cache 仅占 4.24%，两机可用内存均超过 740 GiB，`/dev/shm` 占 1%。 |
| vLLM / DP 调度死锁 | 已排除 {good:正常} | 两机 Watchdog 主线程栈均停在 `shm_broadcast.dequeue` 等待 NPU 返回。 |
| PFC 死锁 / ECN 拥塞 | 已排除 {good:正常} | 16 卡 Priority 4 配置正常，`node0` 实测 PFC 与 ECN/CNP 计数全为 0。 |
| 交换机 400G 整口故障 | 已排除 {good:正常} | 搭档口 `1/6:1`（NPU 5）与 `1/5:2`（NPU 7）均 0 错包、0 断链。 |
| `910B-2` 硬件异常 | 已排除 {good:正常} | `910B-2` 全 8 卡 10-29 后 0 断链、0 错包，32 个收光通道均在 0.71 至 1.16 mW。 |

## 排查顺带发现了哪 3 个运维隐患？ {#bonus-risks}

除主故障外，登机排查还检出 3 项运维隐患，建议在本周维护窗口一并收口。

| 隐患项 | 优先级 | 现场实测现象与风险 |
| --- | --- | --- |
| 容器 `data-dump` 占 134 GB | 中高 {caution:待清理} | 单次超时每卡写 4.3 GB 文件，`node0` 已占 37 GB、`node1` 已占 97 GB，持续侵蚀 `/data`。 |
| 旧容器看门狗刷屏报错 | 中 {caution:需切换} | `910B-1` 每 10 秒向已停旧容器 `dsv41-node0` 刷错，新容器缺少 10 秒级独立监控日志。 |
| 业务网口双机两次同断 | 备忘 {caution:待核实} | `12-01` 断 33 分钟、`12-02` 断 3.5 分钟，两机 4 个 25G 业务口同时 down，需核对割接窗口。 |

## 明天现场如何 5 步演示并落地根治验收？ {#demo-and-remediation}

以下 5 步命令均为只读操作，可在不中断在线业务的前提下现场还原完整证据链。

@workflow id=triage-flow title="现场 5 步证据复现与换件验收闭环"
| lane verify | 现场证据复现 |
| lane fix | 硬件换件验收 |
| s1 | 查 node1 CQE | backend | verify |
| s2 | 查 Watchdog 栈 | backend | verify |
| s3 | 查 8 卡体检 | backend | verify |
| s4 | 导芯片事件 | security | verify |
| s5 | 换件并压测 | frontend | fix |
| s1 > s2 | 锁.15 | default |
| s2 > s3 | 排软件 | default |
| s3 > s4 | 锁4与6 | emphasis |
| s4 > s5 | 19:59实锤 | emphasis |

@steps id=demo-steps
| d1 | 查 node1 CQE | 在 910B-2 过滤 `12:00` CQE ERROR，展示全 8 卡齐指 `192.168.200.15`。 | triage-flow | s1 |
| d2 | 查 Watchdog 栈 | 展示 `VLLM_STACK_DUMP` 停在 `shm_broadcast.dequeue`，排除调度死锁。 | triage-flow | s2 |
| d3 | 查 8 卡体检 | 在 910B-1 汇总 8 卡断链与 FCS，一眼对比 NPU 4/6 与健康搭档口。 | triage-flow | s3 |
| d4 | 导芯片事件 | 用 `msnpureport` 导出 `dev-os-4`，展示 19:59:44 断链与 14:08 掉线。 | triage-flow | s4 |
| d5 | 换件并压测 | 更换 NPU 4 与 NPU 6 光模块及跳线，清零计数并压测不少于 30 分钟验收。 | triage-flow | s5 |

```bash title="明天现场 5 步一键只读演示命令（点击右上角可直接复制）"
# Step 1【910B-2】：12-04 20:00:19 CST (12:00:19 UTC) 8 卡齐报 CQE status[12] 指向 .15
docker exec dsv41-032-node1 bash -c \
  'grep -h "CQE ERROR" /root/ascend/log/debug/plog/plog-*.log 2>/dev/null | grep "2026-12-04-12:00"'

# Step 2【910B-1】：展示 Watchdog 主线程栈（排除 vLLM 调度死锁）
docker exec dsv41-032-node0 tail -n 24 /root/ascend/log/vllm_ascend/VLLM_STACK_DUMP_for_engine_0_323.log

# Step 3【910B-1】：8 卡横向体检总表（锁定 NPU 4 与 NPU 6）
HCCN=/usr/local/Ascend/driver/tools/hccn_tool
for i in {0..7}; do
  ip=$($HCCN -i $i -ip -g | awk -F: '/ipaddr/{print $2}')
  port=$($HCCN -i $i -lldp -g | awk '/Ifname:/{sub(/.*Ifname:[ \t]*/,""); print}')
  down=$($HCCN -i $i -link_stat -g | awk -F: '/link down count/{gsub(/ /,"",$2); print $2}')
  fcs=$($HCCN -i $i -stat -g | awk -F: '/mac_rx_fcs_err_pkt_num/{print $2}')
  rtx=$($HCCN -i $i -stat -g | awk -F: '/roce_tx_err_pkt_num/{print $2}')
  printf "NPU %d | %-14s | %-26s | down=%-2s | fcs=%-3s | roce_tx_err=%s\n" "$i" "$ip" "$port" "$down" "$fcs" "$rtx"
done

# Step 4【910B-1】：芯片侧 msnpureport 还原 19:59:44.140 CST 断链与 14:08 掉线
mkdir -p /tmp/demo-npu && (cd /tmp/demo-npu && /usr/local/Ascend/driver/tools/msnpureport -f >/dev/null 2>&1)
grep -hE "2026-12-04-(06:08|14:08|11:59:44|12:00:20)" /tmp/demo-npu/*/slog/dev-os-4/run/event/event_*.log
rm -rf /tmp/demo-npu

# Step 5【910B-1】：打印 NPU 4 与 NPU 6 同批次光模块 S/N 及弱光数据
for i in 4 6; do
  echo "==== NPU $i 光模块 ===="
  $HCCN -i $i -optical -g | grep -iE "vendor name|part number|serial number|manufact|Rx Power|RxPower Low"
done
```

- [ ] 【P0 交换机协查】登录锐捷 `RG-S6921-4C`（`10.157.128.12`），拉取 `1/6:2` 与 `1/5:1` 端口日志、对端收发光功率及 CRC 错包。
- [ ] 【P0 硬件必换 #1】停窗更换 `910B-1` NPU 4（`.15 / 1/6:2`）200G 光模块（S/N `7000090650814`）及对应 MPO 跳线。
- [ ] 【P0 硬件必换 #2】停窗更换 `910B-1` NPU 6（`.17 / 1/5:1`）200G 光模块（S/N `7000090650864`）及对应 MPO 跳线。
- [ ] 【P0 换件验收】执行 `hccn_tool -i 4 -stat -c && hccn_tool -i 6 -stat -c` 清零，压测不少于 30 分钟：FCS 与 Bad 均为 0，断链增量为 0，4 通道收光均超过 0.6 mW 且差值低于 1.5 dB。
- [ ] 【P1 监控加固】停掉旧容器 `dsv41-node0` 残留脚本，上线新看门狗并增补 RoCE 断链、FCS 增量及低于 0.45 mW 弱光告警。
- [ ] 【P1 空间清理】清理两机容器内 134 GB 历史 `exception_info.*` 转储文件（仅保留 1 MB 级 `mc2_exception_info_*`）。
