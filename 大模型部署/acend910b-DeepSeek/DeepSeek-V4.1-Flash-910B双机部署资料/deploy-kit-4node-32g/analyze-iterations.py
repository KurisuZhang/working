#!/usr/bin/env python3
"""FILE: analyze-iterations.py —— 从引擎日志统计“每步耗时 / 每步生成 token / 投机接受长度”

用法：
  python3 analyze-iterations.py /data/dsv41/logs/serve-node0/current.log
  python3 analyze-iterations.py <log> --last 3000 --spec-last 20
"""

from __future__ import annotations

import argparse
import os
import re
import statistics
import sys
import time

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


def parse(path: str, last: int, spec_last: int):
    steps = []
    accept_lengths = []
    accept_rates = []
    with open(path, "r", errors="replace") as handle:
        for line in handle:
            match = ITER_RE.search(line)
            if match:
                steps.append(
                    (
                        int(match.group(2)),
                        int(match.group(3)),
                        int(match.group(4)),
                        int(match.group(5)),
                        float(match.group(6)),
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


def report(path: str, last: int, spec_last: int) -> int:
    try:
        steps, lengths, rates = parse(path, last, spec_last)
    except OSError as exc:
        print(f"[FAIL] 读不到日志: {exc}", file=sys.stderr)
        return 1

    real = os.path.realpath(path)
    try:
        st = os.stat(real)
        print(f"日志: {path} -> {real}")
        print(f"大小: {st.st_size / 1e6:.1f} MB，最后写入: {time.strftime('%F %T', time.localtime(st.st_mtime))}")
    except OSError:
        print(f"日志: {path}")
    print(f"迭代样本: {len(steps)}")

    if not steps:
        print("[WARN] 未找到 Iteration(...) 行：请确认 ENABLE_ITER_LOG=1 且已有推理流量。")
        return 2

    ms = [row[4] for row in steps]
    gen_tokens = [row[3] for row in steps]
    ctx_tokens = [row[1] for row in steps]

    mean_ms = statistics.mean(ms)
    mean_gen = statistics.mean(gen_tokens)
    mean_ctx = statistics.mean(ctx_tokens)
    print(
        f"步耗时 ms: mean={mean_ms:.2f} p50={percentile(ms, 50):.2f} "
        f"p95={percentile(ms, 95):.2f} p99={percentile(ms, 99):.2f} max={max(ms):.2f}"
    )
    print(f"每步生成 token: mean={mean_gen:.2f} max={max(gen_tokens)}")
    print(f"每步上下文 token: mean={mean_ctx:.1f} max={max(ctx_tokens)}")
    if mean_gen > 0 and mean_ms > 0:
        print(
            f"推导: 每输出 token≈{mean_ms / mean_gen:.2f} ms，"
            f"单 DP rank 稳态吞吐≈{mean_gen / mean_ms * 1000:.1f} tok/s（不含排队）"
        )

    if lengths:
        print(
            f"投机: Mean acceptance length={statistics.mean(lengths):.2f}，"
            f"Avg Draft acceptance rate={statistics.mean(rates):.1f}%（最近 {len(lengths)} 条）"
        )
    else:
        print("投机: 日志中暂无 SpecDecoding metrics（需有解码流量）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="统计 decode 每步耗时与投机接受长度")
    parser.add_argument("logfile", help="引擎日志路径（建议传 current.log）")
    parser.add_argument("--last", type=int, default=5000, help="只统计最后 N 条迭代（默认 5000，0=全部）")
    parser.add_argument("--spec-last", type=int, default=20, help="只平均最后 N 条投机统计（默认 20）")
    args = parser.parse_args(argv)
    return report(args.logfile, args.last, args.spec_last)


if __name__ == "__main__":
    raise SystemExit(main())
