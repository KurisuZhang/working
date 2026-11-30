#!/usr/bin/env python3
"""FILE: analyze-iterations.py —— 从引擎日志算出"每步耗时 / 每步 token / 投机接受长度"

用途：压测后判断 decode 是"每步变慢"还是"接受长度变低"。
      两者都会让 TPOT 变大，但优化方向相反：
        * 步耗时高  → 查通信/Engram/调度等每步固定开销
        * 接受长度低 → 查 DSpark draft（权重、SPEC_NUM_TOKENS、镜像版本）

用法：
  python3 analyze-iterations.py /data/dsv41/logs/serve-node0/current.log
  python3 analyze-iterations.py <log> --last 3000 --spec-last 20
"""

from __future__ import annotations

import argparse
import re
import statistics
import sys

ITER_RE = re.compile(
    r"Iteration\((\d+)\):\s*"
    r"(\d+) context requests,\s*(\d+) context tokens,\s*"
    r"(\d+) generation requests,\s*(\d+) generation tokens,\s*"
    r"iteration elapsed time:\s*([0-9.]+) ms"
)
SPEC_RE = re.compile(
    r"Mean acceptance length:\s*([0-9.]+).*?Avg Draft acceptance rate:\s*([0-9.]+)%"
)


def percentile(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q / 100.0
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def parse(path, last, spec_last):
    steps = []
    accept_lengths = []
    accept_rates = []
    with open(path, "r", errors="replace") as handle:
        for line in handle:
            match = ITER_RE.search(line)
            if match:
                steps.append(
                    (
                        int(match.group(2)),  # context requests
                        int(match.group(3)),  # context tokens
                        int(match.group(4)),  # generation requests
                        int(match.group(5)),  # generation tokens
                        float(match.group(6)),  # elapsed ms
                    )
                )
                continue
            match = SPEC_RE.search(line)
            if match:
                accept_lengths.append(float(match.group(1)))
                accept_rates.append(float(match.group(2)))
    if last > 0:
        steps = steps[-last:]
    if spec_last > 0:
        accept_lengths = accept_lengths[-spec_last:]
        accept_rates = accept_rates[-spec_last:]
    return steps, accept_lengths, accept_rates


def report(path, last, spec_last):
    try:
        steps, lengths, rates = parse(path, last, spec_last)
    except OSError as exc:
        print(f"[FAIL] 读不到日志: {exc}", file=sys.stderr)
        return 1

    import os
    import time

    real = os.path.realpath(path)
    try:
        stat = os.stat(real)
        print(f"日志: {path} -> {real}")
        print(f"大小: {stat.st_size/1e6:.1f} MB，最后写入: {time.strftime('%F %T', time.localtime(stat.st_mtime))}")
    except OSError:
        print(f"日志: {path}")
    print(f"迭代样本: {len(steps)}")

    if not steps:
        print("[WARN] 没有 Iteration(...) 行：确认启动参数含 --enable-logging-iteration-details；"
              "若引擎还没 ready（DP 组不完整/权重仍在加载），也不会有迭代行。")
        print("       再看一眼 current.log 指向的文件是否刚刚写过（上面的大小/时间）。")
        return 2

    ms = [row[4] for row in steps]
    gen_tokens = [row[3] for row in steps]
    ctx_tokens = [row[1] for row in steps]   # (ctx_reqs, ctx_tokens, gen_reqs, gen_tokens, ms)
    gen_reqs = [row[2] for row in steps]

    mean_ms = statistics.mean(ms)
    mean_gen = statistics.mean(gen_tokens)
    mean_ctx = statistics.mean(ctx_tokens)
    print(f"步耗时 ms: mean={mean_ms:.2f} p50={percentile(ms,50):.2f} "
          f"p95={percentile(ms,95):.2f} p99={percentile(ms,99):.2f} max={max(ms):.2f}")
    print(f"每步生成 token: mean={mean_gen:.2f} max={max(gen_tokens)}")
    print(f"每步上下文 token: mean={mean_ctx:.1f} max={max(ctx_tokens)}")
    if mean_gen > 0 and mean_ms > 0:
        print(f"推导: 每输出 token≈{mean_ms/mean_gen:.2f} ms，"
              f"稳态吞吐≈{mean_gen/mean_ms*1000:.1f} tok/s（单步口径，不含排队）")

    if lengths:
        print(f"投机: Mean acceptance length={statistics.mean(lengths):.2f}，"
              f"Avg Draft acceptance rate={statistics.mean(rates):.1f}%"
              f"（最近 {len(lengths)} 条）")
    else:
        print("投机: 日志里没有 SpecDecoding metrics（DSpark 未生效或没有解码流量）")

    print("\n怎么读：")
    print("  1) 先比不同配置的『步耗时』：它变大 = 每步固定开销（通信/Engram/调度/图）上升。")
    print("  2) 再比『Mean acceptance length』：它变小 = 投机收益下降，TPOT 会被动变大。")
    print("  3) 吞吐 ≈ 每步生成 token ÷ 步耗时；两项分别对应上面两条优化路径。")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="统计 decode 每步耗时与投机接受长度")
    parser.add_argument("logfile", help="引擎日志（建议传 current.log）")
    parser.add_argument("--last", type=int, default=5000, help="只统计最后 N 条迭代（默认 5000，0=全部）")
    parser.add_argument("--spec-last", type=int, default=20, help="只平均最后 N 条投机统计（默认 20）")
    args = parser.parse_args(argv)
    return report(args.logfile, args.last, args.spec_last)


if __name__ == "__main__":
    raise SystemExit(main())
