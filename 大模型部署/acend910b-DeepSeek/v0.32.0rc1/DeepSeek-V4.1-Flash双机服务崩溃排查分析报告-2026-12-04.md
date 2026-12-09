# DeepSeek-V4.1-Flash 双机推理服务崩溃排查分析报告

- **报告日期**：2026-12-04 23:35 CST
- **故障集群**：双机 Atlas 800 A2（`910B-1 / 10.157.64.7` + `910B-2 / 10.157.64.8`，共 16 × 昇腾 910B4-1 64GB）
- **业务配置**：`quay.io/ascend/vllm-ascend:v0.32.0rc1` + `DeepSeek-V4.1-Flash-1017-w8a8`（DP2 / TP8 / EP16、256K 上下文、DSpark=5、CANN 9.2.1、宿主机 HDK `26.1.1`）
- **RoCE 互联交换机**：锐捷 `RG-S6921-4C`（管理 IP `10.157.128.12`，RGOS `12.5(4)B1516P3S1`，400G 一分二接入 16 个 200G NPU RoCE 口）
- **取证范围**：双机应用日志、vLLM Watchdog 调用栈、CANN `plog`、MC2 异常转储、16 卡 `hccn_tool` 全量体检、宿主机内核/系统日志及 `msnpureport` 芯片侧事件日志

---

## 一、执行摘要（一页看懂结论）

1. **最终根因（100% 实锤，精确到毫秒）**：
   - 集群自 `2026-11-23` 正式切网稳定运行以来发生的 **全部 2 次非计划服务崩溃（`11-30 17:04~17:19` 与 `12-04 19:59~20:09`）均为同一类底层硬件故障**：**`910B-1`（`node0`）单卡 RoCE 物理光链路频繁断链（`event_id=0x81078603`）及 MAC 层 FCS 校验错包**，导致跨机 RDMA 报文硬件重传耗尽无 ACK（`[CQE ERROR] cqe error status[12]`），最终引发 EP16 专家并行 MC2 融合算子死锁超时（`507011` / `507034`）与 HCCL 级联拉垮双机（`ERR02005`）。
   - **本次（12-04 19:59）主凶**：`910B-1` **NPU 4（`192.168.200.15`，交换机口 `FHGigabitEthernet 1/6:2`）**。芯片侧 `dev-os-4` 事件日志精确记录到：在 **`2026-12-04 19:59:44.140 CST`（`11:59:44.140 UTC`）** 该口发生物理断链并持续 **36.39 秒**（至 `20:00:20.528 CST`），在恢复前最后 1.5 秒内打穿 `node1` 全部 8 张卡的 RDMA 重传上限（`20:00:19.002 ~ 20:00:20.338 CST` 集体报 `CQE status[12]`）；且同日下午 `14:08` 芯片侧 `dmp_daemon` 直接捕获到该卡光模块本体两次掉线重启（`xsfp_optical_ready_flag: 1 → 0 → 1`）。
   - **前次（11-30 17:04）主凶及现存暗病**：`910B-1` **NPU 6（`192.168.200.17`，交换机口 `FHGigabitEthernet 1/5:1`）**。当天断链 **6 分 31 秒**（`17:04:07 → 17:10:38 CST`），触发全集群其余 15 张卡集体对其报 `CQE status[12]`；目前该卡 Lane 0 收光功率已衰减至 **`0.29 mW`（-5.35 dBm）**，较同模块其他 3 通道（`0.85 mW`）低约 **4.6 dB**，逼近低门限 `0.1445 mW`。
2. **明确排除项**：
   - **排除显存 OOM**：崩溃前 KV Cache 使用率仅 `4.24%`，双机宿主可用内存均 `> 740 GiB`，`/dev/shm` 使用率 `1%`。
   - **排除 vLLM / DP 调度软件死锁**：双机 EngineCore Watchdog 调用栈均正常停在 `shm_broadcast.dequeue` 等待 NPU worker 返回。
   - **排除交换机 PFC 死锁与 ECN 拥塞**：16 卡 PFC Priority 4 配置正常，实测 `node0` 收发 PFC 与 ECN/CNP 计数全为 `0`。
   - **排除交换机 400G 整口/主板故障**：`1/6:2` 的同 400G 搭档口 `1/6:1`（NPU 5）与 `1/5:1` 的搭档口 `1/5:2`（NPU 7）均 `0` 错包、`0` 闪断。
   - **排除 `910B-2`（`node1`）硬件问题**：全量体检确认 **`910B-2` 全部 8 卡物理层 100% 健康**（`Oct 29` 以来 `0` 断链、`0` FCS 错包、32 个光通道收光均 `0.71~1.16 mW`）。
