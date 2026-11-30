#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""OpenAI-compatible stress driver for LMCache refcount validation."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import statistics
import time
from typing import Dict, Iterable, List, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


@dataclass
class Result:
    case: str
    ok: bool
    latency_s: float
    error: str = ""


def post_completion(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    max_tokens: int,
    timeout_s: float,
) -> None:
    url = base_url.rstrip("/") + "/v1/completions"
    payload = {
        "model": model,
        "prompt": prompt,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urlopen(req, timeout=timeout_s) as resp:
        body = resp.read()
        if resp.status >= 400:
            raise RuntimeError(f"HTTP {resp.status}: {body[:512]!r}")
        data = json.loads(body.decode("utf-8"))
        if "choices" not in data:
            raise RuntimeError(f"Unexpected response: {data}")


def word_prompt(prefix: str, approx_tokens: int) -> str:
    # This is intentionally tokenizer-agnostic. Use low-entropy words so repeated
    # prompts and shared prefixes are stable across tokenizers.
    words = [f"{prefix}_{i:05d}" for i in range(max(1, approx_tokens))]
    return " ".join(words)


def build_repeat(args: argparse.Namespace) -> List[Tuple[str, str]]:
    prompt = word_prompt("repeat", args.prompt_tokens)
    return [(f"repeat-{i}", prompt) for i in range(args.requests)]


def build_shared(args: argparse.Namespace) -> List[Tuple[str, str]]:
    shared = word_prompt("shared", args.shared_tokens)
    prompts = []
    for i in range(args.requests):
        suffix = word_prompt(f"suffix{i % args.unique_suffixes}", args.suffix_tokens)
        prompts.append((f"shared-{i}", shared + "\n" + suffix))
    return prompts


def build_evict(args: argparse.Namespace) -> List[Tuple[str, str]]:
    prompts = []
    first = word_prompt("evict_anchor", args.prompt_tokens)
    prompts.append(("evict-anchor-warmup", first))
    for i in range(args.requests):
        prompts.append((f"evict-unique-{i}", word_prompt(f"evict{i}", args.prompt_tokens)))
    for i in range(args.revisit):
        prompts.append((f"evict-anchor-revisit-{i}", first))
    return prompts


def build_mixed(args: argparse.Namespace) -> List[Tuple[str, str]]:
    shared = word_prompt("mixed_shared", args.shared_tokens)
    prompt_a = shared + "\n" + word_prompt("mixed_a", args.suffix_tokens)
    prompt_b = shared + "\n" + word_prompt("mixed_b", args.suffix_tokens)
    prompt_c = word_prompt("mixed_cold", args.prompt_tokens)
    prompts = []
    pattern = [prompt_a, prompt_a, prompt_b, prompt_a, prompt_c, prompt_b]
    names = ["A", "A", "B", "A", "C", "B"]
    for i in range(args.requests):
        idx = i % len(pattern)
        prompts.append((f"mixed-{names[idx]}-{i}", pattern[idx]))
    return prompts


def build_cases(args: argparse.Namespace) -> List[Tuple[str, str]]:
    if args.mode == "repeat":
        return build_repeat(args)
    if args.mode == "shared":
        return build_shared(args)
    if args.mode == "evict":
        return build_evict(args)
    if args.mode == "mixed":
        return build_mixed(args)
    if args.mode == "all":
        cases = []
        for builder in (build_repeat, build_shared, build_evict, build_mixed):
            cases.extend(builder(args))
        return cases
    raise ValueError(f"Unsupported mode: {args.mode}")


def run_one(args: argparse.Namespace, case: str, prompt: str) -> Result:
    start = time.perf_counter()
    try:
        post_completion(
            args.base_url,
            args.api_key,
            args.model,
            prompt,
            args.max_tokens,
            args.timeout,
        )
        return Result(case=case, ok=True, latency_s=time.perf_counter() - start)
    except (HTTPError, URLError, TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
        return Result(
            case=case,
            ok=False,
            latency_s=time.perf_counter() - start,
            error=f"{type(exc).__name__}: {exc}",
        )


def chunks(
    items: List[Tuple[str, str]],
    size: int,
) -> Iterable[List[Tuple[str, str]]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def summarize(results: List[Result]) -> None:
    ok = [r for r in results if r.ok]
    failed = [r for r in results if not r.ok]
    latencies = [r.latency_s for r in ok]
    print("=== request summary ===")
    print(f"total={len(results)} ok={len(ok)} failed={len(failed)}")
    if latencies:
        print(
            "latency_s "
            f"min={min(latencies):.3f} "
            f"p50={statistics.median(latencies):.3f} "
            f"max={max(latencies):.3f}"
        )
    if failed:
        print("=== first failures ===")
        for result in failed[:10]:
            print(f"{result.case}: {result.error}")


def scan_log(path: str) -> Dict[str, int]:
    patterns = {
        "negative_refcount": "Ref count of MemoryObj",
        "non_positive_refdown": "ref_count_down_on_non_positive",
        "refdbg": "[REFDBG]",
        "pd_cleanup": "PrefixBuffer already covers the LMCache hit",
        "pd_drop_stale": "PDBackend.drop_stale_keys",
        "pd_release_refs": "pushed chunk refs",
        "lmcache_retrieve_short": "The number of retrieved tokens is less",
        "lmcache_retrieve_0_expected_1": "Num retrieved tokens: 0, num expected tokens: 1",
        "memoryobj_invalidate": "Invalidating MemoryObj",
        "local_cpu_evict": ("Evicting", "force=False can_evict=True"),
        "allocation_retry": "Failed to allocate memory object",
        "mooncakestore_put": "[Mooncakestore]",
        "xpyd_dispatch_failed": "Dispatch failed for",
        "xpyd_decode_timeout": "[HTTP Timeout] Decode stream timed out",
        "xpyd_decode_finished": "[HTTP Stream] Decode stream finished",
        "xpyd_prefill_slot_release": "Released Prefill slot",
    }
    counts = dict.fromkeys(patterns, 0)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            for name, pattern in patterns.items():
                if isinstance(pattern, tuple):
                    matched = any(item in line for item in pattern)
                else:
                    matched = pattern in line
                if matched:
                    counts[name] += 1
    print(f"=== log keyword summary: {path} ===")
    for name, count in counts.items():
        print(f"{name}={count}")
    return counts


def scan_logs(paths: List[str]) -> None:
    totals: Dict[str, int] = {}
    for path in paths:
        counts = scan_log(path)
        for name, count in counts.items():
            totals[name] = totals.get(name, 0) + count
    if len(paths) > 1:
        print("=== log keyword summary: total ===")
        for name, count in totals.items():
            print(f"{name}={count}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--model", default="")
    parser.add_argument(
        "--mode",
        choices=["repeat", "shared", "evict", "mixed", "all"],
        default="all",
    )
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=0)
    parser.add_argument("--prompt-tokens", type=int, default=96)
    parser.add_argument("--shared-tokens", type=int, default=64)
    parser.add_argument("--suffix-tokens", type=int, default=16)
    parser.add_argument("--unique-suffixes", type=int, default=8)
    parser.add_argument("--revisit", type=int, default=20)
    parser.add_argument("--max-tokens", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--sleep-between-batches", type=float, default=0.0)
    parser.add_argument("--log-file", action="append", default=[])
    parser.add_argument("--scan-log-only", action="store_true")
    args = parser.parse_args()

    if args.scan_log_only:
        if not args.log_file:
            parser.error("--scan-log-only requires at least one --log-file")
        scan_logs(args.log_file)
        return 0
    if not args.model:
        parser.error("--model is required unless --scan-log-only is set")

    cases = build_cases(args)
    batch_size = args.batch_size if args.batch_size > 0 else max(1, len(cases))
    results: List[Result] = []
    print(
        "starting stress "
        f"mode={args.mode} total_requests={len(cases)} "
        f"concurrency={args.concurrency} batch_size={batch_size}"
    )

    for batch_idx, batch in enumerate(chunks(cases, batch_size), start=1):
        print(f"batch {batch_idx}: requests={len(batch)}")
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            futures = [
                executor.submit(run_one, args, case, prompt)
                for case, prompt in batch
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                if not result.ok:
                    print(f"FAIL {result.case}: {result.error}")
        if args.sleep_between_batches > 0:
            time.sleep(args.sleep_between_batches)

    summarize(results)
    if args.log_file:
        scan_logs(args.log_file)
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
