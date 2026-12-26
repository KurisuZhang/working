#!/usr/bin/env python3
"""sglang_bench_adapter.py —— 将 bench-kit 保序配对数据集适配到上游 sglang 0.5.19 (sglang_client:v1)。

核心职责：
  1. self-check：1 秒探测容器内 sglang 版本、serving 模块路径、可用 backend 与 benchmark() 签名；
  2. run       ：按原序加载 warmup.jsonl / eval.jsonl，构造成 List[DatasetRow] 直接喂给原生
                 sglang.benchmark.serving.benchmark()，彻底绕开内置 custom.py 的三大限制
                 （强制 random.shuffle、禁止 output_len < 4、要求 conversations JSON 结构），
                 同时自动注入 stream_options.include_usage=true 与 ignore_eos=true 防止截断虚报；
  3. normalize ：将 sglang.benchmark.serving 产出的 JSONL（含 --output-details）规范化为与
                 vllm bench serve 100% 同构的 result.json（补齐 request_goodput、failed、
                 total_token_throughput、spec_decode_acceptance_length 与 retokenized 审计）。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import math
import os
import random
import sys
from pathlib import Path
from typing import Any

import numpy as np


DEFAULT_BACKEND_API_PATHS = {
    "sglang": "/generate",
    "sglang-native": "/generate",
    "sglang-oai": "/v1/completions",
    "sglang-oai-chat": "/v1/chat/completions",
    "vllm": "/v1/completions",
    "vllm-chat": "/v1/chat/completions",
    "lmdeploy": "/v1/completions",
    "lmdeploy-chat": "/v1/chat/completions",
}


class WhitespaceTokenizer:
    """仅用于无 transformers/离线单测的最小分词器回退。"""

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        if not text:
            return []
        return [abs(hash(tok)) % 65536 for tok in text.split()]


def load_tokenizer(tokenizer_path: str, backend: str = "auto"):
    if backend == "whitespace" or tokenizer_path == "__whitespace__":
        return WhitespaceTokenizer()
    from transformers import AutoTokenizer

    return AutoTokenizer.from_pretrained(tokenizer_path, trust_remote_code=True)


def import_sglang_serving():
    """优先导入 sglang.benchmark.serving（0.5.19 官方路径），向下兼容 sglang.bench_serving。"""
    errors = []
    for mod_name in ("sglang.benchmark.serving", "sglang.bench_serving"):
        try:
            mod = importlib.import_module(mod_name)
            return mod, mod_name
        except Exception as exc:
            errors.append(f"{mod_name}: {exc}")
    raise RuntimeError(
        "无法导入 sglang.benchmark.serving 或 sglang.bench_serving，请确认在 sglang_client:v1 容器内运行：\n"
        + "\n".join(errors)
    )


def resolve_dataset_row_cls(serving_mod):
    if hasattr(serving_mod, "DatasetRow"):
        return getattr(serving_mod, "DatasetRow")
    try:
        common = importlib.import_module("sglang.benchmark.datasets.common")
        if hasattr(common, "DatasetRow"):
            return getattr(common, "DatasetRow")
    except Exception:
        pass
    return None


def load_paired_jsonl(
    jsonl_path: Path,
    tokenizer,
    override_output_len: int = -1,
    dataset_row_cls=None,
) -> list[Any]:
    """按文件原序读取 warmup.jsonl / eval.jsonl，零 shuffle、零长度过滤、允许 output_len=1。"""
    rows: list[Any] = []
    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            obj = json.loads(line)
            if "prompt" not in obj:
                raise ValueError(f"{jsonl_path}:{line_no} 缺少 'prompt' 字段")
            prompt = obj["prompt"]
            out_len = (
                int(override_output_len)
                if override_output_len is not None and override_output_len > 0
                else int(obj.get("output_tokens", obj.get("output_len", 1)))
            )
            if out_len < 1:
                out_len = 1
            if "prefix_tokens" in obj and override_output_len == 1:
                prompt_len = int(obj["prefix_tokens"])
            elif "prompt_len" in obj:
                prompt_len = int(obj["prompt_len"])
            else:
                prompt_len = len(tokenizer.encode(prompt, add_special_tokens=False))

            if dataset_row_cls is not None:
                rows.append(
                    dataset_row_cls(
                        prompt=prompt,
                        prompt_len=prompt_len,
                        output_len=out_len,
                    )
                )
            else:
                rows.append((prompt, prompt_len, out_len))
    return rows


def _safe_float(val, default=None) -> float | None:
    if val is None or val == "":
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _pct(arr: list[float], q: float) -> float:
    if not arr:
        return 0.0
    return float(np.percentile(arr, q))


def normalize_sglang_result(
    raw: dict[str, Any],
    *,
    num_prompts: int | None = None,
    ttft_sla_ms: float = 10000.0,
    tpot_sla_ms: float = 30.0,
    expected_output_len: int | None = None,
) -> dict[str, Any]:
    """将 sglang.benchmark.serving 单条 JSONL 结果规范化为与 vllm bench serve 完全同构的 result.json。"""
    completed = int(raw.get("completed") or 0)
    duration = float(raw.get("duration") or 0.0)

    ttfts_raw = raw.get("ttfts")
    itls_raw = raw.get("itls")
    out_lens_raw = raw.get("output_lens")
    errors_raw = raw.get("errors")

    has_details = isinstance(ttfts_raw, list) and isinstance(out_lens_raw, list)
    inferred_total = (
        int(num_prompts)
        if num_prompts is not None and num_prompts > 0
        else (len(errors_raw) if isinstance(errors_raw, list) else (len(out_lens_raw) if isinstance(out_lens_raw, list) else completed))
    )
    failed = max(0, inferred_total - completed)

    # 基于 output_details 精确计算逐请求 TTFT/TPOT 及 SLA Goodput（与 vLLM --goodput 同口径）
    valid_ttfts_ms: list[float] = []
    valid_tpots_ms: list[float] = []
    flat_itls_ms: list[float] = []
    sla_passed = 0
    if has_details:
        n_det = len(ttfts_raw)
        for i in range(n_det):
            err = errors_raw[i] if isinstance(errors_raw, list) and i < len(errors_raw) else ""
            out_i = int(out_lens_raw[i]) if i < len(out_lens_raw) else 0
            ttft_s = _safe_float(ttfts_raw[i], 0.0) or 0.0
            if err or (out_i <= 0 and ttft_s <= 0.0):
                continue
            ttft_ms = ttft_s * 1000.0
            valid_ttfts_ms.append(ttft_ms)

            req_itls_s: list[float] = []
            if isinstance(itls_raw, list) and i < len(itls_raw) and isinstance(itls_raw[i], list):
                req_itls_s = [float(x) for x in itls_raw[i]]
                flat_itls_ms.extend(x * 1000.0 for x in req_itls_s)

            tpot_ms = 0.0
            if out_i > 1 and req_itls_s:
                tpot_ms = (sum(req_itls_s) * 1000.0) / float(out_i - 1)
                valid_tpots_ms.append(tpot_ms)

            ttft_ok = (ttft_sla_ms <= 0) or (ttft_ms <= ttft_sla_ms)
            tpot_ok = (tpot_sla_ms <= 0) or (out_i <= 1) or (tpot_ms <= tpot_sla_ms)
            if ttft_ok and tpot_ok:
                sla_passed += 1

    request_goodput = (
        (sla_passed / duration)
        if (duration > 0 and has_details)
        else _safe_float(raw.get("request_goodput"))
    )

    def pick_stat(key: str, fallback_arr: list[float], kind: str) -> float:
        v = _safe_float(raw.get(key))
        if v is not None:
            return v
        if not fallback_arr:
            return 0.0
        if kind == "mean":
            return float(np.mean(fallback_arr))
        if kind == "median":
            return float(np.median(fallback_arr))
        if kind == "p90":
            return _pct(fallback_arr, 90)
        if kind == "p95":
            return _pct(fallback_arr, 95)
        if kind == "p99":
            return _pct(fallback_arr, 99)
        return 0.0

    total_output_tokens = raw.get("total_output_tokens")
    if total_output_tokens is None and isinstance(out_lens_raw, list):
        total_output_tokens = int(sum(int(x) for x in out_lens_raw))
    total_output_tokens = int(total_output_tokens or 0)

    total_output_retok = raw.get("total_output_tokens_retokenized")
    total_output_retok = int(total_output_retok) if total_output_retok is not None else None

    avg_out = round(total_output_tokens / completed, 2) if completed > 0 else None
    avg_out_retok = (
        round(total_output_retok / completed, 2)
        if (completed > 0 and total_output_retok is not None)
        else None
    )

    # 双重审计：防止流式响应缺失 usage 时 output_len 停留在预设值掩盖截断
    if avg_out is not None and avg_out_retok is not None and avg_out > 10:
        drift = abs(avg_out_retok - avg_out) / max(1.0, avg_out)
        if drift > 0.15:
            print(
                f"[sglang_adapter] WARN: usage 输出均长 ({avg_out:.1f}) 与 retokenized 实际均长 ({avg_out_retok:.1f}) "
                f"偏差 {drift*100:.1f}%！服务端可能未返回流式 usage 或发生了提前 EOS 截断，请检查 stream_options 与 ignore_eos。",
                file=sys.stderr,
            )
    if (
        expected_output_len is not None
        and expected_output_len > 10
        and avg_out_retok is not None
    ):
        rel = abs(avg_out_retok - expected_output_len) / float(expected_output_len)
        if rel > 0.05:
            print(
                f"[sglang_adapter] WARN: retokenized 平均输出仅 {avg_out_retok:.1f} tokens"
                f"（目标 {expected_output_len}，偏差 {rel*100:.1f}%）！请核查服务端是否忽略了 ignore_eos。",
                file=sys.stderr,
            )

    backend = str(raw.get("backend") or "")
    accept_len = _safe_float(raw.get("spec_decode_acceptance_length"))
    if accept_len is None:
        accept_len = _safe_float(raw.get("accept_length"))
    if accept_len is not None and accept_len <= 0:
        accept_len = None

    use_retokenized_itl = (
        accept_len is not None
        and accept_len > 0
        and backend in ("sglang-oai", "sglang-oai-chat")
    )

    total_tok_tp = _safe_float(raw.get("total_token_throughput"))
    if total_tok_tp is None:
        total_tok_tp = _safe_float(raw.get("total_throughput"), 0.0)

    normalized: dict[str, Any] = {
        "bench_client": "sglang",
        "backend": backend,
        "dataset_name": raw.get("dataset_name"),
        "itl_mode": "retokenized_per_token" if use_retokenized_itl else "raw_chunk_interval",
        "max_concurrency": raw.get("max_concurrency"),
        "num_prompts": inferred_total,
        "completed": completed,
        "failed": failed,
        "duration": duration,
        "total_input_tokens": int(raw.get("total_input_tokens") or 0),
        "total_output_tokens": total_output_tokens,
        "total_output_tokens_retokenized": total_output_retok,
        "actual_avg_output_tokens": avg_out,
        "actual_avg_output_tokens_retokenized": avg_out_retok,
        "request_throughput": _safe_float(raw.get("request_throughput"), 0.0),
        "request_goodput": request_goodput,
        "input_throughput": _safe_float(raw.get("input_throughput"), 0.0),
        "output_throughput": _safe_float(raw.get("output_throughput"), 0.0),
        "total_token_throughput": total_tok_tp,
        "mean_ttft_ms": pick_stat("mean_ttft_ms", valid_ttfts_ms, "mean"),
        "median_ttft_ms": pick_stat("median_ttft_ms", valid_ttfts_ms, "median"),
        "p90_ttft_ms": pick_stat("p90_ttft_ms", valid_ttfts_ms, "p90"),
        "p95_ttft_ms": pick_stat("p95_ttft_ms", valid_ttfts_ms, "p95"),
        "p99_ttft_ms": pick_stat("p99_ttft_ms", valid_ttfts_ms, "p99"),
        "mean_tpot_ms": pick_stat("mean_tpot_ms", valid_tpots_ms, "mean"),
        "median_tpot_ms": pick_stat("median_tpot_ms", valid_tpots_ms, "median"),
        "p90_tpot_ms": pick_stat("p90_tpot_ms", valid_tpots_ms, "p90"),
        "p95_tpot_ms": pick_stat("p95_tpot_ms", valid_tpots_ms, "p95"),
        "p99_tpot_ms": pick_stat("p99_tpot_ms", valid_tpots_ms, "p99"),
        "mean_itl_ms": pick_stat("mean_itl_ms", flat_itls_ms, "mean"),
        "median_itl_ms": pick_stat("median_itl_ms", flat_itls_ms, "median"),
        "p90_itl_ms": pick_stat("p90_itl_ms", flat_itls_ms, "p90"),
        "p95_itl_ms": pick_stat("p95_itl_ms", flat_itls_ms, "p95"),
        "p99_itl_ms": pick_stat("p99_itl_ms", flat_itls_ms, "p99"),
        "mean_e2e_latency_ms": _safe_float(raw.get("mean_e2e_latency_ms"), 0.0),
        "median_e2e_latency_ms": _safe_float(raw.get("median_e2e_latency_ms"), 0.0),
        "p90_e2e_latency_ms": _safe_float(raw.get("p90_e2e_latency_ms"), 0.0),
        "p95_e2e_latency_ms": _safe_float(raw.get("p95_e2e_latency_ms"), 0.0),
        "p99_e2e_latency_ms": _safe_float(raw.get("p99_e2e_latency_ms"), 0.0),
        "spec_decode_acceptance_length": accept_len,
        "spec_decode_acceptance_rate": None,
        "sglang_cache_report": raw.get("cache_report"),
    }
    return normalized


def read_last_jsonl_record(path: Path) -> dict[str, Any]:
    last_obj = None
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if s:
                last_obj = json.loads(s)
    if last_obj is None:
        raise ValueError(f"SGLang 输出文件为空或无有效 JSON 行：{path}")
    return last_obj


def cmd_self_check(_args: argparse.Namespace) -> int:
    info: dict[str, Any] = {"python": sys.version.split()[0]}
    for pkg in ("sglang", "torch", "transformers", "aiohttp", "numpy", "pandas", "matplotlib", "datasets"):
        try:
            m = importlib.import_module(pkg)
            info[pkg] = getattr(m, "__version__", "installed")
        except Exception as exc:
            info[pkg] = f"MISSING ({exc.__class__.__name__})"

    serving_mod, mod_name = import_sglang_serving()
    row_cls = resolve_dataset_row_cls(serving_mod)
    info["serving_module"] = mod_name
    info["serving_file"] = getattr(serving_mod, "__file__", None)
    info["backends"] = sorted(getattr(serving_mod, "ASYNC_REQUEST_FUNCS", {}).keys())
    info["benchmark_signature"] = str(inspect.signature(serving_mod.benchmark)) if hasattr(serving_mod, "benchmark") else None
    info["dataset_row_signature"] = str(inspect.signature(row_cls)) if row_cls is not None else None
    print(json.dumps(info, indent=2, ensure_ascii=False))
    return 0


def _build_sglang_global_args(
    args: argparse.Namespace,
    raw_output_file: str,
    num_prompts: int,
    extra_body: dict[str, Any],
) -> argparse.Namespace:
    """初始化 sglang.benchmark.serving 模块级 global args（对齐 0.5.19 run_benchmark 全部字段）。"""
    return argparse.Namespace(
        backend=args.backend,
        base_url=args.base_url.rstrip("/"),
        host=None,
        port=None,
        ready_check_timeout_sec=0,
        dataset_name="paired_jsonl",
        dataset_path=str(args.dataset_path),
        model=args.model,
        served_model_name=args.model,
        tokenizer=str(args.tokenizer),
        num_prompts=num_prompts,
        sharegpt_output_len=None,
        sharegpt_context_len=None,
        random_input_len=None,
        random_output_len=None,
        random_range_ratio=1.0,
        request_rate=float("inf"),
        use_trace_timestamps=False,
        max_concurrency=args.max_concurrency,
        output_file=raw_output_file,
        output_details=True,
        print_requests=False,
        disable_tqdm=args.disable_tqdm,
        disable_stream=False,
        return_logprob=False,
        top_logprobs_num=0,
        token_ids_logprob=None,
        logprob_start_len=-1,
        return_routed_experts=False,
        cache_report=args.cache_report,
        seed=args.seed,
        disable_ignore_eos=False,
        temperature=float(extra_body.get("temperature", 0.0)),
        top_p=float(extra_body.get("top_p", 1.0)),
        extra_request_body=json.dumps(extra_body, ensure_ascii=False),
        apply_chat_template=False,
        profile=False,
        plot_throughput=False,
        lora_name=[],
        lora_request_distribution="uniform",
        lora_zipf_alpha=1.5,
        prompt_suffix="",
        pd_separated=False,
        flush_cache=args.flush_cache,
        flush_cache_timeout=60.0,
        warmup_requests=args.warmup_requests,
        tokenize_prompt=False,
        mooncake_slowdown_factor=1.0,
        mooncake_num_rounds=1,
        fake_prefill=False,
        tag=args.tag,
        header=None,
    )


def cmd_run(args: argparse.Namespace) -> int:
    serving_mod, mod_name = import_sglang_serving()
    row_cls = resolve_dataset_row_cls(serving_mod)

    avail_backends = getattr(serving_mod, "ASYNC_REQUEST_FUNCS", {})
    if avail_backends and args.backend not in avail_backends:
        raise ValueError(
            f"当前 {mod_name} 不支持 backend={args.backend!r}，可用值：{sorted(avail_backends.keys())}"
        )

    random.seed(args.seed)
    np.random.seed(args.seed)

    tokenizer = load_tokenizer(args.tokenizer, backend=args.tokenizer_backend)
    input_requests = load_paired_jsonl(
        Path(args.dataset_path),
        tokenizer=tokenizer,
        override_output_len=args.override_output_len,
        dataset_row_cls=row_cls,
    )
    if not input_requests:
        raise ValueError(f"输入数据集为空：{args.dataset_path}")

    extra_body: dict[str, Any] = {}
    if args.extra_request_body:
        extra_body = json.loads(args.extra_request_body)

    # 关键防坑补丁：
    # 1) 显式注入 ignore_eos=true（防止服务端默认按 EOS 提前停止）
    if args.inject_ignore_eos and "ignore_eos" not in extra_body:
        extra_body["ignore_eos"] = True
    # 2) 显式注入 stream_options.include_usage=true（修复 sglang 0.5.19 流式 Chat 缺 usage 时吞吐虚高陷阱）
    if (
        args.inject_stream_usage
        and args.backend in ("vllm-chat", "sglang-oai-chat", "lmdeploy-chat")
        and "stream_options" not in extra_body
    ):
        extra_body["stream_options"] = {"include_usage": True}
    # 3) 若开启 --cache-report 且对接 sglang-oai / sglang-oai-chat，同步附带明细标记
    if args.cache_report and args.backend in ("sglang-oai", "sglang-oai-chat"):
        extra_body.setdefault("return_cached_tokens_details", True)

    base_url = args.base_url.rstrip("/")
    api_paths = getattr(serving_mod, "_BACKEND_API_PATHS", DEFAULT_BACKEND_API_PATHS)
    endpoint = args.endpoint or api_paths.get(args.backend, DEFAULT_BACKEND_API_PATHS.get(args.backend, "/v1/chat/completions"))
    api_url = f"{base_url}{endpoint}"

    raw_file = Path(args.raw_output_file) if args.raw_output_file else (
        Path(args.result_json).with_name("sglang_raw.jsonl")
        if args.result_json
        else Path(args.dataset_path).with_name("sglang_warmup_raw.jsonl")
    )
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    if raw_file.exists():
        raw_file.unlink()

    # 初始化模块全局 args 与 ulimit（与 run_benchmark 保持一致）
    serving_mod.args = _build_sglang_global_args(args, str(raw_file), len(input_requests), extra_body)
    if hasattr(serving_mod, "set_ulimit"):
        try:
            serving_mod.set_ulimit()
        except Exception:
            pass

    candidate_kwargs: dict[str, Any] = {
        "backend": args.backend,
        "api_url": api_url,
        "base_url": base_url,
        "model_id": args.model,
        "tokenizer": tokenizer,
        "input_requests": input_requests,
        "request_rate": float("inf"),
        "max_concurrency": args.max_concurrency,
        "disable_tqdm": args.disable_tqdm,
        "lora_names": [],
        "lora_request_distribution": "uniform",
        "lora_zipf_alpha": 1.5,
        "extra_request_body": extra_body,
        "profile": False,
        "pd_separated": False,
        "flush_cache": args.flush_cache,
        "flush_cache_timeout": 60.0,
        "warmup_requests": args.warmup_requests,
        "use_trace_timestamps": False,
        "mooncake_slowdown_factor": 1.0,
        "mooncake_num_rounds": 1,
        "profile_prefill_url": None,
        "profile_decode_url": None,
    }

    sig = inspect.signature(serving_mod.benchmark)
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    call_kwargs = (
        candidate_kwargs
        if accepts_var_kw
        else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
    )

    ret = asyncio.run(serving_mod.benchmark(**call_kwargs))
    raw_res = ret if isinstance(ret, dict) else (read_last_jsonl_record(raw_file) if raw_file.exists() else {})

    # 若 benchmark() 未落盘 raw_file（例如某些单测/分支），主动落盘留档
    if raw_res and not raw_file.exists():
        raw_file.write_text(json.dumps(raw_res, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.result_json:
        norm = normalize_sglang_result(
            raw_res,
            num_prompts=len(input_requests),
            ttft_sla_ms=args.ttft_sla_ms,
            tpot_sla_ms=args.tpot_sla_ms,
            expected_output_len=args.expected_output_len,
        )
        out_p = Path(args.result_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(norm, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


def cmd_normalize(args: argparse.Namespace) -> int:
    raw = read_last_jsonl_record(Path(args.raw_jsonl))
    norm = normalize_sglang_result(
        raw,
        num_prompts=args.num_prompts,
        ttft_sla_ms=args.ttft_sla_ms,
        tpot_sla_ms=args.tpot_sla_ms,
        expected_output_len=args.expected_output_len,
    )
    out_p = Path(args.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(norm, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="SGLang 0.5.19 (sglang_client:v1) 压测适配器与结果规范化工具")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("self-check", help="检测容器内 sglang 版本、backend 列表与 benchmark() 签名")
    p_chk.set_defaults(func=cmd_self_check)

    p_run = sub.add_parser("run", help="按原序加载配对 JSONL 并调用原生 sglang.benchmark.serving.benchmark() 发压")
    p_run.add_argument("--backend", default="vllm-chat", help="sglang backend（推荐 vllm-chat 或 sglang-oai-chat）")
    p_run.add_argument("--base-url", required=True)
    p_run.add_argument("--endpoint", default="", help="留空按 backend 自动推导（如 /v1/chat/completions）")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--tokenizer", required=True)
    p_run.add_argument("--tokenizer-backend", choices=["auto", "whitespace"], default="auto")
    p_run.add_argument("--dataset-path", required=True, help="build_dataset.py slice 产出的 warmup.jsonl 或 eval.jsonl")
    p_run.add_argument("--override-output-len", type=int, default=-1, help=">0 时强制覆盖每行 output_tokens（如预热设 1）")
    p_run.add_argument("--max-concurrency", type=int, required=True)
    p_run.add_argument("--extra-request-body", default="{}")
    p_run.add_argument("--warmup-requests", type=int, default=0, help="默认 0（由两段式 Stage A 精确预热）")
    p_run.add_argument("--flush-cache", action="store_true", help="仅 cold-p 模式可选开启，正式计时切勿开启")
    p_run.add_argument("--cache-report", action="store_true", help="开启 sglang 逐请求缓存命中报告（仅 sglang 服务端支持）")
    p_run.add_argument("--inject-ignore-eos", type=int, choices=[0, 1], default=1)
    p_run.add_argument("--inject-stream-usage", type=int, choices=[0, 1], default=1)
    p_run.add_argument("--ttft-sla-ms", type=float, default=10000.0)
    p_run.add_argument("--tpot-sla-ms", type=float, default=30.0)
    p_run.add_argument("--expected-output-len", type=int, default=None)
    p_run.add_argument("--seed", type=int, default=42)
    p_run.add_argument("--tag", default=None)
    p_run.add_argument("--disable-tqdm", action="store_true")
    p_run.add_argument("--raw-output-file", default="", help="保存 sglang 原始 JSONL 的路径")
    p_run.add_argument("--result-json", default="", help="输出标准 vLLM 同构 result.json 的路径（预热阶段可留空）")
    p_run.set_defaults(func=cmd_run)

    p_norm = sub.add_parser("normalize", help="将 sglang.benchmark.serving 输出的 JSONL 转为标准 result.json")
    p_norm.add_argument("--raw-jsonl", required=True)
    p_norm.add_argument("--out", required=True)
    p_norm.add_argument("--num-prompts", type=int, default=None)
    p_norm.add_argument("--ttft-sla-ms", type=float, default=10000.0)
    p_norm.add_argument("--tpot-sla-ms", type=float, default=30.0)
    p_norm.add_argument("--expected-output-len", type=int, default=None)
    p_norm.set_defaults(func=cmd_normalize)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
