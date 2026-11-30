#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 vllm bench serve 的原始结果目录，转换成《模型准出标准 V6.0》§2 的判定视图。

输入：perf_matrix.sh 产出的 perf-raw-*/ 目录（内含 P-00x/P-00x_cN.json）
输出：<raw>/results/perf_results.json  —— 可直接喂给 model-test-report 的 build_report.py

判定口径（来自 模型准出标准V6.0.xlsx『1 文本模型』§2）：
  TTFT<5s/3s/7.5s/25s/15s、TPOT<50ms、成功率≥90%、并发 1..256、每档 请求数=并发×4
  场景5/7 只记录 TTFT 不设阈值；性能类判定为「达标/不达标」
注意：标准未规定用 mean 还是分位数，默认取 p95（更贴近线上体验），可用 --stat 切换。
"""
import argparse
import json
import os
import sys

# 编号: (名称, 输入, 输出, TTFT上限ms, TPOT上限ms, 成功率下限%, 优先级)
SPEC = {
    "P-001": ("场景1-内容创作 512入/8192出", 512, 8192, 5000, 50, 90, "L0"),
    "P-002": ("场景2-对话 4096入/1024出", 4096, 1024, 3000, 50, 90, "L0"),
    "P-003": ("场景3-知识库 7168入/2048出", 7168, 2048, 7500, 50, 90, "L0"),
    "P-004": ("场景4-Agent/编码 40960入/200出", 40960, 200, 25000, 50, 90, "L0"),
    "P-005": ("场景5-超长文本 100K入/1024出", 100000, 1024, None, 50, 90, "L1"),
    "P-006": ("场景6-Agent/编码 40960入(90%前缀缓存)/200出", 40960, 200, 15000, 50, 90, "L0"),
    "P-007": ("场景7-超长文本 100K入(90%前缀缓存)/1024出", 100000, 1024, None, 50, 90, "L0"),
}
ORDER = ["P-001", "P-002", "P-003", "P-004", "P-005", "P-006", "P-007"]


def pick(d, stat, metric):
    """兼容不同版本的字段命名：mean_ttft_ms / median_ttft_ms / p95_ttft_ms ..."""
    for key in (f"{stat}_{metric}_ms", f"mean_{metric}_ms"):
        if isinstance(d.get(key), (int, float)):
            return float(d[key])
    return None


def load_runs(raw):
    """返回 {场景号: [(并发, 结果dict, 路径)]}"""
    runs = {}
    for sid in SPEC:
        d = os.path.join(raw, sid)
        if not os.path.isdir(d):
            continue
        items = []
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json") or fn.endswith(".detailed.json"):
                continue
            try:
                obj = json.load(open(os.path.join(d, fn), encoding="utf-8"))
            except Exception:
                continue
            conc = obj.get("max_concurrency") or obj.get("concurrency")
            if conc is None:  # 退回文件名解析 P-001_c128.json
                try:
                    conc = int(fn.rsplit("_c", 1)[1].split(".")[0])
                except Exception:
                    continue
            items.append((int(conc), obj, fn))
        if items:
            runs[sid] = sorted(items, key=lambda x: x[0])
    return runs


def summarise(sid, items, stat):
    """聚合成阶梯表 + 结论"""
    name, in_len, out_len, ttft_max, tpot_max, succ_min, pri = SPEC[sid]
    rows, worst_ok_conc, kink = [], None, None
    agg = {"completed": 0, "want": 0, "input_tokens": 0, "output_tokens": 0}
    ttfts, tpots = [], []

    for conc, d, _fn in items:
        want = int(d.get("num_prompts") or conc * 4)
        done = int(d.get("completed") or 0)
        rate = done / want * 100 if want else 0.0
        ttft = pick(d, stat, "ttft")
        tpot = pick(d, stat, "tpot")
        agg["completed"] += done
        agg["want"] += want
        agg["input_tokens"] += int(d.get("total_input_tokens") or 0)
        agg["output_tokens"] += int(d.get("total_output_tokens") or 0)
        if ttft is not None:
            ttfts.append(ttft)
        if tpot is not None:
            tpots.append(tpot)
        outp = d.get("output_throughput")
        outp = float(outp) if isinstance(outp, (int, float)) else None
        rows.append([conc, want, f"{rate:.1f}%",
                     "-" if ttft is None else f"{ttft:.0f}",
                     "-" if tpot is None else f"{tpot:.1f}",
                     "-" if outp is None else f"{outp:.0f}",
                     want - done])

        if rate >= succ_min:
            worst_ok_conc = conc if worst_ok_conc is None else max(worst_ok_conc, conc)
        elif kink is None:
            kink = conc

    overall_rate = agg["completed"] / agg["want"] * 100 if agg["want"] else 0.0
    ttft_rep = max(ttfts) if ttfts else None   # 各档里最差值
    tpot_rep = max(tpots) if tpots else None

    checks, verdict = [], True
    if ttft_max is not None:
        ok = ttft_rep is not None and ttft_rep <= ttft_max
        verdict &= ok
        checks.append(f"TTFT {stat} ≤ {ttft_max/1000:g}s : "
                      f"{'—' if ttft_rep is None else f'{ttft_rep:.0f}ms'} {'✓' if ok else '✗'}")
    else:
        checks.append(f"TTFT（本场景仅记录，不设阈值）峰值 "
                      f"{'—' if ttft_rep is None else f'{ttft_rep:.0f}ms'}")
    ok = tpot_rep is not None and tpot_rep <= tpot_max
    verdict &= ok
    checks.append(f"TPOT {stat} ≤ {tpot_max}ms : "
                  f"{'—' if tpot_rep is None else f'{tpot_rep:.1f}ms'} {'✓' if ok else '✗'}")
    ok = overall_rate >= succ_min
    verdict &= ok
    checks.append(f"成功率 ≥ {succ_min}% : {overall_rate:.1f}% "
                  f"({agg['completed']}/{agg['want']}) {'✓' if ok else '✗'}")
    if kink is not None:
        checks.append(f"并发拐点 = {kink}（该档成功率跌破 {succ_min}%，已停止上爬）")
    else:
        checks.append(f"并发爬升至 {worst_ok_conc} 全档达标，未触发拐点")

    detail = (f"判定口径：{stat}（标准未规定 mean/分位，默认 p95）\n"
              + "\n".join("  " + c for c in checks)
              + f"\n结论: {'达标' if verdict else '不达标'}")

    extra = {"label": f"{in_len} in / {out_len} out · 并发阶梯（每档 并发×4 请求）",
             "table": {"headers": ["并发", "请求数", "成功率", "TTFT(ms)", "TPOT(ms)",
                                   "输出 tok/s", "失败数"], "rows": rows}}
    return {
        "no": sid, "cat": "性能测试", "pri": pri, "name": name,
        "ok": bool(verdict), "detail": detail,
        "dur_ms": None, "http": [], "extra": extra,
    }, {"kink": kink, "max_ok_conc": worst_ok_conc, "rate": overall_rate,
        "ttft": ttft_rep, "tpot": tpot_rep, "agg": agg}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("raw", help="perf_matrix.sh 的原始输出目录")
    ap.add_argument("-o", "--out", default="", help="输出 perf_results.json 路径")
    ap.add_argument("--stat", default="p95", choices=["mean", "median", "p95", "p99"],
                    help="判定所用统计量，默认 p95")
    ap.add_argument("--endpoint", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--scope", default="文本模型")
    ap.add_argument("--title", default="大模型 token 产出性能测试报告")
    ap.add_argument("--timestamp", default="")
    a = ap.parse_args()

    runs = load_runs(a.raw)
    if not runs:
        print(f"未在 {a.raw} 找到任何结果 JSON（期望 <raw>/P-001/P-001_c1.json 结构）")
        return 1

    cases, pending, summary = [], [], {}
    for sid in ORDER:
        if sid not in runs:
            pending.append({"no": sid, "cat": "性能测试", "pri": SPEC[sid][6],
                            "name": SPEC[sid][0], "note": "本次未执行（缺少结果目录）"})
            continue
        case, s = summarise(sid, runs[sid], a.stat)
        cases.append(case)
        summary[sid] = s

    # P-008 错误率：全场景汇总
    tot_done = sum(s["agg"]["completed"] for s in summary.values())
    tot_want = sum(s["agg"]["want"] for s in summary.values())
    rate = tot_done / tot_want * 100 if tot_want else 0.0
    err_rows = []
    for sid, s in summary.items():
        err_rows.append([sid, s["agg"]["want"], s["agg"]["completed"],
                         s["agg"]["want"] - s["agg"]["completed"], f"{s['rate']:.1f}%"])
    ok8 = rate >= 90
    cases.append({
        "no": "P-008", "cat": "性能测试", "pri": "L0",
        "name": "错误率-各并发档位成功率≥90%",
        "ok": ok8,
        "detail": (f"全矩阵合计 {tot_want} 请求，成功 {tot_done}，成功率 {rate:.1f}% "
                   f"{'✓' if ok8 else '✗'}（门槛 90%）\n"
                   f"注意：5xx 数量需另行从网关访问日志核对，本表只统计失败请求总数\n"
                   f"结论: {'达标' if ok8 else '不达标'}"),
        "dur_ms": None, "http": [],
        "extra": {"label": "各场景失败请求分布", "table": {
            "headers": ["场景", "请求数", "成功", "失败", "成功率"], "rows": err_rows}},
    })

    # 缓存收益（P-006 vs P-004，P-007 vs P-005）
    if "P-004" in summary and "P-006" in summary:
        a_, b_ = summary["P-004"]["ttft"], summary["P-006"]["ttft"]
        if a_ and b_:
            print(f"缓存收益 P-006 vs P-004: TTFT {a_:.0f}ms → {b_:.0f}ms (↓{(1-b_/a_)*100:.0f}%)")
    if "P-005" in summary and "P-007" in summary:
        a_, b_ = summary["P-005"]["tpot"], summary["P-007"]["tpot"]
        if a_ and b_:
            print(f"缓存收益 P-007 vs P-005: TPOT {a_:.1f}ms → {b_:.1f}ms")

    payload = {
        "endpoint": a.endpoint or "-", "model": a.model or "-",
        "model_scope": a.scope, "title": a.title,
        "timestamp": a.timestamp or "-",
        "cases_file": "《模型准出标准V6.0》sheet『1 文本模型』§2 性能测试",
        "results": cases, "pending": pending,
    }
    out = a.out or os.path.join(a.raw, "results", "perf_results.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    npass = sum(1 for c in cases if c["ok"])
    print(f"\n已生成: {os.path.abspath(out)}  用例 {len(cases)} 条 "
          f"(达标 {npass} / 不达标 {len(cases)-npass}, 未执行 {len(pending)})")
    print("出报告: python3 model-test-report/scripts/build_report.py "
          f"-r \"{os.path.dirname(os.path.abspath(out))}\" --title \"{a.title}\"")
    return 0


if __name__ == "__main__":
    sys.exit(main())
