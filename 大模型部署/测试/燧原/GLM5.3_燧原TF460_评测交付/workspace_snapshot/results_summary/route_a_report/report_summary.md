# DeepSeek-V4.1-Flash 压测与 PD 分离推算结果汇总

- **SLA 口径**：`MEAN TTFT <= 10000 ms` 且 `MEAN TPOT <= 30 ms`
- **PD 工程效率系数**：保守 `η = 0.85` / 乐观 `η = 0.90`（按输出长度 `1024` tokens 折算）

## 1. 硬件 SLA 合规最大产出与 PD 分离推算总表

| 硬件平台 | 轨道 | 卡数 | 纯 P 上限 R_P (req/s) | 80K 纯 D 上限 (tok/s) | 混部实测 (tok/s) | 混部单卡 (tok/s/卡) | 理论 P:D 比 | 推荐配比 | PD 单卡推算 (η=0.85~0.90) | PD 相对混部增益 |
|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|
| Enflame-TF460-1x8 | speed_bench | 8 | 0.49 | 1363.3 | 139.8 (未达标) | 17.5 | 2.71 | **3P1D** | 36.2 ~ 38.3 | 2.07x |

## 2. 数据质量与缓存审计告警

- ✅ 所有点位均通过缓存命中率（>= 80%）、输出长度（偏差 <= 5%）与零失败请求审计。

## 3. 生成图表清单

1. `01_pareto_frontier.png` —— 单卡归一化 & 整套部署帕累托前沿曲线
2. `02_concurrency_sweep.png` —— TTFT / TPOT 并发扫描与 SLA 拐点图
3. `03_sla_goodput_comparison.png` —— SLA 合规最大吞吐对比柱状图（含混部 vs PD 推算）
4. `04_pd_disagg_projection.png` —— 单实例 P/D 瓶颈拆解与 `xP:yD` 配比收益曲线
5. `05_latency_tail_and_itl.png` —— Mean/P50/P95/P99 长尾分布与 DSpark ITL 对比
6. `06_mtp_and_cache_health.png` —— 双轨投机接受长度与服务端前缀缓存命中率审计

完整配比测算明细见 `pd_sizing_table.csv`。
