#!/usr/bin/env python3
"""analyze_and_plot.py —— 910B vs 燧原 L600 压测汇总、PD 分离配比推算与 6 类标准性能图表一键生成。

支持输入：
  1) run_bench_suite.sh 产出的目录（递归扫描 meta.json + result.json 或 summary.csv）；
  2) --demo 模式：生成仿真对比样例（用于验证绘图流水线与提前预览 6 张图效果）。

输出物：
  - 01_pareto_frontier.png        帕累托前沿曲线（单卡归一化 & 整套部署）
  - 02_concurrency_sweep.png      并发扫描联动图（TTFT & TPOT + SLA 红线）
  - 03_sla_goodput_comparison.png SLA 合规最大吞吐对比柱状图（混部 vs PD 推算）
  - 04_pd_disagg_projection.png   单机 P/D 能力拆解 & xP:yD 集群配比收益图
  - 05_latency_tail_and_itl.png   长尾分位（Mean/P50/P95/P99）与 TPOT vs ITL 风险图
  - 06_mtp_and_cache_health.png   DSpark 投机接受长度与服务端前缀缓存命中率审计图
  - pd_sizing_table.csv           全量 xP:yD 配比测算明细表
  - report_summary.md             可直接贴入评审报告的 Markdown 结论汇总
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.font_manager as fm
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


# 按 D:P 节点比（n_d / n_p）单调递增排列，使配比收益曲线呈单峰平滑分布
CANDIDATE_PD_RATIOS = [
    (3, 1),
    (2, 1),
    (3, 2),
    (1, 1),
    (3, 4),
    (2, 3),
    (1, 2),
    (2, 5),
    (1, 3),
    (1, 4),
    (1, 5),
    (1, 6),
]

PALETTE = [
    "#1f77b4",  # 深蓝
    "#d62728",  # 砖红
    "#2ca02c",  # 翠绿
    "#ff7f0e",  # 琥珀橙
    "#9467bd",  # 紫
    "#17becf",  # 青
    "#8c564b",  # 棕
    "#e377c2",  # 粉
]


def configure_matplotlib_fonts() -> str:
    """自动选择本机可用的 CJK 字体，避免中文渲染乱码。"""
    preferred = [
        "PingFang SC",
        "Heiti SC",
        "STHeiti",
        "Arial Unicode MS",
        "Noto Sans CJK SC",
        "Noto Sans CJK",
        "WenQuanYi Micro Hei",
        "SimHei",
        "Microsoft YaHei",
        "DejaVu Sans",
    ]
    available = {f.name for f in fm.fontManager.ttflist}
    chosen = "DejaVu Sans"
    for name in preferred:
        if name in available:
            chosen = name
            break
    plt.rcParams["font.sans-serif"] = [chosen, "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.dpi"] = 180
    plt.rcParams["savefig.dpi"] = 180
    plt.rcParams["axes.grid"] = True
    plt.rcParams["grid.alpha"] = 0.28
    plt.rcParams["grid.linestyle"] = "--"
    return chosen


def _to_float(val, default=math.nan) -> float:
    if val is None or val == "":
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def load_records(input_paths: list[str]) -> pd.DataFrame:
    """加载 meta.json+result.json 或 summary.csv，去重后返回统一 DataFrame。"""
    rows: list[dict] = []
    seen_keys: set[tuple] = set()

    for raw_p in input_paths:
        p = Path(raw_p)
        if not p.exists():
            print(f"[warn] 忽略不存在的输入路径：{p}", file=sys.stderr)
            continue

        # 优先扫描 meta.json + result.json（字段最全）
        meta_files = [p] if p.name == "meta.json" else sorted(p.rglob("meta.json"))
        for mf in meta_files:
            rf = mf.parent / "result.json"
            if not rf.exists():
                continue
            meta = json.loads(mf.read_text(encoding="utf-8"))
            res = json.loads(rf.read_text(encoding="utf-8"))
            delta = meta.get("server_metrics_delta") or {}

            key = (
                meta.get("hardware", "unknown"),
                meta.get("track", "default"),
                meta.get("mode", "colocated"),
                int(meta.get("concurrency", res.get("max_concurrency", 1))),
                str(rf.resolve()),
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)

            accept_len = res.get("spec_decode_acceptance_length")
            if accept_len is None:
                accept_len = delta.get("spec_acceptance_length")
            accept_rate = res.get("spec_decode_acceptance_rate")
            if accept_rate is None:
                accept_rate = delta.get("spec_acceptance_rate_pct")

            completed = int(res.get("completed", 0))
            avg_out = meta.get("actual_avg_output_tokens")
            if avg_out is None:
                tot_out = _to_float(res.get("total_output_tokens"))
                if completed > 0 and math.isfinite(tot_out):
                    avg_out = tot_out / completed
            avg_out_retok = meta.get("actual_avg_output_tokens_retokenized")
            if avg_out_retok is None:
                tot_retok = _to_float(res.get("total_output_tokens_retokenized"))
                if completed > 0 and math.isfinite(tot_retok):
                    avg_out_retok = tot_retok / completed
            kv_peak = delta.get("peak_kv_cache_usage_max")
            if kv_peak is None:
                kv_peak = delta.get("post_kv_cache_usage_max")
            hit_rate = delta.get("prefix_cache_hit_rate")
            if hit_rate is None and isinstance(res.get("sglang_cache_report"), dict):
                pct = _to_float(res["sglang_cache_report"].get("cache_hit_rate_pct"))
                if math.isfinite(pct):
                    hit_rate = pct / 100.0

            rows.append(
                {
                    "hardware": str(meta.get("hardware", "unknown")),
                    "num_cards": int(meta.get("num_cards", 8)),
                    "num_nodes": int(meta.get("num_nodes", 1)),
                    "precision": str(meta.get("precision", "")),
                    "engine": str(meta.get("engine", "")),
                    "bench_client": str(meta.get("bench_client") or res.get("bench_client") or "vllm"),
                    "backend": str(meta.get("backend") or res.get("backend") or ""),
                    "itl_mode": str(meta.get("itl_mode") or res.get("itl_mode") or "raw_chunk_interval"),
                    "track": str(meta.get("track", "speed_bench")),
                    "mode": str(meta.get("mode", "colocated")),
                    "concurrency": int(meta.get("concurrency", res.get("max_concurrency", 1))),
                    "completed": completed,
                    "failed": int(res.get("failed", 0)),
                    "duration_s": _to_float(res.get("duration")),
                    "avg_output_tokens": _to_float(avg_out),
                    "avg_output_tokens_retokenized": _to_float(avg_out_retok),
                    "req_throughput": _to_float(res.get("request_throughput")),
                    "req_goodput": _to_float(res.get("request_goodput")),
                    "out_throughput": _to_float(res.get("output_throughput")),
                    "total_throughput": _to_float(res.get("total_token_throughput")),
                    "mean_ttft_ms": _to_float(res.get("mean_ttft_ms")),
                    "p50_ttft_ms": _to_float(res.get("median_ttft_ms", res.get("p50_ttft_ms"))),
                    "p95_ttft_ms": _to_float(res.get("p95_ttft_ms")),
                    "p99_ttft_ms": _to_float(res.get("p99_ttft_ms")),
                    "mean_tpot_ms": _to_float(res.get("mean_tpot_ms")),
                    "p50_tpot_ms": _to_float(res.get("median_tpot_ms", res.get("p50_tpot_ms"))),
                    "p95_tpot_ms": _to_float(res.get("p95_tpot_ms")),
                    "p99_tpot_ms": _to_float(res.get("p99_tpot_ms")),
                    "mean_itl_ms": _to_float(res.get("mean_itl_ms")),
                    "p50_itl_ms": _to_float(res.get("median_itl_ms", res.get("p50_itl_ms"))),
                    "p95_itl_ms": _to_float(res.get("p95_itl_ms")),
                    "p99_itl_ms": _to_float(res.get("p99_itl_ms")),
                    "accept_len": _to_float(accept_len),
                    "accept_rate_pct": _to_float(accept_rate),
                    "srv_cache_hit_rate": _to_float(hit_rate),
                    "srv_kv_usage_max": _to_float(kv_peak),
                    "peak_waiting_requests": _to_float(delta.get("peak_waiting_requests")),
                }
            )

        # 若未发现 meta.json，则回退读取 summary.csv
        if not meta_files:
            csv_files = [p] if p.suffix == ".csv" else sorted(p.rglob("summary.csv"))
            for cf in csv_files:
                with cf.open("r", encoding="utf-8") as fh:
                    for rec in csv.DictReader(fh):
                        rows.append(
                            {
                                "hardware": rec["hardware"],
                                "num_cards": int(rec["num_cards"]),
                                "num_nodes": int(rec.get("num_nodes") or 1),
                                "precision": rec.get("precision", ""),
                                "engine": rec.get("engine", ""),
                                "bench_client": rec.get("bench_client", ""),
                                "backend": rec.get("backend", ""),
                                "itl_mode": rec.get("itl_mode", "raw_chunk_interval"),
                                "track": rec.get("track", "speed_bench"),
                                "mode": rec.get("mode", "colocated"),
                                "concurrency": int(rec["concurrency"]),
                                "completed": int(rec.get("completed") or 0),
                                "failed": int(rec.get("failed") or 0),
                                "duration_s": _to_float(rec.get("duration_s")),
                                "avg_output_tokens": _to_float(rec.get("avg_output_tokens")),
                                "avg_output_tokens_retokenized": _to_float(rec.get("avg_output_tokens_retokenized")),
                                "req_throughput": _to_float(rec.get("req_throughput")),
                                "req_goodput": _to_float(rec.get("req_goodput")),
                                "out_throughput": _to_float(rec.get("out_throughput")),
                                "total_throughput": _to_float(rec.get("total_throughput")),
                                "mean_ttft_ms": _to_float(rec.get("mean_ttft_ms")),
                                "p50_ttft_ms": _to_float(rec.get("p50_ttft_ms")),
                                "p95_ttft_ms": _to_float(rec.get("p95_ttft_ms")),
                                "p99_ttft_ms": _to_float(rec.get("p99_ttft_ms")),
                                "mean_tpot_ms": _to_float(rec.get("mean_tpot_ms")),
                                "p50_tpot_ms": _to_float(rec.get("p50_tpot_ms")),
                                "p95_tpot_ms": _to_float(rec.get("p95_tpot_ms")),
                                "p99_tpot_ms": _to_float(rec.get("p99_tpot_ms")),
                                "mean_itl_ms": _to_float(rec.get("mean_itl_ms")),
                                "p50_itl_ms": _to_float(rec.get("p50_itl_ms")),
                                "p95_itl_ms": _to_float(rec.get("p95_itl_ms")),
                                "p99_itl_ms": _to_float(rec.get("p99_itl_ms")),
                                "accept_len": _to_float(rec.get("accept_len")),
                                "accept_rate_pct": _to_float(rec.get("accept_rate_pct")),
                                "srv_cache_hit_rate": _to_float(rec.get("srv_cache_hit_rate")),
                                "srv_kv_usage_max": _to_float(rec.get("srv_kv_usage_max")),
                                "peak_waiting_requests": _to_float(rec.get("peak_waiting_requests")),
                            }
                        )

    if not rows:
        raise ValueError("未找到任何有效压测结果（meta.json+result.json 或 summary.csv）。")

    df = pd.DataFrame(rows)
    before_dedup = len(df)
    df = df.drop_duplicates(
        subset=["hardware", "track", "mode", "concurrency"], keep="last"
    ).reset_index(drop=True)
    if len(df) < before_dedup:
        print(
            f"[info] 检测到 {before_dedup - len(df)} 条重复点位记录（同 hardware/track/mode/concurrency），已自动去重并保留最新一次结果。",
            file=sys.stderr,
        )
    return enrich_dataframe(df)


def enrich_dataframe(
    df: pd.DataFrame,
    ttft_sla_ms: float = 10000.0,
    tpot_sla_ms: float = 30.0,
    sla_stat: str = "mean",
) -> pd.DataFrame:
    df = df.copy()
    ttft_col = f"{sla_stat}_ttft_ms"
    tpot_col = f"{sla_stat}_tpot_ms"
    df["sla_ttft_ms"] = df[ttft_col]
    df["sla_tpot_ms"] = df[tpot_col]

    # 单用户生成速度 = 1000 / TPOT(ms)
    df["user_tps"] = np.where(df["sla_tpot_ms"] > 0, 1000.0 / df["sla_tpot_ms"], np.nan)
    df["out_tps_per_card"] = df["out_throughput"] / df["num_cards"]
    df["req_s_per_card"] = df["req_throughput"] / df["num_cards"]
    df["series_label"] = df["hardware"] + " [" + df["track"] + "]"

    def _pass(row) -> bool:
        if row["failed"] > 0 or row["completed"] <= 0:
            return False
        mode = row["mode"]
        if mode in ("pure-p", "pure-p-tuned", "cold-p"):
            return math.isfinite(row["sla_ttft_ms"]) and row["sla_ttft_ms"] <= ttft_sla_ms
        if mode == "pure-d":
            return math.isfinite(row["sla_tpot_ms"]) and row["sla_tpot_ms"] <= tpot_sla_ms
        return (
            math.isfinite(row["sla_ttft_ms"])
            and row["sla_ttft_ms"] <= ttft_sla_ms
            and math.isfinite(row["sla_tpot_ms"])
            and row["sla_tpot_ms"] <= tpot_sla_ms
        )

    df["sla_pass"] = df.apply(_pass, axis=1)
    return df.sort_values(["hardware", "track", "mode", "concurrency"]).reset_index(drop=True)


def pareto_frontier(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """计算二维最大化帕累托前沿（同时最大化 x=单用户速度 与 y=系统吞吐）。"""
    valid = [(x, y) for x, y in points if math.isfinite(x) and math.isfinite(y)]
    # 按 x 降序、y 降序排序，扫描维护 y 的历史最大值
    valid.sort(key=lambda pt: (-pt[0], -pt[1]))
    frontier: list[tuple[float, float]] = []
    max_y = -math.inf
    for x, y in valid:
        if y > max_y:
            frontier.append((x, y))
            max_y = y
    frontier.sort(key=lambda pt: pt[0])
    return frontier


def compute_pd_projections(
    df: pd.DataFrame,
    output_len: int = 1024,
    eta_cons: float = 0.85,
    eta_opt: float = 0.90,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """根据纯 P 与 80K 纯 D 的 SLA 合规上限，推算各 xP:yD 集群配比的产出与增益。"""
    sizing_rows: list[dict] = []
    summary_rows: list[dict] = []

    for (hw, track), grp in df.groupby(["hardware", "track"]):
        num_cards = int(grp["num_cards"].iloc[0])
        num_nodes = int(grp["num_nodes"].iloc[0])

        def peak_metric(mode: str, col: str) -> tuple[float, int | None, bool]:
            sub = grp[grp["mode"] == mode]
            if sub.empty:
                return math.nan, None, False
            ok = sub[sub["sla_pass"]]
            if not ok.empty:
                idx = ok[col].idxmax()
                return float(ok.loc[idx, col]), int(ok.loc[idx, "concurrency"]), True
            # 若无达标点，取延迟最接近 SLA 的最小并发点仅作参考并标记 sla_met=False
            idx = sub["concurrency"].idxmin()
            return float(sub.loc[idx, col]), int(sub.loc[idx, "concurrency"]), False

        # 若存在 pure-p-tuned（例如 L600 关投机/放大 batched_tokens 的专职 P 档），
        # 同时推算「默认参数 PD」与「P 专职参数 PD」两组配比，便于直接对比专职调优收益
        p_modes_to_eval = ["pure-p"]
        if not grp[grp["mode"] == "pure-p-tuned"].empty:
            p_modes_to_eval.append("pure-p-tuned")

        for p_mode in p_modes_to_eval:
            hw_label = hw if p_mode == "pure-p" else f"{hw} (P专职档)"
            rp, rp_c, rp_met = peak_metric(p_mode, "req_throughput")
            td_out, rd_c, rd_met = peak_metric("pure-d", "out_throughput")
            rd = (td_out / output_len) if math.isfinite(td_out) else math.nan
            coloc_out, coloc_c, coloc_met = peak_metric("colocated", "out_throughput")
            coloc_per_card = (coloc_out / num_cards) if math.isfinite(coloc_out) else math.nan

            best_ratio = None
            best_pd_per_card_cons = -math.inf
            best_pd_per_card_opt = math.nan

            if math.isfinite(rp) and math.isfinite(rd) and rp > 0 and rd > 0:
                ideal_p_to_d = rd / rp
                for np_cnt, nd_cnt in CANDIDATE_PD_RATIOS:
                    raw_req_s = min(np_cnt * rp, nd_cnt * rd)
                    eff_req_cons = eta_cons * raw_req_s
                    eff_req_opt = eta_opt * raw_req_s
                    out_cons = eff_req_cons * output_len
                    out_opt = eff_req_opt * output_len
                    total_cards = (np_cnt + nd_cnt) * num_cards
                    per_card_cons = out_cons / total_cards
                    per_card_opt = out_opt / total_cards
                    p_util = raw_req_s / (np_cnt * rp)
                    d_util = raw_req_s / (nd_cnt * rd)
                    gain_cons = (per_card_cons / coloc_per_card) if (math.isfinite(coloc_per_card) and coloc_per_card > 0) else math.nan

                    sizing_rows.append(
                        {
                            "hardware": hw_label,
                            "track": track,
                            "cards_per_unit": num_cards,
                            "ratio": f"{np_cnt}P{nd_cnt}D",
                            "n_p": np_cnt,
                            "n_d": nd_cnt,
                            "total_cards": total_cards,
                            "rp_req_s": round(rp, 4),
                            "rd_req_s": round(rd, 4),
                            "cluster_req_s_cons": round(eff_req_cons, 4),
                            "cluster_out_tps_cons": round(out_cons, 2),
                            "per_card_out_tps_cons": round(per_card_cons, 2),
                            "per_card_out_tps_opt": round(per_card_opt, 2),
                            "p_utilization": round(p_util, 3),
                            "d_utilization": round(d_util, 3),
                            "gain_vs_colocated_cons": round(gain_cons, 3) if math.isfinite(gain_cons) else math.nan,
                        }
                    )
                    if per_card_cons > best_pd_per_card_cons:
                        best_pd_per_card_cons = per_card_cons
                        best_pd_per_card_opt = per_card_opt
                        best_ratio = f"{np_cnt}P{nd_cnt}D"
            else:
                ideal_p_to_d = math.nan
                best_pd_per_card_cons = math.nan

            summary_rows.append(
                {
                    "hardware": hw_label,
                    "track": track,
                    "num_cards": num_cards,
                    "num_nodes": num_nodes,
                    "pure_p_req_s": rp,
                    "pure_p_best_c": rp_c,
                    "pure_p_sla_met": rp_met,
                    "pure_d_out_tps": td_out,
                    "pure_d_req_s": rd,
                    "pure_d_best_c": rd_c,
                    "pure_d_sla_met": rd_met,
                    "coloc_out_tps": coloc_out,
                    "coloc_per_card_tps": coloc_per_card,
                    "coloc_best_c": coloc_c,
                    "coloc_sla_met": coloc_met,
                    "ideal_p_to_d_ratio": ideal_p_to_d,
                    "best_pd_ratio": best_ratio or "-",
                    "pd_per_card_tps_cons": best_pd_per_card_cons,
                    "pd_per_card_tps_opt": best_pd_per_card_opt,
                    "pd_gain_vs_coloc_cons": (best_pd_per_card_cons / coloc_per_card)
                    if (math.isfinite(best_pd_per_card_cons) and math.isfinite(coloc_per_card) and coloc_per_card > 0)
                    else math.nan,
                }
            )

    return pd.DataFrame(summary_rows), pd.DataFrame(sizing_rows)


def _color_map(labels: list[str]) -> dict[str, str]:
    uniq = sorted(set(labels))
    return {lbl: PALETTE[i % len(PALETTE)] for i, lbl in enumerate(uniq)}


def plot_01_pareto(df: pd.DataFrame, out_dir: Path, tpot_sla_ms: float) -> None:
    """图 1：帕累托前沿曲线（左：单卡归一化；右：整套部署吞吐）。"""
    sub = df[df["mode"].isin(["colocated", "pure-d"]) & df["user_tps"].notna() & (df["out_throughput"] > 0)]
    if sub.empty:
        return

    fig, axes = plt.subplots(1, 2, figsize=(14, 5.8), sharey=False)
    colors = _color_map(sub["series_label"].tolist())
    sla_x = 1000.0 / tpot_sla_ms

    for ax, y_col, y_label, title in [
        (axes[0], "out_tps_per_card", "单卡输出吞吐 (tok/s/card)", "单卡归一化帕累托前沿（越高越靠右越优）"),
        (axes[1], "out_throughput", "整套部署总输出吞吐 (tok/s)", "整套部署帕累托前沿（910B 双机 vs L600 单机）"),
    ]:
        ax.axvline(sla_x, color="#d62728", linestyle="--", linewidth=1.6, label=f"SLA 门限 (TPOT={tpot_sla_ms:.0f}ms → {sla_x:.1f} tok/s/user)")
        ax.axvspan(sla_x, max(sla_x * 1.1, sub["user_tps"].max() * 1.12), color="#2ca02c", alpha=0.05)

        for (lbl, mode), grp in sub.groupby(["series_label", "mode"]):
            c = colors[lbl]
            ls = "-" if mode == "colocated" else "--"
            marker = "o" if mode == "colocated" else "^"
            mode_cn = "混部" if mode == "colocated" else "80K纯D"
            pts = list(zip(grp["user_tps"], grp[y_col]))
            pf = pareto_frontier(pts)
            # 先画所有实测散点（区分是否达标）
            ax.scatter(grp["user_tps"], grp[y_col], color=c, marker=marker, s=48, alpha=0.85, zorder=4)
            # 画帕累托前沿包络
            if pf:
                px, py = zip(*pf)
                ax.plot(px, py, color=c, linestyle=ls, linewidth=2.1, label=f"{lbl} ({mode_cn})", zorder=3)
            # 标注并发度 c
            for _, row in grp.iterrows():
                ax.annotate(
                    f"c{int(row['concurrency'])}",
                    (row["user_tps"], row[y_col]),
                    textcoords="offset points",
                    xytext=(4, 4),
                    fontsize=7.5,
                    color=c,
                    alpha=0.9,
                )

        ax.set_xlabel("单用户生成速度 (tok/s/user = 1000 / TPOT)")
        ax.set_ylabel(y_label)
        ax.set_title(title)
        ax.legend(fontsize=8, loc="best", framealpha=0.9)

    fig.suptitle("图 1 · DeepSeek-V4.1-Flash (80K / 90% 缓存命中 → 1K) 帕累托前沿对比", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_dir / "01_pareto_frontier.png")
    plt.close(fig)


def plot_02_concurrency_sweep(
    df: pd.DataFrame,
    out_dir: Path,
    ttft_sla_ms: float,
    tpot_sla_ms: float,
    sla_stat: str = "mean",
) -> None:
    """图 2：并发扫描双联图（左：TTFT vs 并发；右：TPOT vs 并发，主曲线与 --sla-stat 严格联动）。"""
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.6))
    colors = _color_map(df["series_label"].tolist())
    stat_lbl = sla_stat.upper()

    # 左图：TTFT（展示 colocated、pure-p 与 pure-p-tuned）
    ax = axes[0]
    sub_p = df[df["mode"].isin(["colocated", "pure-p", "pure-p-tuned"]) & df["sla_ttft_ms"].notna()]
    ax.axhline(ttft_sla_ms / 1000.0, color="#d62728", linestyle="--", linewidth=1.6, label=f"TTFT SLA ({stat_lbl}) = {ttft_sla_ms/1000:.1f}s")
    for (lbl, mode), grp in sub_p.groupby(["series_label", "mode"]):
        grp = grp.sort_values("concurrency")
        c = colors[lbl]
        ls = "-" if mode == "colocated" else (":" if mode == "pure-p" else "-.")
        mode_cn = {"colocated": "混部", "pure-p": "纯P", "pure-p-tuned": "纯P专职档"}[mode]
        ax.plot(grp["concurrency"], grp["sla_ttft_ms"] / 1000.0, color=c, linestyle=ls, marker="o", linewidth=2.0, label=f"{lbl} {mode_cn} {stat_lbl}")
        if mode == "colocated" and sla_stat in ("mean", "p50") and grp["p95_ttft_ms"].notna().any():
            ax.plot(grp["concurrency"], grp["p95_ttft_ms"] / 1000.0, color=c, linestyle="--", linewidth=1.0, alpha=0.55)
            ax.fill_between(grp["concurrency"], grp["sla_ttft_ms"] / 1000.0, grp["p95_ttft_ms"] / 1000.0, color=c, alpha=0.08)
    ax.set_xlabel("并发会话数 (Concurrency)")
    ax.set_ylabel("首字延迟 TTFT (s)")
    ax.set_title(f"TTFT 随并发变化（实线={stat_lbl}，阴影带至 P95）")
    ax.legend(fontsize=7.8, loc="best")

    # 右图：TPOT（展示 colocated 与 pure-d）
    ax = axes[1]
    sub_d = df[df["mode"].isin(["colocated", "pure-d"]) & df["sla_tpot_ms"].notna() & (df["sla_tpot_ms"] > 0)]
    ax.axhline(tpot_sla_ms, color="#d62728", linestyle="--", linewidth=1.6, label=f"TPOT SLA ({stat_lbl}) = {tpot_sla_ms:.0f}ms")
    for (lbl, mode), grp in sub_d.groupby(["series_label", "mode"]):
        grp = grp.sort_values("concurrency")
        c = colors[lbl]
        ls = "-" if mode == "colocated" else "--"
        mode_cn = "混部" if mode == "colocated" else "80K纯D"
        ax.plot(grp["concurrency"], grp["sla_tpot_ms"], color=c, linestyle=ls, marker="s", linewidth=2.0, label=f"{lbl} {mode_cn} {stat_lbl}")
        if mode == "colocated" and sla_stat in ("mean", "p50") and grp["p95_tpot_ms"].notna().any():
            ax.fill_between(grp["concurrency"], grp["sla_tpot_ms"], grp["p95_tpot_ms"], color=c, alpha=0.08)
    ax.set_xlabel("并发会话数 (Concurrency)")
    ax.set_ylabel("每 Token 生成耗时 TPOT (ms)")
    ax.set_title(f"TPOT 随并发变化（{stat_lbl} 口径：混部 vs 80K 纯 D 解耦）")
    ax.legend(fontsize=7.8, loc="best")

    fig.suptitle("图 2 · 并发扫描延迟曲线与 SLA 拐点定位", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_dir / "02_concurrency_sweep.png")
    plt.close(fig)


def plot_03_sla_goodput(summary_df: pd.DataFrame, out_dir: Path) -> None:
    """图 3：SLA 合规最大吞吐对比柱状图（整套部署 vs 单卡归一化；混部实测 vs PD 分离推算）。"""
    if summary_df.empty:
        return
    labels = [f"{r.hardware}\n[{r.track}]" for r in summary_df.itertuples()]
    x = np.arange(len(labels))
    w = 0.34

    fig, axes = plt.subplots(1, 2, figsize=(13.8, 5.4))

    # 左图：整套部署（混部实测 vs 80K 纯 D 上限）
    ax = axes[0]
    coloc_tot = summary_df["coloc_out_tps"].fillna(0.0).to_numpy()
    pured_tot = summary_df["pure_d_out_tps"].fillna(0.0).to_numpy()
    b1 = ax.bar(x - w / 2, coloc_tot, width=w, label="混部实测（满足 SLA）", color="#1f77b4")
    b2 = ax.bar(x + w / 2, pured_tot, width=w, label="单实例 80K 纯 D 上限", color="#ff7f0e")
    for bars in (b1, b2):
        for bar in bars:
            h = bar.get_height()
            if h > 0:
                ax.annotate(f"{h:.0f}", (bar.get_x() + bar.get_width() / 2, h), ha="center", va="bottom", fontsize=8.5)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=7.8, rotation=12, ha="right")
    ax.set_ylabel("输出吞吐 (tok/s)")
    ax.set_title("整套部署 SLA 合规输出吞吐（910B 16卡 vs L600 8卡）")
    ax.legend(fontsize=8.5)

    # 右图：单卡归一化（混部实测 vs PD 分离最优配比保守推算）
    ax = axes[1]
    coloc_pc = summary_df["coloc_per_card_tps"].fillna(0.0).to_numpy()
    pd_pc = summary_df["pd_per_card_tps_cons"].fillna(0.0).to_numpy()
    b3 = ax.bar(x - w / 2, coloc_pc, width=w, label="混部实测（每卡）", color="#1f77b4")
    b4 = ax.bar(x + w / 2, pd_pc, width=w, label="PD 分离最优配比推算（η=0.85 每卡）", color="#2ca02c")
    for bar, r in zip(b3, summary_df.itertuples()):
        h = bar.get_height()
        if h > 0:
            tag = "" if r.coloc_sla_met else "*"
            ax.annotate(f"{h:.1f}{tag}", (bar.get_x() + bar.get_width() / 2, h), ha="center", va="bottom", fontsize=8.5)
    for bar, r in zip(b4, summary_df.itertuples()):
        h = bar.get_height()
        if h > 0:
            ax.annotate(
                f"{h:.1f}\n({r.best_pd_ratio})",
                (bar.get_x() + bar.get_width() / 2, h),
                ha="center",
                va="bottom",
                fontsize=8.2,
                color="#145a14",
            )
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=7.8, rotation=12, ha="right")
    ax.set_ylabel("单卡输出吞吐 (tok/s/card)")
    ax.set_title("单卡归一化合规产出：混部 vs PD 分离推算（* 表示未完全满足 SLA）")
    ax.legend(fontsize=8.5)

    fig.suptitle("图 3 · SLA 合规最大产出（Goodput）横向与架构收益对比", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_dir / "03_sla_goodput_comparison.png")
    plt.close(fig)


def plot_04_pd_projection(
    summary_df: pd.DataFrame,
    sizing_df: pd.DataFrame,
    out_dir: Path,
    output_len: int = 1024,
) -> None:
    """图 4：PD 分离能力拆解（左）与 xP:yD 配比单卡有效产出曲线（右）。"""
    if summary_df.empty or sizing_df.empty:
        return

    fig, axes = plt.subplots(1, 2, figsize=(14.2, 5.6))

    # 左图：单实例 req/s 拆解（Pure-P vs 80K Pure-D vs Colocated）
    ax = axes[0]
    labels = [f"{r.hardware}\n[{r.track}]" for r in summary_df.itertuples()]
    x = np.arange(len(labels))
    w = 0.25
    rp_vals = summary_df["pure_p_req_s"].fillna(0.0).to_numpy()
    rd_vals = summary_df["pure_d_req_s"].fillna(0.0).to_numpy()
    rc_vals = (summary_df["coloc_out_tps"].fillna(0.0) / float(output_len)).to_numpy()

    for offset, vals, name, col in [
        (-w, rp_vals, "纯 P 上限 R_P (TTFT<10s)", "#1f77b4"),
        (0.0, rd_vals, "80K 纯 D 上限 R_D (TPOT<30ms)", "#2ca02c"),
        (w, rc_vals, "混部实测 R_coloc", "#ff7f0e"),
    ]:
        bars = ax.bar(x + offset, vals, width=w, label=name, color=col)
        for bar in bars:
            h = bar.get_height()
            if h > 0:
                ax.annotate(f"{h:.2f}", (bar.get_x() + bar.get_width() / 2, h), ha="center", va="bottom", fontsize=7.8)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=7.8, rotation=12, ha="right")
    ax.set_ylabel("合规请求吞吐 (req/s，按 1K 输出折算)")
    ax.set_title("单实例 P 能力 vs D 能力 vs 混部拆解（一眼看清瓶颈）")
    ax.legend(fontsize=8)

    # 右图：各硬件主轨道不同 xP:yD 配比下的单卡产出
    ax = axes[1]
    ratios_order = [f"{a}P{b}D" for a, b in CANDIDATE_PD_RATIOS]
    # 每个硬件优先挑 speed_bench，若无则挑首个 track
    picked = []
    for hw, grp in sizing_df.groupby("hardware"):
        tracks = grp["track"].unique().tolist()
        t = "speed_bench" if "speed_bench" in tracks else tracks[0]
        picked.append((hw, t, grp[grp["track"] == t]))

    colors = _color_map([f"{hw} [{t}]" for hw, t, _ in picked])
    for hw, t, grp in picked:
        lbl = f"{hw} [{t}]"
        c = colors[lbl]
        grp = grp.set_index("ratio").reindex(ratios_order).dropna(subset=["per_card_out_tps_cons"])
        xi = np.arange(len(grp))
        ax.plot(xi, grp["per_card_out_tps_cons"], color=c, marker="o", linewidth=2.0, label=f"{lbl} PD 推算 (η=0.85~0.90)")
        ax.fill_between(xi, grp["per_card_out_tps_cons"], grp["per_card_out_tps_opt"], color=c, alpha=0.14)
        # 标出该硬件混部基线水平参考线
        srow = summary_df[(summary_df["hardware"] == hw) & (summary_df["track"] == t)]
        if not srow.empty and math.isfinite(srow["coloc_per_card_tps"].iloc[0]):
            base = float(srow["coloc_per_card_tps"].iloc[0])
            ax.axhline(base, color=c, linestyle=":", linewidth=1.4, label=f"{lbl} 混部基线 ({base:.1f})")

    ax.set_xticks(np.arange(len(ratios_order)))
    ax.set_xticklabels(ratios_order, rotation=30, fontsize=8.5)
    ax.set_xlabel("PD 分离集群配比 (xP yD)")
    ax.set_ylabel("单卡有效输出吞吐 (tok/s/card)")
    ax.set_title("不同 xP:yD 配比下的单卡有效产出推算")
    ax.legend(fontsize=7.8, loc="best")

    fig.suptitle("图 4 · PD 分离瓶颈分析与 xP:yD 集群配比测算", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_dir / "04_pd_disagg_projection.png")
    plt.close(fig)


def plot_05_tail_and_itl(df: pd.DataFrame, out_dir: Path, ttft_sla_ms: float, tpot_sla_ms: float) -> None:
    """图 5：在各硬件混部最高合规并发点，对比 TTFT 与 TPOT/ITL 的 Mean/P50/P95/P99 长尾风险。"""
    coloc = df[df["mode"] == "colocated"]
    if coloc.empty:
        return

    picks = []
    for lbl, grp in coloc.groupby("series_label"):
        ok = grp[grp["sla_pass"]]
        row = ok.loc[ok["out_throughput"].idxmax()] if not ok.empty else grp.loc[grp["concurrency"].idxmin()]
        picks.append(row)
    pdf = pd.DataFrame(picks)

    fig, axes = plt.subplots(1, 2, figsize=(14, 5.4))
    x = np.arange(len(pdf))
    xlabels = [f"{r.hardware}\n[{r.track}] c={int(r.concurrency)}" for r in pdf.itertuples()]

    # 左图：TTFT 分位
    ax = axes[0]
    w = 0.2
    for idx, (col, name, c) in enumerate([
        ("mean_ttft_ms", "Mean", "#1f77b4"),
        ("p50_ttft_ms", "P50", "#2ca02c"),
        ("p95_ttft_ms", "P95", "#ff7f0e"),
        ("p99_ttft_ms", "P99", "#d62728"),
    ]):
        vals = pdf[col].fillna(0.0).to_numpy() / 1000.0
        ax.bar(x + (idx - 1.5) * w, vals, width=w, label=name, color=c)
    ax.axhline(ttft_sla_ms / 1000.0, color="#d62728", linestyle="--", linewidth=1.4, label=f"SLA={ttft_sla_ms/1000:.0f}s")
    ax.set_xticks(x)
    ax.set_xticklabels(xlabels, fontsize=8)
    ax.set_ylabel("TTFT (s)")
    ax.set_title("合规峰值并发下的 TTFT 分位分布")
    ax.legend(fontsize=8)

    # 右图：TPOT vs ITL（揭示投机解码脉冲帧间隔）
    ax = axes[1]
    w = 0.18
    for idx, (col, name, c) in enumerate([
        ("mean_tpot_ms", "TPOT Mean", "#1f77b4"),
        ("p95_tpot_ms", "TPOT P95", "#6baed6"),
        ("mean_itl_ms", "ITL Mean (投机步间隔)", "#ff7f0e"),
        ("p99_itl_ms", "ITL P99 (长尾抖动)", "#d62728"),
    ]):
        vals = pdf[col].fillna(0.0).to_numpy()
        ax.bar(x + (idx - 1.5) * w, vals, width=w, label=name, color=c)
    ax.axhline(tpot_sla_ms, color="#1f77b4", linestyle="--", linewidth=1.4, label=f"TPOT SLA={tpot_sla_ms:.0f}ms")
    ax.set_xticks(x)
    ax.set_xticklabels(xlabels, fontsize=8)
    ax.set_ylabel("延迟 (ms)")
    ax.set_title("TPOT vs ITL 对比（DSpark 投机每步批量出词导致 ITL > TPOT）")
    ax.legend(fontsize=8)

    fig.suptitle("图 5 · 延迟长尾分位与 DSpark 投机 ITL 风险审计", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_dir / "05_latency_tail_and_itl.png")
    plt.close(fig)


def plot_06_mtp_and_cache(df: pd.DataFrame, out_dir: Path) -> None:
    """图 6：投机接受长度与服务端实测前缀缓存命中率健康度审计。"""
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.4))
    colors = _color_map(df["series_label"].tolist())

    # 左图：DSpark Mean Acceptance Length vs Concurrency
    ax = axes[0]
    sub_acc = df[df["mode"].isin(["colocated", "pure-d"]) & df["accept_len"].notna()]
    ax.axhline(3.25, color="#555555", linestyle=":", linewidth=1.4, label="910B 现网实测参考线 (3.25)")
    for (lbl, mode), grp in sub_acc.groupby(["series_label", "mode"]):
        grp = grp.sort_values("concurrency")
        c = colors[lbl]
        ls = "-" if mode == "colocated" else "--"
        mode_cn = "混部" if mode == "colocated" else "纯D"
        ax.plot(grp["concurrency"], grp["accept_len"], color=c, linestyle=ls, marker="o", linewidth=1.9, label=f"{lbl} ({mode_cn})")
    ax.set_xlabel("并发会话数 (Concurrency)")
    ax.set_ylabel("平均投机接受长度 (Mean Acceptance Length)")
    ax.set_title("双轨投机接受长度对照（校验随机语料 vs SPEED-Bench 偏差）")
    ax.set_ylim(bottom=1.0)
    ax.legend(fontsize=7.8, loc="best")

    # 右图：Prefix Cache 实测命中率 (%)
    ax = axes[1]
    sub_hit = df[(df["mode"] != "cold-p") & df["srv_cache_hit_rate"].notna()]
    ax.axhline(90.0, color="#2ca02c", linestyle="--", linewidth=1.5, label="目标命中率 90%")
    ax.axhline(80.0, color="#d62728", linestyle=":", linewidth=1.5, label="KV 淘汰预警线 80%")
    for (lbl, mode), grp in sub_hit.groupby(["series_label", "mode"]):
        grp = grp.sort_values("concurrency")
        c = colors[lbl]
        ls = "-" if mode == "colocated" else "--"
        ax.plot(grp["concurrency"], grp["srv_cache_hit_rate"] * 100.0, color=c, linestyle=ls, marker="^", linewidth=1.8, label=f"{lbl} ({mode})")
    ax.set_xlabel("并发会话数 (Concurrency)")
    ax.set_ylabel("服务端实测前缀缓存命中率 (%)")
    ax.set_title("Prefix Cache 实际命中率审计（掉下 80% 说明撞上 KV 容量墙）")
    ax.set_ylim(0, 105)
    ax.legend(fontsize=7.8, loc="best")

    fig.suptitle("图 6 · 投机解码接受率与前缀缓存命中率健康度审计", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(out_dir / "06_mtp_and_cache_health.png")
    plt.close(fig)


def write_markdown_summary(
    df: pd.DataFrame,
    summary_df: pd.DataFrame,
    sizing_df: pd.DataFrame,
    out_dir: Path,
    args: argparse.Namespace,
) -> None:
    lines = [
        "# DeepSeek-V4.1-Flash 压测与 PD 分离推算结果汇总",
        "",
        f"- **SLA 口径**：`{args.sla_stat.upper()} TTFT <= {args.ttft_sla_ms:.0f} ms` 且 `{args.sla_stat.upper()} TPOT <= {args.tpot_sla_ms:.0f} ms`",
        f"- **PD 工程效率系数**：保守 `η = {args.pd_efficiency:.2f}` / 乐观 `η = {args.pd_efficiency_opt:.2f}`（按输出长度 `{args.output_len}` tokens 折算）",
        "",
        "## 1. 硬件 SLA 合规最大产出与 PD 分离推算总表",
        "",
        "| 硬件平台 | 轨道 | 卡数 | 纯 P 上限 R_P (req/s) | 80K 纯 D 上限 (tok/s) | 混部实测 (tok/s) | 混部单卡 (tok/s/卡) | 理论 P:D 比 | 推荐配比 | PD 单卡推算 (η=0.85~0.90) | PD 相对混部增益 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|",
    ]
    for r in summary_df.itertuples():
        def fmt(v, d=1):
            return "-" if not math.isfinite(v) else f"{v:.{d}f}"
        p_flag = "" if r.pure_p_sla_met else " (未达标)"
        d_flag = "" if r.pure_d_sla_met else " (未达标)"
        c_flag = "" if r.coloc_sla_met else " (未达标)"
        pd_range = (
            f"{r.pd_per_card_tps_cons:.1f} ~ {r.pd_per_card_tps_opt:.1f}"
            if math.isfinite(r.pd_per_card_tps_cons)
            else "-"
        )
        gain_s = f"{r.pd_gain_vs_coloc_cons:.2f}x" if math.isfinite(r.pd_gain_vs_coloc_cons) else "-"
        lines.append(
            f"| {r.hardware} | {r.track} | {r.num_cards} | {fmt(r.pure_p_req_s, 2)}{p_flag} | "
            f"{fmt(r.pure_d_out_tps, 1)}{d_flag} | {fmt(r.coloc_out_tps, 1)}{c_flag} | "
            f"{fmt(r.coloc_per_card_tps, 1)} | {fmt(r.ideal_p_to_d_ratio, 2)} | **{r.best_pd_ratio}** | "
            f"{pd_range} | {gain_s} |"
        )

    audit_alerts: list[str] = []
    has_avg_out = "avg_output_tokens" in df.columns
    has_avg_retok = "avg_output_tokens_retokenized" in df.columns
    has_kv_max = "srv_kv_usage_max" in df.columns
    if "bench_client" in df.columns:
        clients = sorted({str(c) for c in df["bench_client"].dropna().tolist() if str(c).strip()})
        if len(clients) > 1:
            audit_alerts.append(
                f"- ℹ️ **跨压测客户端对比提示**：本次报告合并了多个压测客户端结果（`{', '.join(clients)}`）；"
                "两者已通过统一数据集与同构公式拉齐 `TTFT / TPOT / Throughput / Goodput`，建议在同机抽测 1 个锚点确认客户端偏差 `< 2%`。"
            )
    if "itl_mode" in df.columns and (df["itl_mode"] == "retokenized_per_token").any():
        retok_hws = sorted(df.loc[df["itl_mode"] == "retokenized_per_token", "hardware"].unique().tolist())
        audit_alerts.append(
            f"- ℹ️ **ITL 口径说明**：`{', '.join(retok_hws)}` 使用了 `sglang-oai-chat` 后端且开启了投机解码，"
            "`sglang 0.5.19` 会按 chunk token 数摊平 ITL（`ITL ≈ TPOT`），与 `vllm bench`/`vllm-chat` 的原始帧间隔 ITL 口径不同；"
            "跨硬件对比请以 `TPOT` 为主，或改用 `--backend vllm-chat` 保持 ITL 原始帧口径一致。"
        )
    for r in df.itertuples():
        tag = f"`{r.hardware} / {r.track} / {r.mode} / c={int(r.concurrency)}`"
        if int(r.failed) > 0:
            audit_alerts.append(
                f"- ⚠️ **请求失败**：{tag} 存在 `failed={int(r.failed)}`（completed={int(r.completed)}），该点位已标记为不达标。"
            )
        if has_avg_out and r.mode in ("pure-d", "colocated") and args.output_len > 0:
            avg_o = _to_float(getattr(r, "avg_output_tokens", math.nan))
            if math.isfinite(avg_o):
                rel_err = abs(avg_o - args.output_len) / float(args.output_len)
                if rel_err > 0.05:
                    audit_alerts.append(
                        f"- ⚠️ **输出长度偏离（疑似忽略 ignore_eos）**：{tag} 实测平均输出 `{avg_o:.1f}` tokens"
                        f"（目标 `{args.output_len}`，偏差 `{rel_err * 100:.1f}%`），跨硬件对比前请核查服务端是否尊重 `ignore_eos`。"
                    )
        if has_avg_retok and r.mode in ("pure-d", "colocated") and args.output_len > 0:
            avg_rt = _to_float(getattr(r, "avg_output_tokens_retokenized", math.nan))
            if math.isfinite(avg_rt):
                rel_rt = abs(avg_rt - args.output_len) / float(args.output_len)
                if rel_rt > 0.05:
                    audit_alerts.append(
                        f"- ⚠️ **Retokenized 输出长度偏离**：{tag} 实测 retokenized 均长 `{avg_rt:.1f}` tokens"
                        f"（目标 `{args.output_len}`，偏差 `{rel_rt * 100:.1f}%`），可能缺失流式 `usage` 或发生提前截断。"
                    )
        if r.mode != "cold-p":
            hit = _to_float(getattr(r, "srv_cache_hit_rate", math.nan))
            if math.isfinite(hit) and hit < 0.80:
                kv_note = ""
                if has_kv_max:
                    kv_v = _to_float(getattr(r, "srv_kv_usage_max", math.nan))
                    if math.isfinite(kv_v):
                        kv_note = f"，运行峰值 KV 占用 `{kv_v * 100:.1f}%`"
                audit_alerts.append(
                    f"- ⚠️ **缓存命中率跌破 80%**：{tag} 服务端实测命中率 `{hit * 100:.1f}%`{kv_note}，"
                    "可能已触发 KV Cache LRU 淘汰或 DP 预热失衡。"
                )

    lines += [
        "",
        "## 2. 数据质量与缓存审计告警",
        "",
    ]
    if audit_alerts:
        lines.extend(audit_alerts)
    else:
        lines.append("- ✅ 所有点位均通过缓存命中率（>= 80%）、输出长度（偏差 <= 5%）与零失败请求审计。")

    lines += [
        "",
        "## 3. 生成图表清单",
        "",
        "1. `01_pareto_frontier.png` —— 单卡归一化 & 整套部署帕累托前沿曲线",
        "2. `02_concurrency_sweep.png` —— TTFT / TPOT 并发扫描与 SLA 拐点图",
        "3. `03_sla_goodput_comparison.png` —— SLA 合规最大吞吐对比柱状图（含混部 vs PD 推算）",
        "4. `04_pd_disagg_projection.png` —— 单实例 P/D 瓶颈拆解与 `xP:yD` 配比收益曲线",
        "5. `05_latency_tail_and_itl.png` —— Mean/P50/P95/P99 长尾分布与 DSpark ITL 对比",
        "6. `06_mtp_and_cache_health.png` —— 双轨投机接受长度与服务端前缀缓存命中率审计",
        "",
        "完整配比测算明细见 `pd_sizing_table.csv`。",
    ]
    (out_dir / "report_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def generate_demo_dataframe() -> pd.DataFrame:
    """生成用于校验绘图流程的仿真演示数据（非实测结果，仅 --demo 使用）。"""
    rows = []
    # 仿真 910B 双机 16 卡（参考历史 1->1024 与 8k->1 实测趋势，叠加 80K KV 开销）
    for track, acc_bias in [("speed_bench", 3.22), ("prefix_rep_paired", 3.55)]:
        for c, ttft, tpot, hit in [
            (1, 2100, 26.5, 0.90),
            (2, 2600, 29.2, 0.90),
            (4, 3800, 33.4, 0.90),
            (8, 6900, 39.8, 0.89),
            (16, 13800, 48.5, 0.84),
        ]:
            tpot_adj = tpot * (3.22 / acc_bias)
            out_tps = c * (1000.0 / tpot_adj) * 0.92
            rows.append(dict(
                hardware="Ascend-910B-2x8 (DEMO)", num_cards=16, num_nodes=2, precision="W8A8", engine="vllm-ascend-0.32",
                track=track, mode="colocated", concurrency=c, completed=c * 3, failed=0, duration_s=100.0, avg_output_tokens=1024.0,
                req_throughput=out_tps / 1024.0, req_goodput=out_tps / 1024.0, out_throughput=out_tps,
                total_throughput=out_tps * 80, mean_ttft_ms=ttft, p50_ttft_ms=ttft * 0.96, p95_ttft_ms=ttft * 1.32,
                p99_ttft_ms=ttft * 1.48, mean_tpot_ms=tpot_adj, p50_tpot_ms=tpot_adj * 0.97, p95_tpot_ms=tpot_adj * 1.25,
                p99_tpot_ms=tpot_adj * 1.38, mean_itl_ms=tpot_adj * acc_bias, p50_itl_ms=tpot_adj * acc_bias * 0.92,
                p95_itl_ms=tpot_adj * acc_bias * 2.2, p99_itl_ms=tpot_adj * acc_bias * 4.5,
                accept_len=acc_bias, accept_rate_pct=(acc_bias - 1) / 5 * 100, srv_cache_hit_rate=hit, srv_kv_usage_max=min(0.95, c * 0.05),
                peak_waiting_requests=0.0,
            ))
        for c, ttft, req_s, hit in [(4, 2900, 1.35, 0.90), (8, 5200, 1.52, 0.90), (16, 9400, 1.68, 0.87), (24, 15200, 1.62, 0.72)]:
            rows.append(dict(
                hardware="Ascend-910B-2x8 (DEMO)", num_cards=16, num_nodes=2, precision="W8A8", engine="vllm-ascend-0.32",
                track=track, mode="pure-p", concurrency=c, completed=c * 3, failed=0, duration_s=40.0, avg_output_tokens=1.0,
                req_throughput=req_s, req_goodput=req_s, out_throughput=req_s, total_throughput=req_s * 80000,
                mean_ttft_ms=ttft, p50_ttft_ms=ttft * 0.95, p95_ttft_ms=ttft * 1.25, p99_ttft_ms=ttft * 1.38,
                mean_tpot_ms=0.0, p50_tpot_ms=0.0, p95_tpot_ms=0.0, p99_tpot_ms=0.0,
                mean_itl_ms=0.3, p50_itl_ms=0.3, p95_itl_ms=0.5, p99_itl_ms=0.8,
                accept_len=math.nan, accept_rate_pct=math.nan, srv_cache_hit_rate=hit, srv_kv_usage_max=min(0.96, c * 0.045),
                peak_waiting_requests=float(max(0, c - 16)),
            ))
        for c, tpot, hit in [(1, 24.0, 0.99), (2, 26.2, 0.99), (4, 29.5, 0.99), (8, 34.0, 0.98), (16, 40.5, 0.94)]:
            tpot_adj = tpot * (3.22 / acc_bias)
            out_tps = c * (1000.0 / tpot_adj) * 0.96
            rows.append(dict(
                hardware="Ascend-910B-2x8 (DEMO)", num_cards=16, num_nodes=2, precision="W8A8", engine="vllm-ascend-0.32",
                track=track, mode="pure-d", concurrency=c, completed=c * 2, failed=0, duration_s=80.0, avg_output_tokens=1024.0,
                req_throughput=out_tps / 1024.0, req_goodput=out_tps / 1024.0, out_throughput=out_tps,
                total_throughput=out_tps, mean_ttft_ms=420, p50_ttft_ms=400, p95_ttft_ms=580, p99_ttft_ms=700,
                mean_tpot_ms=tpot_adj, p50_tpot_ms=tpot_adj * 0.98, p95_tpot_ms=tpot_adj * 1.15, p99_tpot_ms=tpot_adj * 1.25,
                mean_itl_ms=tpot_adj * acc_bias, p50_itl_ms=tpot_adj * acc_bias * 0.94,
                p95_itl_ms=tpot_adj * acc_bias * 1.7, p99_itl_ms=tpot_adj * acc_bias * 2.5,
                accept_len=acc_bias, accept_rate_pct=(acc_bias - 1) / 5 * 100, srv_cache_hit_rate=hit, srv_kv_usage_max=min(0.95, c * 0.05),
                peak_waiting_requests=0.0,
            ))

    # 仿真 燧原 L600 单机 8 卡（144GB HBM3 / 3.6 TB/s / FP8 预期趋势，仅用于演示图表排版）
    for track, acc_bias in [("speed_bench", 3.20), ("prefix_rep_paired", 3.50)]:
        for c, ttft, tpot, hit in [
            (1, 1100, 14.5, 0.90),
            (4, 1950, 18.2, 0.90),
            (8, 3400, 22.8, 0.90),
            (16, 6500, 28.4, 0.90),
            (24, 9800, 33.5, 0.89),
            (32, 14500, 39.0, 0.88),
        ]:
            tpot_adj = tpot * (3.20 / acc_bias)
            out_tps = c * (1000.0 / tpot_adj) * 0.93
            rows.append(dict(
                hardware="Enflame-L600-1x8 (DEMO)", num_cards=8, num_nodes=1, precision="FP8", engine="vllm-l600",
                track=track, mode="colocated", concurrency=c, completed=c * 3, failed=0, duration_s=90.0, avg_output_tokens=1024.0,
                req_throughput=out_tps / 1024.0, req_goodput=out_tps / 1024.0, out_throughput=out_tps,
                total_throughput=out_tps * 80, mean_ttft_ms=ttft, p50_ttft_ms=ttft * 0.96, p95_ttft_ms=ttft * 1.28,
                p99_ttft_ms=ttft * 1.42, mean_tpot_ms=tpot_adj, p50_tpot_ms=tpot_adj * 0.97, p95_tpot_ms=tpot_adj * 1.22,
                p99_tpot_ms=tpot_adj * 1.35, mean_itl_ms=tpot_adj * acc_bias, p50_itl_ms=tpot_adj * acc_bias * 0.92,
                p95_itl_ms=tpot_adj * acc_bias * 2.0, p99_itl_ms=tpot_adj * acc_bias * 3.8,
                accept_len=acc_bias, accept_rate_pct=(acc_bias - 1) / 5 * 100, srv_cache_hit_rate=hit, srv_kv_usage_max=min(0.85, c * 0.022),
                peak_waiting_requests=0.0,
            ))
        for c, ttft, req_s, hit in [(4, 1400, 2.75, 0.90), (8, 2500, 3.15, 0.90), (16, 4700, 3.35, 0.90), (24, 7100, 3.38, 0.90), (32, 9600, 3.32, 0.89)]:
            rows.append(dict(
                hardware="Enflame-L600-1x8 (DEMO)", num_cards=8, num_nodes=1, precision="FP8", engine="vllm-l600",
                track=track, mode="pure-p", concurrency=c, completed=c * 3, failed=0, duration_s=30.0, avg_output_tokens=1.0,
                req_throughput=req_s, req_goodput=req_s, out_throughput=req_s, total_throughput=req_s * 80000,
                mean_ttft_ms=ttft, p50_ttft_ms=ttft * 0.95, p95_ttft_ms=ttft * 1.22, p99_ttft_ms=ttft * 1.34,
                mean_tpot_ms=0.0, p50_tpot_ms=0.0, p95_tpot_ms=0.0, p99_tpot_ms=0.0,
                mean_itl_ms=0.25, p50_itl_ms=0.25, p95_itl_ms=0.4, p99_itl_ms=0.6,
                accept_len=math.nan, accept_rate_pct=math.nan, srv_cache_hit_rate=hit, srv_kv_usage_max=min(0.82, c * 0.02),
                peak_waiting_requests=0.0,
            ))
        for c, tpot, hit in [(4, 16.5, 0.99), (8, 19.6, 0.99), (16, 23.8, 0.99), (24, 27.9, 0.99), (32, 32.2, 0.98)]:
            tpot_adj = tpot * (3.20 / acc_bias)
            out_tps = c * (1000.0 / tpot_adj) * 0.96
            rows.append(dict(
                hardware="Enflame-L600-1x8 (DEMO)", num_cards=8, num_nodes=1, precision="FP8", engine="vllm-l600",
                track=track, mode="pure-d", concurrency=c, completed=c * 2, failed=0, duration_s=60.0, avg_output_tokens=1024.0,
                req_throughput=out_tps / 1024.0, req_goodput=out_tps / 1024.0, out_throughput=out_tps,
                total_throughput=out_tps, mean_ttft_ms=260, p50_ttft_ms=250, p95_ttft_ms=340, p99_ttft_ms=410,
                mean_tpot_ms=tpot_adj, p50_tpot_ms=tpot_adj * 0.98, p95_tpot_ms=tpot_adj * 1.14, p99_tpot_ms=tpot_adj * 1.24,
                mean_itl_ms=tpot_adj * acc_bias, p50_itl_ms=tpot_adj * acc_bias * 0.94,
                p95_itl_ms=tpot_adj * acc_bias * 1.6, p99_itl_ms=tpot_adj * acc_bias * 2.3,
                accept_len=acc_bias, accept_rate_pct=(acc_bias - 1) / 5 * 100, srv_cache_hit_rate=hit, srv_kv_usage_max=min(0.85, c * 0.022),
                peak_waiting_requests=0.0,
            ))

    return pd.DataFrame(rows)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="汇总 910B vs L600 压测数据、推算 PD 分离配比并生成 6 张标准对比图")
    p.add_argument("--inputs", nargs="*", default=[], help="压测结果目录或 summary.csv 路径列表")
    p.add_argument("--out-dir", required=True, help="图表与汇总报告输出目录")
    p.add_argument("--ttft-sla-ms", type=float, default=10000.0)
    p.add_argument("--tpot-sla-ms", type=float, default=30.0)
    p.add_argument("--sla-stat", choices=["mean", "p50", "p95", "p99"], default="mean")
    p.add_argument("--output-len", type=int, default=1024, help="PD 配比折算使用的每请求输出 token 数")
    p.add_argument("--pd-efficiency", type=float, default=0.85, help="PD 分离保守工程效率系数 η")
    p.add_argument("--pd-efficiency-opt", type=float, default=0.90, help="PD 分离乐观工程效率系数 η")
    p.add_argument("--demo", action="store_true", help="使用仿真样例数据测试出图与报告流程")
    args = p.parse_args(argv)

    if not args.demo and not args.inputs:
        p.error("请提供 --inputs <结果目录/CSV>... 或指定 --demo 预览出图效果。")

    font_used = configure_matplotlib_fonts()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_df = generate_demo_dataframe() if args.demo else load_records(args.inputs)
    df = enrich_dataframe(
        raw_df,
        ttft_sla_ms=args.ttft_sla_ms,
        tpot_sla_ms=args.tpot_sla_ms,
        sla_stat=args.sla_stat,
    )
    summary_df, sizing_df = compute_pd_projections(
        df,
        output_len=args.output_len,
        eta_cons=args.pd_efficiency,
        eta_opt=args.pd_efficiency_opt,
    )

    df.to_csv(out_dir / "merged_results.csv", index=False)
    summary_df.to_csv(out_dir / "hardware_summary.csv", index=False)
    if not sizing_df.empty:
        sizing_df.to_csv(out_dir / "pd_sizing_table.csv", index=False)

    plot_01_pareto(df, out_dir, args.tpot_sla_ms)
    plot_02_concurrency_sweep(df, out_dir, args.ttft_sla_ms, args.tpot_sla_ms, args.sla_stat)
    plot_03_sla_goodput(summary_df, out_dir)
    plot_04_pd_projection(summary_df, sizing_df, out_dir, args.output_len)
    plot_05_tail_and_itl(df, out_dir, args.ttft_sla_ms, args.tpot_sla_ms)
    plot_06_mtp_and_cache(df, out_dir)
    write_markdown_summary(df, summary_df, sizing_df, out_dir, args)

    print(f"[plot] 使用字体：{font_used}")
    print(f"[plot] 已生成图表与报告到：{out_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