3. **当前风险评级：高（正在持续劣化）**：
   - 现场两次实测对比显示，**`910B-1` NPU 4 的 `mac_rx_fcs_err_pkt_num` 在 `22:19 → 23:26` 仅 67 分钟内又从 `50` 增长至 `51`（`mac_rx_bad_pkt_num = 64`）**，说明链路此刻仍在持续产生误码，随时可能再次闪断引发服务中断，建议尽快安排维护窗口更换 `910B-1` NPU 4 与 NPU 6 光模块及对应 MPO 跳线。

---

## 二、集群基线与时区对齐说明

### 2.1 运行环境基线

| 节点 | 主机名 / 业务 IP | 容器名 | 镜像 / CANN / 宿主 HDK | 宿主内存可用 | `/data` 可用 | 当前 NPU 状态 |
|---|---|---|---|---|---|---|
| `node0`（Head + API:7000） | `910B-1.7` / `10.157.64.7` | `dsv41-032-node0` | `v0.32.0rc1` / `9.2.1` / `26.1.1` | `740 GiB / 1.0 TiB` | `947 GB (74%)` | 8 × 910B4-1，HBM ~61.4 GB，Health OK |
| `node1`（Headless） | `910B-2.8` / `10.157.64.8` | `dsv41-032-node1` | `v0.32.0rc1` / `9.2.1` / `26.1.1` | `743 GiB / 1.0 TiB` | `1.7 TB (54%)` | 8 × 910B4-1，HBM ~61.4 GB，Health OK |

> 双机 `cluster.env` 已核对一致：`TOPOLOGY=switch`、`HCCL_INTRA_ROCE_OVERRIDE=`（默认推导为 `1`）、`NIC_NAME=bond0`、`MAX_MODEL_LEN=262144`、`MAX_NUM_SEQS=64`、`SPEC_NUM_TOKENS=5`、`ENABLE_NPUGRAPH_EX=1`。

### 2.2 时区口径说明（排查与汇报务必统一）

| 日志来源 | 时区 | 转换关系 |
|---|---|---|
| 容器应用日志（`serve-node*.log`）、CANN `plog`、vLLM Watchdog、`msnpureport` 中 `host_kernel.log` 与 `dms_poll_task` | **UTC** | `+8 小时 = 北京时间` |
| 宿主机 `hccn_tool -link_stat -g`、`/var/log/messages`、`msnpureport` 中 `dmp_daemon (ROCE)`、锐捷交换机日志 | **CST（北京时间，UTC+8）** | 与本地时间一致 |

---

## 三、2026-12-04 崩溃全链路毫秒级时间线

### 3.1 故障演化与崩溃时序

