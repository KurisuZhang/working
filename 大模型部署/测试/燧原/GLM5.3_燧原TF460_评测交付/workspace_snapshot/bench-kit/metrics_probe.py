#!/usr/bin/env python3
"""metrics_probe.py —— 压测前后及压测全程抓取 Prometheus /metrics。

功能：
  - snapshot：抓取单次快照，可选 --check-idle 拦截线上残留流量；
  - diff    ：计算两次快照间的前缀缓存真实命中率、投机接受长度与逐 DP engine token 分配（审计 DP2 预热是否均衡）；
  - watch   ：压测期间后台周期轮询 /metrics，捕获真实的在途 KV Cache 峰值使用率与最大排队数（修复压测后采样恒为 0 的问题）。
"""

from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|NaN|[+-]?Inf)$"
)
ENGINE_LABEL_RE = re.compile(r'(?:engine|dp_rank)="([^"]+)"')


def fetch_metrics_text(url: str, timeout: float = 5.0) -> str | None:
    req = urllib.request.Request(url, headers={"Accept": "text/plain"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def parse_prometheus_text(text: str) -> dict:
    """聚合所有 engine / dp rank 的关键推理指标，并保留逐 engine prompt_tokens 供 DP 预热均衡核验。"""
    sums = {
        "prefix_cache_hits_total": 0.0,
        "prefix_cache_queries_total": 0.0,
        "sglang_cached_tokens_total": 0.0,
        "prompt_tokens_total": 0.0,
        "generation_tokens_total": 0.0,
        "spec_decode_num_drafts_total": 0.0,
        "spec_decode_num_draft_tokens_total": 0.0,
        "spec_decode_num_accepted_tokens_total": 0.0,
        "num_requests_running": 0.0,
        "num_requests_waiting": 0.0,
        "num_preemptions_total": 0.0,
    }
    per_engine_prompt_tokens: dict[str, float] = {}
    kv_usages: list[float] = []
    seen_any = False

    aliases = {
        "vllm:prefix_cache_hits_total": "prefix_cache_hits_total",
        "vllm:prefix_cache_hits": "prefix_cache_hits_total",
        "vllm:prefix_cache_queries_total": "prefix_cache_queries_total",
        "vllm:prefix_cache_queries": "prefix_cache_queries_total",
        "vllm:prompt_tokens_total": "prompt_tokens_total",
        "vllm:generation_tokens_total": "generation_tokens_total",
        "vllm:spec_decode_num_drafts_total": "spec_decode_num_drafts_total",
        "vllm:spec_decode_num_draft_tokens_total": "spec_decode_num_draft_tokens_total",
        "vllm:spec_decode_num_accepted_tokens_total": "spec_decode_num_accepted_tokens_total",
        "vllm:num_requests_running": "num_requests_running",
        "vllm:num_requests_waiting": "num_requests_waiting",
        "vllm:num_preemptions_total": "num_preemptions_total",
        # SGLang 0.5.x（统一兼容 sglang: 与 sglang_ 两种前缀）
        "sglang:num_running_reqs": "num_requests_running",
        "sglang:num_queue_reqs": "num_requests_waiting",
        "sglang:prompt_tokens_total": "prompt_tokens_total",
        "sglang:generation_tokens_total": "generation_tokens_total",
        "sglang:cached_tokens_total": "sglang_cached_tokens_total",
        "sglang:cached_tokens": "sglang_cached_tokens_total",
    }
    kv_names = {
        "vllm:kv_cache_usage_perc",
        "vllm:gpu_cache_usage_perc",
        "sglang:token_usage",
    }
    sglang_hit_rates: list[float] = []
    sglang_spec_accept_lens: list[float] = []
    sglang_spec_accept_rates: list[float] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        name, labels_str, val_str = m.groups()
        # 兼容 SGLang v0.5.4+ 下划线前缀（sglang_* -> sglang:*）
        norm_name = f"sglang:{name[7:]}" if name.startswith("sglang_") else name
        try:
            val = float(val_str)
        except ValueError:
            continue
        if norm_name in aliases:
            mapped = aliases[norm_name]
            sums[mapped] += val
            seen_any = True
            if mapped == "prompt_tokens_total" and labels_str:
                em = ENGINE_LABEL_RE.search(labels_str)
                eng_id = em.group(1) if em else "0"
                per_engine_prompt_tokens[eng_id] = per_engine_prompt_tokens.get(eng_id, 0.0) + val
        elif norm_name in kv_names:
            kv_usages.append(val)
            seen_any = True
        elif norm_name == "sglang:cache_hit_rate":
            sglang_hit_rates.append(val)
            seen_any = True
        elif norm_name == "sglang:spec_accept_length":
            sglang_spec_accept_lens.append(val)
            seen_any = True
        elif norm_name == "sglang:spec_accept_rate":
            sglang_spec_accept_rates.append(val)
            seen_any = True

    return {
        "available": seen_any,
        **sums,
        "per_engine_prompt_tokens": per_engine_prompt_tokens,
        "kv_cache_usage_max": max(kv_usages) if kv_usages else None,
        "kv_cache_usage_mean": (sum(kv_usages) / len(kv_usages)) if kv_usages else None,
        "sglang_cache_hit_rate": (sum(sglang_hit_rates) / len(sglang_hit_rates)) if sglang_hit_rates else None,
        "sglang_spec_accept_length": (
            sum(sglang_spec_accept_lens) / len(sglang_spec_accept_lens)
        ) if sglang_spec_accept_lens else None,
        "sglang_spec_accept_rate": (
            sum(sglang_spec_accept_rates) / len(sglang_spec_accept_rates)
        ) if sglang_spec_accept_rates else None,
    }


def compute_delta(before: dict, after: dict, watch: dict | None = None) -> dict:
    if not before.get("available") or not after.get("available"):
        out = {"available": False}
        if watch and watch.get("available"):
            out["peak_kv_cache_usage_max"] = watch.get("peak_kv_cache_usage_max")
            out["peak_running_requests"] = watch.get("peak_running_requests")
            out["peak_waiting_requests"] = watch.get("peak_waiting_requests")
        return out

    def diff(key: str) -> float:
        return max(0.0, float(after.get(key, 0.0)) - float(before.get(key, 0.0)))

    d_hits = diff("prefix_cache_hits_total")
    d_queries = diff("prefix_cache_queries_total")
    d_sgl_cached = diff("sglang_cached_tokens_total")
    d_prompt = diff("prompt_tokens_total")
    d_gen = diff("generation_tokens_total")
    d_preempt = diff("num_preemptions_total")
    d_drafts = diff("spec_decode_num_drafts_total")
    d_draft_toks = diff("spec_decode_num_draft_tokens_total")
    d_acc_toks = diff("spec_decode_num_accepted_tokens_total")

    watch_ok = bool(watch and watch.get("available"))
    # 缓存命中率优先级：
    # 1) vLLM Counter 增量 (prefix_cache_hits / queries)
    # 2) SGLang Counter 增量 (cached_tokens_total / prompt_tokens_total)
    # 3) SGLang watch 在途均值 (防止压测结束 Gauge 归零或滞后)
    # 4) after 快照 sglang_cache_hit_rate
    if d_queries > 0:
        hit_rate = d_hits / d_queries
    elif d_sgl_cached > 0 and d_prompt > 0:
        hit_rate = min(1.0, d_sgl_cached / d_prompt)
    elif watch_ok and watch.get("watch_sglang_cache_hit_rate_mean") is not None:
        hit_rate = float(watch["watch_sglang_cache_hit_rate_mean"])
    else:
        hit_rate = after.get("sglang_cache_hit_rate")

    # 投机接受长度与接受率优先级：vLLM Counter 增量 -> watch 在途均值 -> after 快照
    if d_drafts > 0:
        accept_len = 1.0 + d_acc_toks / d_drafts
    elif watch_ok and watch.get("watch_spec_accept_length_mean") is not None:
        accept_len = float(watch["watch_spec_accept_length_mean"])
    else:
        accept_len = after.get("sglang_spec_accept_length")

    if d_draft_toks > 0:
        accept_rate = d_acc_toks / d_draft_toks * 100.0
    elif watch_ok and watch.get("watch_spec_accept_rate_mean") is not None:
        sr = float(watch["watch_spec_accept_rate_mean"])
        accept_rate = sr * 100.0 if sr <= 1.0 else sr
    elif after.get("sglang_spec_accept_rate") is not None:
        sr = float(after["sglang_spec_accept_rate"])
        accept_rate = sr * 100.0 if sr <= 1.0 else sr
    else:
        accept_rate = None

    b_eng = before.get("per_engine_prompt_tokens") or {}
    a_eng = after.get("per_engine_prompt_tokens") or {}
    per_engine_delta_prompt = {
        eng: max(0.0, float(a_eng.get(eng, 0.0)) - float(b_eng.get(eng, 0.0)))
        for eng in sorted(set(b_eng.keys()) | set(a_eng.keys()))
    }

    peak_kv = watch.get("peak_kv_cache_usage_max") if watch_ok else None
    if peak_kv is None:
        peak_kv = after.get("kv_cache_usage_max")

    return {
        "available": True,
        "delta_prefix_cache_hits": d_hits if d_queries > 0 else d_sgl_cached,
        "delta_prefix_cache_queries": d_queries if d_queries > 0 else (d_prompt if d_sgl_cached > 0 else 0.0),
        "prefix_cache_hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
        "delta_prompt_tokens": d_prompt,
        "delta_generation_tokens": d_gen,
        "delta_preemptions": d_preempt,
        "per_engine_delta_prompt_tokens": per_engine_delta_prompt,
        "delta_spec_drafts": d_drafts,
        "spec_acceptance_length": round(accept_len, 3) if accept_len is not None else None,
        "spec_acceptance_rate_pct": round(accept_rate, 2) if accept_rate is not None else None,
        "peak_kv_cache_usage_max": peak_kv,
        "peak_running_requests": watch.get("peak_running_requests") if watch_ok else None,
        "peak_waiting_requests": watch.get("peak_waiting_requests") if watch_ok else None,
        "watch_samples": watch.get("samples") if watch_ok else 0,
        "post_kv_cache_usage_max": after.get("kv_cache_usage_max"),
        "post_kv_cache_usage_mean": after.get("kv_cache_usage_mean"),
    }


def run_watch(metrics_url: str, interval: float, out_path: Path, max_samples: int = 0) -> int:
    """后台周期抓取 /metrics，直到收到 SIGTERM/SIGINT（或达到 max_samples），落盘全程真实峰值。"""
    stop = False

    def _handle(_sig, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    peak_kv: float | None = None
    peak_running = 0.0
    peak_waiting = 0.0
    sgl_hit_samples: list[float] = []
    sgl_acc_len_samples: list[float] = []
    sgl_acc_rate_samples: list[float] = []
    samples = 0
    available = False

    def _flush():
        payload = {
            "available": available,
            "samples": samples,
            "peak_kv_cache_usage_max": round(peak_kv, 6) if peak_kv is not None else None,
            "peak_running_requests": peak_running,
            "peak_waiting_requests": peak_waiting,
            "watch_sglang_cache_hit_rate_mean": (
                round(sum(sgl_hit_samples) / len(sgl_hit_samples), 4) if sgl_hit_samples else None
            ),
            "watch_spec_accept_length_mean": (
                round(sum(sgl_acc_len_samples) / len(sgl_acc_len_samples), 3) if sgl_acc_len_samples else None
            ),
            "watch_spec_accept_rate_mean": (
                round(sum(sgl_acc_rate_samples) / len(sgl_acc_rate_samples), 4) if sgl_acc_rate_samples else None
            ),
        }
        tmp = out_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(out_path)

    while not stop:
        txt = fetch_metrics_text(metrics_url, timeout=min(5.0, max(1.0, interval)))
        if txt is not None:
            snap = parse_prometheus_text(txt)
            if snap.get("available"):
                available = True
                samples += 1
                kv = snap.get("kv_cache_usage_max")
                if kv is not None and (peak_kv is None or kv > peak_kv):
                    peak_kv = kv
                running = float(snap.get("num_requests_running", 0.0))
                waiting = float(snap.get("num_requests_waiting", 0.0))
                peak_running = max(peak_running, running)
                peak_waiting = max(peak_waiting, waiting)
                # 仅在有在途请求时采集 SGLang 瞬时 Gauge，避免空闲期间归零污染均值
                if running > 0:
                    if snap.get("sglang_cache_hit_rate") is not None:
                        sgl_hit_samples.append(float(snap["sglang_cache_hit_rate"]))
                    if snap.get("sglang_spec_accept_length") is not None and float(snap["sglang_spec_accept_length"]) > 0:
                        sgl_acc_len_samples.append(float(snap["sglang_spec_accept_length"]))
                    if snap.get("sglang_spec_accept_rate") is not None and float(snap["sglang_spec_accept_rate"]) > 0:
                        sgl_acc_rate_samples.append(float(snap["sglang_spec_accept_rate"]))
                _flush()
        if max_samples > 0 and samples >= max_samples:
            break
        # 分段短睡，确保 SIGTERM 能毫秒级退出
        slept = 0.0
        while not stop and slept < interval:
            step = min(0.2, interval - slept)
            time.sleep(step)
            slept += step

    _flush()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="抓取并对比推理服务 /metrics 指标")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="拉取一次 /metrics 快照")
    p_snap.add_argument("--metrics-url", required=True)
    p_snap.add_argument("--out", required=True)
    p_snap.add_argument("--check-idle", action="store_true", help="若当前有在途或排队请求则返回退出码 4")

    p_diff = sub.add_parser("diff", help="计算两次快照之间的增量指标（可选合并 watch 峰值）")
    p_diff.add_argument("--before", required=True)
    p_diff.add_argument("--after", required=True)
    p_diff.add_argument("--watch", default=None, help="可选：watch 子命令输出的峰值采样 JSON")
    p_diff.add_argument("--out", required=True)

    p_watch = sub.add_parser("watch", help="压测期间后台周期采集真实 KV 峰值与排队峰值")
    p_watch.add_argument("--metrics-url", required=True)
    p_watch.add_argument("--interval", type=float, default=2.0)
    p_watch.add_argument("--max-samples", type=int, default=0, help="0=持续到收到 SIGTERM")
    p_watch.add_argument("--out", required=True)

    args = p.parse_args(argv)
    if args.cmd == "snapshot":
        txt = fetch_metrics_text(args.metrics_url)
        data = parse_prometheus_text(txt) if txt is not None else {"available": False}
        Path(args.out).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if args.check_idle and data.get("available"):
            running = data.get("num_requests_running", 0.0)
            waiting = data.get("num_requests_waiting", 0.0)
            if running > 0 or waiting > 0:
                print(
                    f"[metrics_probe] 检测到服务非空闲：running={running:.0f}, waiting={waiting:.0f}。"
                    "请先摘除线上流量，或设置 ALLOW_LIVE_TRAFFIC=1 强制继续。",
                    file=sys.stderr,
                )
                return 4
        return 0

    if args.cmd == "watch":
        return run_watch(args.metrics_url, args.interval, Path(args.out), args.max_samples)

    before = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after = json.loads(Path(args.after).read_text(encoding="utf-8"))
    watch = None
    if args.watch and Path(args.watch).exists():
        watch = json.loads(Path(args.watch).read_text(encoding="utf-8"))
    delta = compute_delta(before, after, watch=watch)
    Path(args.out).write_text(json.dumps(delta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(delta))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