| 时间（北京时间 CST） | 对应 UTC | 节点 / 模块 | 关键事件与原始指标 | 因果意义 |
|---|---|---|---|---|
| `12-03 15:15:08`、`21:33:40`、`21:33:44` | `07:15:08`、`13:33:40`、`13:33:44` | `910B-1` NPU 4（`dev-os-4`） | 连续出现 **3 次 ~0.6 秒微闪断**（`event_id=0x81078603`） | 物理链路前一天已开始劣化；因断链 `< 1s` 未击穿 RDMA 重传阈值，暂未打挂服务 |
| `12-04 14:04:26 ~ 14:11:00` | `06:04:26 ~ 06:11:00` | `910B-1` NPU 4（`dev-os-4`） | **7 分钟内高频断链 9 次**；其中 `14:08:06 ~ 14:08:54` 断链 48 秒期间，`dmp_daemon` 两次捕获 **`xsfp_optical_ready_flag: 1 → 0 → 1`**（`14:08:20→23`、`14:08:41→44`，每次掉线 3.03 秒） | **直接实锤 NPU 4 光模块本体（或供电/接触）已出现间歇性掉线重启** |
| **`12-04 19:59:44.140`** | **`11:59:44.140`** | **`910B-1` NPU 4（`dev-os-4` & `host_kernel`）** | **触发 `event_id=0x81078603 [port link status change(up to down)], assertion=1`，物理断链开始！** | **本次崩溃的精确零点（T+0s）**；双机推理在同一秒停止推进 |
| **`12-04 20:00:19.002 ~ 20:00:20.338`** | **`12:00:19.002 ~ 12:00:20.338`** | **`910B-2` 全部 8 卡（`plog`）** | 8 张卡（`.21 ~ .28`）全部报 **`[CQE ERROR] cqe error status[12]`**，远端 IP **100% 收敛至唯一目标 `192.168.200.15`**（NPU 4） | T+35s：连续断链耗尽 RDMA 硬件重传次数，跨机 QP 全部损毁 |
| `12-04 20:00:20.528` | `12:00:20.528` | `910B-1` NPU 4（`dev-os-4`） | `event_id=0x81078603, assertion=0 [Event resume]`，物理口恢复 UP（总断链 **36.39 秒**） | **晚了 0.2 ~ 1.5 秒**：恢复前 RDMA 已报 CQE 错，MC2 算子陷入永久错层死锁 |
| `12-04 20:00:44 ~ 20:08:44` | `12:00:44 ~ 12:08:44` | 双机 `EngineCore` | 连续 9 次每 60 秒告警 `shm_broadcast.py:871` 无可用块；`20:04:47~48`（T+300s）两端 Watchdog 落栈 | EngineCore 阻塞等待 NPU 返回，业务完全无响应 |
| `12-04 20:08:57.856 ~ 20:09:00.957` | `12:08:57.856 ~ 12:09:00.957` | `910B-2` 8 卡 & `910B-1` NPU 4 | `node1` 8 卡在 **`MoeDistributeDispatchV2 (task_id=1311)`** 触发 AI Vector Core 超时（`507011`）；`node0` 唯独 Dev 4 在 **`MoeDistributeCombineV2 (task_id=1262)`** 超时（`event_id=0x80cb800a`） | T+554s：达到昇腾算子/notify wait 硬件超时门限，触发异常转储（单卡 4.3 GB） |
| `12-04 20:09:01 ~ 20:09:11` | `12:09:01 ~ 12:09:11` | 双机 HCCL & 主进程 | `node1` rank11/10、`node0` rank4（Dev 4, PID 1119）相继因 HCCL Watchdog 报 `ERR02005` 异常中止，主进程回收全部 worker，服务彻底退出 | 双机级联崩溃 |
| `12-04 20:35:58 ~ 21:05:13` | `12:35:58 ~ 13:05:13` | `910B-1` NPU 4 | 再次连续发生 **5 次长达 12 秒 ~ 3 分 46 秒的 `LINK DOWN / UP`** | 5 轮 10 条记录占满 `hccn_tool -link_stat` 10 条环形缓存，顶出了 `19:59:44` 的记录 |
| `12-04 21:16 ~ 21:48` | `13:16 ~ 13:48` | 双机服务 | 运维重启双机服务并恢复对外响应；但 `22:19 → 23:26` NPU 4 的 `fcs_err` 仍从 `50` 增至 `51` | 服务暂时恢复，但物理根因未除，仍处高危状态 |

### 3.2 故障传播因果链

```mermaid
flowchart TD
    A["910B-1 NPU 4 (192.168.200.15 / 1/6:2)\n光模块及链路劣化: 14:08 两次 xsfp_ready 掉线"] --> B["19:59:44.140 CST (11:59:44 UTC)\nNPU 4 触发 0x81078603 物理断链 36.39 秒"]
    B --> C["20:00:19.0~20.3 CST\nnode1 全 8 卡发往 .15 触发 CQE status[12] 重传超时"]
    C --> D1["node0 Dev 4 (rank 4)\n收不到跨机写入，钉死在\nMoeDistributeCombineV2 (task_id=1262)"]
    C --> D2["node1 全 8 卡 (rank 8~15)\n离开 CombineV2 滑入下一层\nMoeDistributeDispatchV2 (task_id=1311) 死等 rank 4"]
    D1 --> E["双机 EngineCore 阻塞在 shm_broadcast.dequeue\n20:04:47~48 Watchdog 落栈 (排除软件调度死锁)"]
    D2 --> E
    E --> F["20:08:57~20:09:00 CST (~9 分钟后)\nAI Vector Core notify wait 超时 (507011 / 0x80cb800a)"]
    F --> G["20:09:01~11 CST\nHCCL Watchdog ERR02005 级联终止双机服务"]
```

---

## 四、分层排查与核心原始证据

### 4.1 应用层：排除显存 OOM，锁定 MC2 算子超时
- 应用日志（[2026-12-04-node0.log](file:///Users/lin/Desktop/work/大模型部署/acend910b-DeepSeek/v0.32.0rc1/2026-12-04-node0.log#L23710-L23716)、[2026-12-04-node1.log](file:///Users/lin/Desktop/work/大模型部署/acend910b-DeepSeek/v0.32.0rc1/2026-12-04-node1.log#L1-L16)）显示：
  - `12:00:44 ~ 12:08:44 UTC` 两机每 60 秒打印 `shm_broadcast.py:871` 等待阻塞；
  - `12:08:58 ~ 12:09:02 UTC` `node1` 报 `fftsplus aivector error / timeout or trap error`，生成 `mc2_exception_info_MoeDistributeDispatchV2.242.1311.*`；
  - `12:09:01 ~ 12:09:03 UTC` `node1` rank11/10 与 `node0` rank4（Device 4, PID 1119）报 `ERR02005 DIST internal error`。
- 故障前 `kv_cache_usage` 仅约 `4.24%`，双机内存与 `/dev/shm` 余量充足，排除 OOM 与共享内存耗尽。

### 4.2 引擎层：Watchdog 调用栈排除 vLLM / Gloo DP 调度死锁
两机在 `12:04:47 ~ 12:04:48 UTC` 转储的 `VLLM_STACK_DUMP_for_engine_0_323.log` 与 `VLLM_STACK_DUMP_for_engine_1_311.log`（`#2` 转储）主线程栈完全一致：

```text
  File ".../zmq/sugar/poll.py", line 106 in poll
  File ".../vllm/distributed/device_communicators/shm_broadcast.py", line 971 in dequeue
  File ".../vllm/v1/executor/multiproc_executor.py", line 440 in get_response
  File ".../vllm/v1/engine/core.py", line 773 in step_with_batch_queue
```

说明两机调度循环均已正常下发 step，正在等待 NPU Worker 返回结果，**100% 排除 Python 框架与 DP 调度死锁**。

### 4.3 通信层（CANN `plog`）：8 卡齐指唯一目标 `192.168.200.15` + 错层死锁闭环
1. **`node1` 全部 8 张卡在 `12:00:19 ~ 12:00:20 UTC` 齐报 `CQE status[12]`（RDMA 重传超限）**：
   ```text
   [ERROR] HCCL(1052,):2026-12-04-12:00:20.884 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:19.002494], localInfo{deviceIp[192.168.200.28]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(933,): 2026-12-04-12:00:20.940 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:19.012723], localInfo{deviceIp[192.168.200.27]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(695,): 2026-12-04-12:00:20.980 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:19.216362], localInfo{deviceIp[192.168.200.25]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(456,): 2026-12-04-12:00:20.868 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:19.388488], localInfo{deviceIp[192.168.200.23]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(814,): 2026-12-04-12:00:20.630 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:19.396623], localInfo{deviceIp[192.168.200.26]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(575,): 2026-12-04-12:00:20.938 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:19.635385], localInfo{deviceIp[192.168.200.24]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(329,): 2026-12-04-12:00:20.426 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:20.002094], localInfo{deviceIp[192.168.200.21]}, remoteIP{deviceIp[192.168.200.15]}
   [ERROR] HCCL(337,): 2026-12-04-12:00:20.767 [HeartbeatAbnormal][CQE ERROR]cqe error status[12], time:[2026-12-04 12:0:20.338641], localInfo{deviceIp[192.168.200.22]}, remoteIP{deviceIp[192.168.200.15]}
   ```
2. **算子错层死锁实证**：
   - `node0` 全机只有 **PID 1119（Device 4, `192.168.200.15`）** 在 `12:09:00.964 UTC` 报 `fault kernel_name=MoeDistributeCombineV2_...`（`stream_id=242, task_id=1262`），且 `12-04` 仅目录 `data-dump/4/` 生成转储；
   - `node1` 全部 8 张卡均卡在后一步 `fault kernel_name=MoeDistributeDispatchV2_...`（`stream_id=242, task_id=1311`）。
3. **为何本次 `node0` 另外 7 张卡未报 `CQE ERROR`（而 `11-30` 全报了）**：
   - 本次 NPU 4 断链持续 **36.39 秒**（`11:59:44.140 → 12:00:20.528 UTC`），刚好卡在 ~35 秒 RDMA 重传超时临界点上；`node1` 8 张跨机 QP 在 `12:00:19.0~20.3` 率先击穿超时门限，0.2 秒后 NPU 4 恢复 UP，因此仅 `node1` 8 张卡记入 `roce_tx_err_pkt_num`（从 1 变为 2），`node0` 其余 7 卡未触发 CQE 错（维持 `roce_tx_err_pkt_num = 1`）。而 `11-30` NPU 6 断链长达 **6 分 31 秒**，全集群所有 15 个对端全部超时，证据在统计计数器上严丝合缝。

### 4.4 芯片与驱动层（`msnpureport`）：精确到毫秒的 `19:59:44` 物理断链与光模块掉线实证
针对演示中可能遇到的疑问——**“为什么 `hccn_tool -link_stat -g` 里只看到 `20:35 ~ 21:05` 的断链，看不到 `20:00`？”**——通过 `msnpureport -f` 导出 `910B-1` 芯片内事件日志 `slog/dev-os-4/run/event/event_20261029171957915.log` 与 `slog/host/host_kernel.log`，已拿到 **精确到毫秒的直接证据**：

1. **为什么 `link_stat` 看不到 `20:00`**：`hccn_tool -link_stat -g` 仅保留最近 **10 条（5 轮 DOWN/UP）环形记录**；NPU 4 累计断链 25 次，`20:35 ~ 21:05` 连续 5 轮断链把 `19:59:44` 的记录顶出了环形缓存。
2. **芯片内事件日志直接抓获 `19:59:44.140 CST` 物理断链（36.39 秒）**：
   ```text
   # 11:59:44.140 UTC = 北京时间 19:59:44.140：NPU 4 物理口 UP → DOWN
   [EVENT] DRV(2662,dms_poll_task):2026-12-04-11:59:44.140.935 [dms_event.c:1400] event_id=0x81078603; node_type=0x83[PORT]; event_type=0x3[port link status change(up to down)]; assertion=1[Event occur]
   # 12:00:20.528 UTC = 北京时间 20:00:20.528：36.39 秒后恢复 UP（此时 node1 8 卡刚在 12:00:19.0~20.3 全部爆 CQE status[12]）
   [EVENT] DRV(2662,dms_poll_task):2026-12-04-12:00:20.528.184 [dms_event.c:1400] event_id=0x81078603; node_type=0x83[PORT]; event_type=0x3[port link status change(up to down)]; assertion=0[Event resume]
   ```
3. **芯片内 `dmp_daemon` 直接拍到光模块本体异常掉线重启（同日 14:08）**：
   ```text
   # 06:08:06 UTC (14:08:06 CST) 断链期间，光模块就绪标志连续两次 1→0→1（每次失联精确 3.03 秒）
   [EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:20.360.071 [xsfp.c:896]xsfp_get_info(896) : xsfp_optical_ready_flag has changed from 1 to 0.(dev_id=0)
   [EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:23.390.744 [xsfp.c:896]xsfp_get_info(896) : xsfp_optical_ready_flag has changed from 0 to 1.(dev_id=0)
   [EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:41.575.548 [xsfp.c:896]xsfp_get_info(896) : xsfp_optical_ready_flag has changed from 1 to 0.(dev_id=0)
   [EVENT] ROCE(4027,dmp_daemon):2026-12-04-14:08:44.606.161 [xsfp.c:896]xsfp_get_info(896) : xsfp_optical_ready_flag has changed from 0 to 1.(dev_id=0)
   ```
4. **宿主机内核驱动层同步印证（`host_kernel.log`）**：
   - `11:59:44.044 UTC`：`dev_id=4; event_id=0x81078603`（端口断链发生）；
   - `12:00:20.431 UTC`：`dev_id=4; event_id=0x81078603`（端口断链恢复）；
   - `12:09:00.175 UTC`：`dev_id=4; event_id=0x80cb800a`（AIV 算子超时触发热复位告警）。

---

## 五、历史崩溃全量溯源（理清全部 4 次历史异常记录）

通过对两机全部历史 `plog`、`serve-node*.log` 与 `msnpureport` 事件的交叉核验，彻底厘清了自上线以来的所有异常：

| 日期时间（CST） | 性质判定 | 根因与证据 |
|---|---|---|
| `2026-11-15 07:10 ~ 07:19`（`11-15 23:10 UTC`） | 初始上线调试期重启 | 当时仍在使用旧网段 `10.157.127.7/.8`；`node0` 进程退出导致 `node1` 对 `node0` 全 8 卡报 `status[LOST]` |
| `2026-11-23 18:33 ~ 19:45`（`11-23 10:33 UTC`） | 计划内配置变更重启 | 无任何 `CQE ERROR`、无 `data-dump`；两机 `cluster.env` 修改时间为 `Nov 23 19:34 / 19:38 CST`（业务网从 `10.157.127.x` 切换为 `10.157.64.x`） |
| **`2026-11-30 17:04 ~ 17:19`**（`11-30 09:04 UTC`） | **非计划故障 #1（同源硬件故障）** | **`910B-1` NPU 6（`.17` / `1/5:1`）** 断链 **6 分 31 秒**（`17:04:07 → 17:10:38`，`0x81078603`）→ `17:10:40~43` **全集群其余 15 卡全部对 `.17` 报 `CQE status[12]`**，`.17` 对全部 15 卡报 `CQE status[12]` + `0x8c1f8608` → `17:19` 全集群 16 卡在 `MoeDistributeDispatchV2` 超时崩溃（`507034` / `ERR02005`） |
| **`2026-12-04 19:59 ~ 20:09`**（`12-04 11:59 UTC`） | **非计划故障 #2（同源硬件故障）** | **`910B-1` NPU 4（`.15` / `1/6:2`）** 断链 **36.39 秒**（`19:59:44 → 20:00:20`，`0x81078603`）→ `20:00:19~20` **`node1` 8 卡全部对 `.15` 报 `CQE status[12]`** → `node0` Dev 4 钉死 `CombineV2`、`node1` 8 卡钉死 `DispatchV2` → `20:09` 崩溃 |

> **结论**：上线稳定运行后 **100%（2/2）的非计划崩溃全部由 `910B-1` RoCE 物理光链路故障引起**。

---

## 六、全集群 16 卡 RoCE 物理层与光模块体检总表

数据采自 `2026-12-04 23:26 CST`，所有 16 卡均接入同一台锐捷交换机 **`RG-S6921-4C`（`10.157.128.12`，MAC `78:ec:b5:f8:98:06`）**，模块型号统一为华工正源 **`HG GENUINE MTRQ-4S104`**（200G QSFP56 850nm，Rx 低门限 `0.1445 mW`）。

### 6.1 `910B-1`（`node0` / `10.157.64.7`）—— 发现 2 张故障卡

| NPU | RoCE IP | 交换机端口 | 光模块 S/N（出厂日） | 温度 | Rx 光功率 4-Lane (mW) | 累计 `link_down` | `bad_rx` / `fcs_err` | `roce_tx_err` | 状态结论 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | `192.168.200.11` | `1/8:2` | `7000090650595` (`25.3.26`) | 45°C | `0.78 / 0.77 / 0.92 / 0.91` | 2（10-29 后 0） | `0 / 0` | 1 | 正常 |
| 1 | `192.168.200.12` | `1/8:1` | `7000090631193` (`25.3.20`) | 46°C | `0.64 / 0.71 / 0.76 / 0.85` | 4（10-29 后 0） | `0 / 0` | 1 | 正常 |
| 2 | `192.168.200.13` | `1/7:1` | `3000182160414` (`25.3.27`) | 52°C | `0.97 / 1.00 / 1.10 / 1.03` | 5（10-29 后 0） | `0 / 0` | 1 | 正常 |
| 3 | `192.168.200.14` | `1/7:2` | `7000090020228` (`25.3.27`) | 49°C | `0.86 / 1.06 / 1.06 / 0.98` | 3（10-29 后 0） | `0 / 0` | 1 | 正常 |
| **4** | **`192.168.200.15`** | **`1/6:2`** | **`7000090650814` (`25.3.26`)** | 50°C | `0.85 / 1.04 / 0.99 / 1.06` | **25（12-03~04 狂闪）** | **`64 / 51`（持续增长）** | 1 | **【P0 故障】12-04 主凶，光模块掉线重启** |
| 5 | `192.168.200.16` | `1/6:1` | `7000090651124` (`25.3.26`) | 48°C | `1.02 / 0.87 / 1.04 / 1.04` | 4（10-29 后 0） | `0 / 0` | 1 | 正常（`1/6` 搭档口正常） |
| **6** | **`192.168.200.17`** | **`1/5:1`** | **`7000090650864` (`25.3.26`)** | 46°C | **`0.29` / 0.85 / 0.85 / 0.85** | **10（11-30 连断 4 次）** | **`9 / 9`** | **15**（+rx_err 1, ver_err 1） | **【P0 故障】11-30 主凶，Lane0 弱光 -4.6 dB** |
| 7 | `192.168.200.18` | `1/5:2` | `7000090630400` (`25.3.20`) | 43°C | `0.63 / 0.60 / 0.66 / 0.66` | 6（10-29 后 0） | `0 / 0` | 1 | 正常（`1/5` 搭档口正常） |

### 6.2 `910B-2`（`node1` / `10.157.64.8`）—— 全部 8 卡健康

| NPU | RoCE IP | 交换机端口 | 光模块 S/N（出厂日） | 温度 | Rx 光功率 4-Lane (mW) | 累计 `link_down` | `bad_rx` / `fcs_err` | `roce_tx_err` | 状态结论 |
|---|---|---|---|---|---|---|---|---|---|
| 0 | `192.168.200.21` | `1/4:2` | `7000090651879` (`25.3.26`) | 45°C | `0.90 / 0.91 / 0.91 / 0.91` | 1（10-12 后 0） | `0 / 0` | 2 | 正常（2 次为被动受害） |
| 1 | `192.168.200.22` | `1/4:1` | `7000090650093` (`25.3.26`) | 46°C | `0.80 / 0.81 / 0.79 / 0.87` | 1（10-12 后 0） | `0 / 0` | 2 | 正常 |
| 2 | `192.168.200.23` | `1/3:2` | `7000090631113` (`25.3.20`) | 50°C | `0.78 / 0.72 / 0.73 / 0.79` | 1（10-12 后 0） | `0 / 0` | 2 | 正常 |
| 3 | `192.168.200.24` | `1/3:1` | `7000090652009` (`25.3.26`) | 50°C | `0.74 / 0.84 / 0.71 / 0.71` | 1（10-12 后 0） | `0 / 0` | 2 | 正常 |
| 4 | `192.168.200.25` | `1/2:2` | `7000090651651` (`25.3.26`) | 49°C | `1.04 / 1.16 / 1.04 / 1.09` | 4（10-29 后 0） | `0 / 0` | 2 | 正常 |
| 5 | `192.168.200.26` | `1/2:1` | `7000090020060` (`25.3.27`) | 47°C | `0.98 / 1.06 / 1.00 / 0.98` | 4（10-29 后 0） | `0 / 0` | 2 | 正常 |
| 6 | `192.168.200.27` | `1/1:1` | `7000090020209` (`25.3.27`) | 45°C | `1.02 / 0.93 / 0.95 / 0.79` | 2（10-29 后 0） | `0 / 0` | 2 | 正常 |
| 7 | `192.168.200.28` | `1/1:2` | `7000090650686` (`25.3.26`) | 43°C | `0.87 / 0.94 / 0.87 / 0.89` | 2（10-29 后 0） | `0 / 0` | 2 | 正常 |

> **关键硬件线索**：全集群唯二异常的两张卡（`910B-1` NPU 4 与 NPU 6）所使用的光模块**出厂日期同为 `2025.3.26`、序列号仅隔 50 号（`7000090650814` 与 `7000090650864`）**，存在高度批次性缺陷嫌疑。

---

## 七、排查顺带发现的 3 个运维隐患

1. **容器内 `data-dump` 异常转储已堆积 `134 GB`（中-高优先级）**：
   - 每次 MC2 超时会为每张卡生成 `4.3 GB` 的 `exception_info.*` 文件，目前 **`node0` 已占 `37 GB`、`node1` 已占 `97 GB`**（共 `134 GB`，落在 `/data/docker` overlayfs 中）。如继续累加，将持续侵蚀 `/data` 空间。
2. **宿主看门狗未随 `v0.32.0rc1` 切换，仍在空跑旧容器 `dsv41-node0`（中优先级）**：
   - `910B-1` 的 `/var/log/messages` 每 10 秒刷一条错误：`Error setting up exec command in container dsv41-node0: container ... is not running`；同时 `/data/dsv41/logs/monitor/` 下无新容器 `dsv41-032-node0/1` 的看门狗采样日志，导致故障发生时未能按手册 §12.2 产生宿主侧 10 秒级独立监控记录。
3. **业务网 `bond0`/`bond1` 存在两次双机同时全断记录（备忘）**：
   - `dmesg` 显示两台机的全部 4 个 25G `mlx5_core` 业务网口在 **`12-01 15:09~15:42`（33 分钟）** 与 **`12-02 16:35~16:38`（3.5 分钟）** 均同时 `Link down`。虽与本次 NPU RoCE 崩溃无直接因果，若非计划内业务交换机割接，建议同步网络侧核实。

---

## 八、根治整改方案与验收标准

### 8.1 P0：立即处理（硬件更换 + 交换机协查）

1. **交换机侧协查（锐捷 `RG-S6921-4C`，管理 IP `10.157.128.12`）**：
   - 拉取端口 **`FHGigabitEthernet 1/6:2`**（`12-04 14:00 ~ 21:10`）与 **`FHGigabitEthernet 1/5:1`**（`11-30 16:50 ~ 17:45`）的日志（如 `show logging | include 1/6:2`）、对端收发光功率及 CRC/Input Errors，用于明早汇报双端互证并确认交换机侧 400G 模块是否需要同换。
2. **维护窗口硬件更换清单（一次到位，杜绝反复）**：
   - **必换 #1**：`910B-1` **NPU 4（`192.168.200.15` / `1/6:2`）** 200G 光模块（S/N `7000090650814`）+ 清洁/更换对应 MPO 1 分 2 光纤跳线；
   - **必换 #2**：`910B-1` **NPU 6（`192.168.200.17` / `1/5:1`）** 200G 光模块（S/N `7000090650864`）+ 清洁/更换对应 MPO 1 分 2 光纤跳线；
   - 若交换机侧查出 `1/6` 或 `1/5` 的 400G 模块自身发射功率偏低（例如导致 NPU 6 Lane 0 仅收到 `0.29 mW`），同步更换对应交换机侧 400G 光模块或倒换至空闲 400G 端口。
3. **更换后验收标准**：
   - 换完后对两张卡执行计数清零：`hccn_tool -i 4 -stat -c && hccn_tool -i 6 -stat -c`；
   - 正常推理压测 ≥ 30 分钟后复查：
     - `mac_rx_fcs_err_pkt_num == 0` 且 `mac_rx_bad_pkt_num == 0`；
     - `link down count` 增量为 `0`；
     - 4 个 Lane `Rx Power` 均 `> 0.6 mW` 且同模块最大/最小 Lane 差值 `< 1.5 dB`。

### 8.2 P1：本周运维加固（防复发、早告警）

1. **在宿主看门狗增加 NPU RoCE 物理层巡检告警**：
   - 停掉指向旧容器 `dsv41-node0` 的残留监控进程，按手册启动新 `watch-node.sh`；
   - 增补每分钟只读巡检脚本，对全集群 16 卡监控以下 4 个阈值，一触发即发告警（将故障拦截在“0.6s 微闪断 / 单个 FCS 错包 / 光衰”阶段，不等业务跑崩）：
     - `link down count` 相对基线增量 `> 0`；
     - `mac_rx_fcs_err_pkt_num` 或 `mac_rx_bad_pkt_num` 增量 `> 0`；
     - 任意 Lane `Rx Power < 0.45 mW`；
     - 芯片事件出现 `0x81078603` 或 `xsfp_optical_ready_flag`。
2. **清理 134 GB 异常转储文件**：
   - 如需留档，仅备份 1 MB 左右的 `mc2_exception_info_*`，清理旧的 4.3 GB `exception_info.*`：
     ```bash
     docker exec dsv41-032-node0 rm -f /workspace/extra-info/data-dump/*/exception_info.*
     docker exec dsv41-032-node1 rm -f /workspace/extra-info/data-dump/*/exception_info.*
     ```

### 8.3 P2：可选架构韧性评估（不能替代硬件修复）

- 若后续需进一步降低交换机压力，可按 [操作手册 §12.5 E1](file:///Users/lin/Desktop/work/大模型部署/acend910b-DeepSeek/v0.32.0rc1/910B双机部署DeepSeek-V4.1-Flash操作手册-v0.32.0rc1.md#L807) 对 `HCCL_INTRA_ROCE_OVERRIDE=0` 做 A/B 压测评估（节点内通信走 HCCS，仅跨机 EP16 走 RoCE）；但跨机仍依赖每卡 RoCE 链路，**硬件更换仍是唯一治本措施**。

---

## 九、附录：明天现场演示 5 步一键复现命令

按顺序执行即可在现场完整还原全部证据链（均为只读命令，不影响在线推理）：

```bash
# Step 1【910B-2】：展示 12-04 20:00:19 (12:00:19 UTC) 全部 8 卡齐报 CQE status[12] 指向唯一 IP 192.168.200.15
docker exec dsv41-032-node1 bash -c \
  'grep -h "CQE ERROR" /root/ascend/log/debug/plog/plog-*.log 2>/dev/null | grep "2026-12-04-12:00"'

# Step 2【910B-1 & 910B-2】：展示 Watchdog 主线程栈（排除 vLLM 调度死锁）
docker exec dsv41-032-node0 tail -n 24 /root/ascend/log/vllm_ascend/VLLM_STACK_DUMP_for_engine_0_323.log

# Step 3【910B-1】：展示 8 卡横向体检总表（一眼锁定 NPU 4 与 NPU 6，同时证明 PFC=0、搭档口全正常）
HCCN=/usr/local/Ascend/driver/tools/hccn_tool
for i in {0..7}; do
  ip=$($HCCN -i $i -ip -g | awk -F: '/ipaddr/{print $2}')
  port=$($HCCN -i $i -lldp -g | awk '/Ifname:/{sub(/.*Ifname:[ \t]*/,""); print}')
  down=$($HCCN -i $i -link_stat -g | awk -F: '/link down count/{gsub(/ /,"",$2); print $2}')
  fcs=$($HCCN -i $i -stat -g | awk -F: '/mac_rx_fcs_err_pkt_num/{print $2}')
  rtx=$($HCCN -i $i -stat -g | awk -F: '/roce_tx_err_pkt_num/{print $2}')
  printf "NPU %d | %-14s | %-26s | down=%-2s | fcs=%-3s | roce_tx_err=%s\n" \
    "$i" "$ip" "$port" "$down" "$fcs" "$rtx"
done

# Step 4【910B-1】：从芯片内导出 dev-os-4 精确到 19:59:44.140 CST (11:59:44 UTC) 的断链与 14:08 光模块掉线实证
mkdir -p /tmp/demo-npu && (cd /tmp/demo-npu && /usr/local/Ascend/driver/tools/msnpureport -f >/dev/null 2>&1)
grep -hE "2026-12-04-(06:08|14:08|11:59:44|12:00:20)" /tmp/demo-npu/*/slog/dev-os-4/run/event/event_*.log
rm -rf /tmp/demo-npu

# Step 5【910B-1】：展示 NPU 4 & NPU 6 同批次光模块 S/N 及 NPU 6 Lane0 弱光（派单直接用）
for i in 4 6; do
  echo "==== NPU $i 光模块 ===="
  $HCCN -i $i -optical -g | grep -iE "vendor name|part number|serial number|manufact|Rx Power|RxPower Low"
done
```
