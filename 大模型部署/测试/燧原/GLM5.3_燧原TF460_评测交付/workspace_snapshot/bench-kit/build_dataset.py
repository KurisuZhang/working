#!/usr/bin/env python3
"""build_dataset.py —— 构建 80K / 90% 多会话独立前缀缓存压测集（双轨：SPEED-Bench 真实语料 & 合成随机前缀）。

设计目标：
  1. 解决原生 prefix_repetition 冷启动混入计时与跨轮种子漂移问题；
  2. 解决原生 SPEED-Bench 无 80K / 90% 多会话独立前缀缓存口径问题；
  3. 保证 910B 与 燧原 L600 运行字节级完全一致的压测集（通过 manifest.json SHA-256 核验）；
  4. 按真实 tokenizer 校验 warmup 与 eval 的公共前缀 token 比例，确保实际命中率精确落在目标口径（如 90%）。

典型用法：
  # 1) 生成 Track B（nvidia/SPEED-Bench 真实语料）主数据集
  python3 build_dataset.py build \
    --source speed-bench \
    --tokenizer /data/models/DeepSeek-V4.1-Flash-1017-w8a8 \
    --max-sessions 32 --turns-per-session 3 \
    --prefix-len 72000 --suffix-len 8000 \
    --decode-prefix-len 80000 --decode-suffix-len 32 \
    --output-len 1024 \
    --out-dir ./datasets/track_b_speedbench

  # 2) 生成 Track A（配对随机前缀算力基线）
  python3 build_dataset.py build \
    --source random \
    --tokenizer /data/models/DeepSeek-V4.1-Flash-1017-w8a8 \
    --max-sessions 32 --turns-per-session 3 \
    --out-dir ./datasets/track_a_random

  # 3) 按并发 C 动态切出当轮最小 warmup.jsonl + eval.jsonl（供 vllm bench serve --dataset-name custom 使用）
  python3 build_dataset.py slice \
    --dataset-dir ./datasets/track_b_speedbench \
    --mode colocated --concurrency 8 --turns 3 --warmup-copies 2 \
    --run-tag run01 --out-dir /tmp/slice_c8
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import os
import random
import sys
from pathlib import Path
from typing import Iterable

_WORKER_TOKENIZER = None


def _init_worker(tokenizer_path: str, tokenizer_backend: str) -> None:
    global _WORKER_TOKENIZER
    _WORKER_TOKENIZER = load_tokenizer(tokenizer_path, backend=tokenizer_backend)


def _build_session_task(task: tuple) -> tuple:
    """在子进程中构建单个独立会话的 warmup 与多轮 eval，保证跨进程结果确定性。"""
    (
        mode,
        sid,
        p_len,
        s_len,
        o_len,
        mode_turns,
        p_tokens,
        s_tokens_list,
        fallback_slice,
        session_seed,
    ) = task
    tok = _WORKER_TOKENIZER
    rng = random.Random(session_seed)
    fb = fallback_slice if fallback_slice else None

    prefix_text = ""
    prefix_enc: list[int] = []
    warmup_row = None
    if p_len > 0:
        p_header = f"[DSV41|S={sid:04d}|M={mode}]\n"
        prefix_text, prefix_enc = make_exact_text(
            tok,
            p_header,
            p_tokens if p_tokens is not None else _safe_random_token_ids(tok, p_len, rng),
            p_len,
            fb,
            rng,
            trailing_newline=True,
        )
        warmup_row = {
            "session_id": sid,
            "prompt": prefix_text,
            "output_tokens": 1,
            "prefix_tokens": len(prefix_enc),
        }

    eval_rows: list[dict] = []
    input_lens: list[int] = []
    hit_ratios: list[float] = []
    for tid in range(mode_turns):
        if mode == "pure-d":
            s_header = f"[T={tid:02d}] Summarize and analyze in detail:\n"
        else:
            s_header = f"[T={tid:02d}|S={sid:04d}]\n"

        s_toks = s_tokens_list[tid] if s_tokens_list is not None else _safe_random_token_ids(tok, s_len, rng)
        suffix_text, _ = make_exact_text(
            tok,
            s_header,
            s_toks,
            s_len,
            fb,
            rng,
            trailing_newline=False,
        )
        full_prompt = prefix_text + suffix_text
        if sid < 3 or (p_len + s_len <= 4096):
            full_enc = tok.encode(full_prompt, add_special_tokens=False)
            input_lens.append(len(full_enc))
            if p_len > 0:
                shared = common_prefix_len(prefix_enc, full_enc)
                hit_ratios.append(shared / max(1, len(full_enc)))
        eval_rows.append(
            {
                "session_id": sid,
                "turn_id": tid,
                "prompt": full_prompt,
                "prefix_char_len": len(prefix_text),
                "output_tokens": o_len,
            }
        )
    return sid, warmup_row, eval_rows, input_lens, hit_ratios


class WhitespaceTokenizer:
    """仅用于离线单测与无 transformers 场景的最小回退分词器（正式压测必须传真实模型 tokenizer）。"""

    vocab_size = 65536

    def __init__(self) -> None:
        self._vocab = [f"tok{i:05d}" for i in range(self.vocab_size)]

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        if not text:
            return []
        ids: list[int] = []
        for piece in text.split():
            if piece.startswith("tok") and piece[3:].isdigit():
                ids.append(int(piece[3:]) % self.vocab_size)
            else:
                h = int(hashlib.md5(piece.encode("utf-8")).hexdigest()[:8], 16)
                ids.append(h % self.vocab_size)
        return ids

    def decode(self, token_ids: list[int], skip_special_tokens: bool = True) -> str:
        return " ".join(self._vocab[i % self.vocab_size] for i in token_ids)


def load_tokenizer(tokenizer_path: str, backend: str = "auto"):
    if backend == "whitespace" or tokenizer_path == "__whitespace__":
        return WhitespaceTokenizer()
    try:
        from transformers import AutoTokenizer
    except ImportError as exc:
        raise RuntimeError(
            "缺少 transformers 依赖，请先安装 transformers 或在模型容器内执行。"
        ) from exc
    return AutoTokenizer.from_pretrained(tokenizer_path, trust_remote_code=True)


def common_prefix_len(a: list[int], b: list[int]) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def load_speed_bench_texts(
    subset: str,
    category: str | None,
    hf_cache_dir: str | None,
    min_chars: int,
) -> list[str]:
    try:
        from datasets import load_dataset
    except ImportError as exc:
        raise RuntimeError(
            "使用 --source speed-bench 需要安装 huggingface datasets（pip install datasets）。"
            "若处于离线环境，请改用 --source local --local-corpus <目录或文件>。"
        ) from exc

    # 按优先顺序尝试加载用户指定的 subset；若 HF 仓库子集名变动则按常见分片回退
    candidates = [subset]
    for fallback in ("throughput_100k", "throughput_32k", "throughput_16k", "qualitative"):
        if fallback not in candidates:
            candidates.append(fallback)

    last_err: Exception | None = None
    ds = None
    used_subset = None
    for cand in candidates:
        try:
            ds = load_dataset(
                "nvidia/SPEED-Bench",
                cand,
                split="test",
                cache_dir=hf_cache_dir,
            )
            used_subset = f"{cand}:test"
            break
        except Exception:
            try:
                ds = load_dataset(
                    "nvidia/SPEED-Bench",
                    cand,
                    cache_dir=hf_cache_dir,
                )
                first_split = next(iter(ds.keys()))
                ds = ds[first_split]
                used_subset = f"{cand}:{first_split}"
                break
            except Exception as exc:
                last_err = exc
                continue

    if ds is None:
        raise RuntimeError(
            f"无法加载 nvidia/SPEED-Bench（尝试子集：{candidates}）：{last_err}"
        )

    texts: list[str] = []
    total_chars = 0
    for row in ds:
        if category:
            row_cat = str(row.get("category") or row.get("domain") or "").lower()
            if category.lower() not in row_cat:
                continue
        text = _extract_text_from_row(row)
        if text:
            texts.append(text)
            total_chars += len(text)
            # 加载完整子集（throughput_100k 共 384 篇文档）以支持 128+ 独立会话不重复
            if total_chars >= min_chars and len(texts) >= 384:
                break

    if not texts:
        raise RuntimeError(
            f"从 nvidia/SPEED-Bench ({used_subset}) 未提取到有效文本（category={category}）。"
        )
    print(
        f"[build] 已加载 nvidia/SPEED-Bench ({used_subset})：{len(texts)} 条文档，共 {total_chars:,} 字符",
        file=sys.stderr,
    )
    return texts


def _extract_text_from_row(row: dict) -> str:
    # 兼容 SPEED-Bench 常见字段：turns / messages / prompt / text / context / input
    for key in ("prompt", "text", "context", "content", "input"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    turns = row.get("turns") or row.get("messages") or row.get("conversations")
    if isinstance(turns, list):
        parts: list[str] = []
        for item in turns:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                c = item.get("content") or item.get("value") or item.get("text")
                if isinstance(c, str):
                    parts.append(c)
        joined = "\n\n".join(p.strip() for p in parts if p and p.strip())
        if joined:
            return joined
    return ""


def load_local_corpus_texts(corpus_path: str) -> list[str]:
    p = Path(corpus_path)
    if not p.exists():
        raise FileNotFoundError(f"找不到本地语料路径：{corpus_path}")

    exts = {".txt", ".md", ".py", ".c", ".cpp", ".h", ".go", ".java", ".rs", ".js", ".ts", ".json", ".jsonl"}
    files = [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in exts)
    if not files:
        raise RuntimeError(f"在 {corpus_path} 下未找到可读文本/代码文件。")

    texts: list[str] = []
    for f in files:
        if f.suffix.lower() == ".jsonl":
            with f.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        t = _extract_text_from_row(obj) if isinstance(obj, dict) else str(obj)
                        if t:
                            texts.append(t)
                    except json.JSONDecodeError:
                        texts.append(line)
        else:
            content = f.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                texts.append(content)
    if not texts:
        raise RuntimeError(f"本地语料 {corpus_path} 内容为空。")
    print(f"[build] 已加载本地语料：{len(texts)} 段文档", file=sys.stderr)
    return texts


def build_token_pool(tokenizer, texts: list[str], min_tokens: int, rng: random.Random) -> list[int]:
    """把真实语料分词并按随机文档顺序拼接成足够长的 token 池（循环拼接直到覆盖 min_tokens）。"""
    order = list(range(len(texts)))
    rng.shuffle(order)
    encoded_docs: list[list[int]] = []
    sep = tokenizer.encode("\n\n", add_special_tokens=False)

    pool: list[int] = []
    for idx in order:
        toks = tokenizer.encode(texts[idx], add_special_tokens=False)
        if toks:
            encoded_docs.append(toks)
            pool.extend(toks)
            pool.extend(sep)
        if len(pool) >= min_tokens:
            break

    if not encoded_docs:
        raise RuntimeError("语料分词后为空，请检查 tokenizer 与语料文件。")

    # 若原语料总 token 不足 min_tokens，则以不同文档重排方式扩充，避免同位置机械重复
    round_idx = 0
    while len(pool) < min_tokens:
        round_idx += 1
        doc_indices = list(range(len(encoded_docs)))
        rng.shuffle(doc_indices)
        for idx in doc_indices:
            pool.extend(encoded_docs[idx])
            pool.extend(sep)
            if len(pool) >= min_tokens:
                break
    return pool


def _safe_random_token_ids(tokenizer, length: int, rng: random.Random) -> list[int]:
    vocab = getattr(tokenizer, "vocab_size", 65536) or 65536
    special_ids = set(getattr(tokenizer, "all_special_ids", []) or [])
    # 避开极低控制 token 与特殊 token，降低 decode/re-encode 失真
    low = min(256, max(0, vocab // 100))
    high = max(low + 100, vocab - 1)
    out: list[int] = []
    while len(out) < length:
        tid = rng.randint(low, high)
        if tid not in special_ids:
            out.append(tid)
    return out


def make_exact_text(
    tokenizer,
    header: str,
    body_tokens: list[int],
    target_len: int,
    fallback_pool: list[int] | None,
    rng: random.Random,
    trailing_newline: bool = True,
) -> tuple[str, list[int]]:
    """构造以 header 开头、重分词后精确等于 target_len（±2 以内）的文本。"""
    hdr_toks = tokenizer.encode(header, add_special_tokens=False)
    tail_str = "\n" if trailing_newline else ""
    tail_toks = tokenizer.encode(tail_str, add_special_tokens=False) if tail_str else []
    need_body = max(1, target_len - len(hdr_toks) - len(tail_toks))

    cur_body = list(body_tokens[:need_body])
    if len(cur_body) < need_body:
        if fallback_pool:
            offset = rng.randint(0, max(0, len(fallback_pool) - 1))
            while len(cur_body) < need_body:
                take = min(need_body - len(cur_body), len(fallback_pool) - offset)
                cur_body.extend(fallback_pool[offset : offset + take])
                offset = 0
        else:
            cur_body.extend(_safe_random_token_ids(tokenizer, need_body - len(cur_body), rng))

    # 最多 6 轮微调，消除 BPE 解码再编码带来的长度漂移
    text = header + tokenizer.decode(cur_body, skip_special_tokens=True) + tail_str
    enc = tokenizer.encode(text, add_special_tokens=False)
    for _ in range(6):
        diff = len(enc) - target_len
        if abs(diff) <= 2:
            break
        if diff > 0:
            if len(cur_body) <= 1:
                # header 本身已达到或超过 target_len，避免 cur_body[:-0] 清空列表
                break
            trim = min(len(cur_body) - 1, max(1, diff))
            cur_body = cur_body[:-trim]
        else:
            add_n = -diff
            if fallback_pool:
                pos = rng.randint(0, max(0, len(fallback_pool) - add_n - 1))
                cur_body.extend(fallback_pool[pos : pos + add_n])
            else:
                cur_body.extend(_safe_random_token_ids(tokenizer, add_n, rng))
        text = header + tokenizer.decode(cur_body, skip_special_tokens=True) + tail_str
        enc = tokenizer.encode(text, add_special_tokens=False)

    return text, enc


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_jsonl(path: Path, rows: Iterable[dict]) -> int:
    count = 0
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            count += 1
    return count


def cmd_build(args: argparse.Namespace) -> int:
    rng = random.Random(args.seed)
    out_dir = Path(args.out_dir)
    master_dir = out_dir / "master"
    master_dir.mkdir(parents=True, exist_ok=True)

    tokenizer = load_tokenizer(args.tokenizer, backend=args.tokenizer_backend)

    # 估算整个数据集所需的独立 token 总量
    pure_p_turns = args.pure_p_turns if args.pure_p_turns is not None else max(args.turns_per_session, 6)
    decode_turns = args.turns_per_session
    per_session_tokens = max(
        args.prefix_len + args.suffix_len * pure_p_turns,
        args.decode_prefix_len + args.decode_suffix_len * decode_turns,
    )
    total_needed = per_session_tokens * args.max_sessions + 16384

    token_pool: list[int] | None = None
    if args.source == "speed-bench":
        texts = load_speed_bench_texts(
            subset=args.speed_bench_subset,
            category=args.speed_bench_category,
            hf_cache_dir=args.hf_cache_dir,
            min_chars=total_needed * 3,
        )
        token_pool = build_token_pool(tokenizer, texts, total_needed, rng)
    elif args.source == "local":
        if not args.local_corpus:
            raise ValueError("--source local 必须指定 --local-corpus")
        texts = load_local_corpus_texts(args.local_corpus)
        token_pool = build_token_pool(tokenizer, texts, total_needed, rng)
    elif args.source == "random":
        token_pool = None
    else:
        raise ValueError(f"不支持的 --source: {args.source}")

    cursor = 0

    def take_tokens(n: int) -> list[int]:
        nonlocal cursor
        if token_pool is None:
            return _safe_random_token_ids(tokenizer, n, rng)
        if cursor + n > len(token_pool):
            cursor = 0
        chunk = token_pool[cursor : cursor + n]
        cursor += n
        return chunk

    # 仅独立生成 pure-p / pure-d / cold-p；colocated 直接复用 pure-p 的 72K+8K 文本（仅输出改为 output_len），
    # 既减半生成时间，又确保纯 P 与混部吃完全一致的 80K/90% prompt！
    build_specs = [
        ("pure-p", args.prefix_len, args.suffix_len, 1, pure_p_turns),
        ("pure-d", args.decode_prefix_len, args.decode_suffix_len, args.output_len, decode_turns),
        ("cold-p", 0, args.prefix_len + args.suffix_len, 1, decode_turns),
    ]

    workers = args.workers
    if workers <= 0:
        workers = min(8, max(1, (os.cpu_count() or 2) // 4))
    if args.max_sessions <= 8 or args.tokenizer_backend == "whitespace":
        workers = 1

    manifest_files: dict[str, dict] = {}
    verification_stats: dict[str, dict] = {}

    def _run_mode_tasks(tasks: list[tuple]) -> list[tuple]:
        if workers <= 1:
            _init_worker(args.tokenizer, args.tokenizer_backend)
            return [_build_session_task(t) for t in tasks]
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=_init_worker,
            initargs=(args.tokenizer, args.tokenizer_backend),
        ) as ex:
            return list(ex.map(_build_session_task, tasks))

    pure_p_warmup_cache: list[dict] = []
    pure_p_eval_cache: list[dict] = []
    pure_p_ratio_cache: float = 0.0
    pure_p_in_cache: float | None = None

    for mode_idx, (mode, p_len, s_len, o_len, mode_turns) in enumerate(build_specs):
        tasks: list[tuple] = []
        for sid in range(args.max_sessions):
            p_toks = take_tokens(p_len) if (p_len > 0 and token_pool is not None) else None
            s_toks_list = (
                [take_tokens(s_len) for _ in range(mode_turns)]
                if token_pool is not None
                else None
            )
            fb_slice = take_tokens(min(4096, max(256, s_len))) if token_pool is not None else None
            session_seed = (args.seed * 1000003 + mode_idx * 10007 + sid * 97) & 0xFFFFFFFF
            tasks.append((mode, sid, p_len, s_len, o_len, mode_turns, p_toks, s_toks_list, fb_slice, session_seed))

        results = _run_mode_tasks(tasks)
        results.sort(key=lambda r: r[0])

        warmup_rows: list[dict] = []
        eval_rows: list[dict] = []
        total_input_lens: list[int] = []
        prefix_hit_ratios: list[float] = []
        for _sid, w_row, e_rows, in_lens, ratios in results:
            if w_row is not None:
                warmup_rows.append(w_row)
            eval_rows.extend(e_rows)
            total_input_lens.extend(in_lens)
            prefix_hit_ratios.extend(ratios)

        if warmup_rows:
            wp = master_dir / f"{mode}_warmup.jsonl"
            wn = write_jsonl(wp, warmup_rows)
            manifest_files[f"master/{wp.name}"] = {"rows": wn, "sha256": sha256_file(wp)}

        ep = master_dir / f"{mode}_eval.jsonl"
        en = write_jsonl(ep, eval_rows)
        manifest_files[f"master/{ep.name}"] = {"rows": en, "sha256": sha256_file(ep)}

        avg_in = round(sum(total_input_lens) / len(total_input_lens), 1) if total_input_lens else None
        avg_ratio = round(sum(prefix_hit_ratios) / len(prefix_hit_ratios), 4) if prefix_hit_ratios else 0.0
        verification_stats[mode] = {
            "target_prefix_len": p_len,
            "target_suffix_len": s_len,
            "target_input_len": p_len + s_len,
            "target_output_len": o_len,
            "turns": mode_turns,
            "verified_avg_input_tokens": avg_in,
            "verified_avg_prefix_ratio": avg_ratio,
        }
        print(
            f"[build] mode={mode:9s} sessions={args.max_sessions} turns={mode_turns} workers={workers} "
            f"avg_in={avg_in} prefix_ratio={avg_ratio:.4f}",
            file=sys.stderr,
        )

        if mode == "pure-p":
            pure_p_warmup_cache = warmup_rows
            pure_p_eval_cache = eval_rows
            pure_p_in_cache = avg_in
            pure_p_ratio_cache = avg_ratio

    # 直接由 pure-p 派生 colocated（前缀与前 decode_turns 轮后缀完全一致，仅输出长度设为 args.output_len）
    coloc_warmup_rows = list(pure_p_warmup_cache)
    coloc_eval_rows = [
        {
            "session_id": r["session_id"],
            "turn_id": r["turn_id"],
            "prompt": r["prompt"],
            "prefix_char_len": r.get("prefix_char_len", 0),
            "output_tokens": args.output_len,
        }
        for r in pure_p_eval_cache
        if int(r["turn_id"]) < decode_turns
    ]
    c_wp = master_dir / "colocated_warmup.jsonl"
    c_wn = write_jsonl(c_wp, coloc_warmup_rows)
    manifest_files[f"master/{c_wp.name}"] = {"rows": c_wn, "sha256": sha256_file(c_wp)}
    c_ep = master_dir / "colocated_eval.jsonl"
    c_en = write_jsonl(c_ep, coloc_eval_rows)
    manifest_files[f"master/{c_ep.name}"] = {"rows": c_en, "sha256": sha256_file(c_ep)}
    verification_stats["colocated"] = {
        "target_prefix_len": args.prefix_len,
        "target_suffix_len": args.suffix_len,
        "target_input_len": args.prefix_len + args.suffix_len,
        "target_output_len": args.output_len,
        "turns": decode_turns,
        "verified_avg_input_tokens": pure_p_in_cache,
        "verified_avg_prefix_ratio": pure_p_ratio_cache,
    }
    print(
        f"[build] mode=colocated sessions={args.max_sessions} turns={decode_turns} (derived from pure-p) "
        f"avg_in={pure_p_in_cache} prefix_ratio={pure_p_ratio_cache:.4f}",
        file=sys.stderr,
    )

    manifest = {
        "schema_version": 2,
        "source": args.source,
        "speed_bench_subset": args.speed_bench_subset if args.source == "speed-bench" else None,
        "speed_bench_category": args.speed_bench_category if args.source == "speed-bench" else None,
        "seed": args.seed,
        "tokenizer": str(args.tokenizer),
        "max_sessions": args.max_sessions,
        "turns_per_session": decode_turns,
        "pure_p_turns": pure_p_turns,
        "modes": verification_stats,
        "files": manifest_files,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[build] 完成！清单已写入 {manifest_path}", file=sys.stderr)
    return 0


def cmd_slice(args: argparse.Namespace) -> int:
    """按目标并发 C 切出该轮专用的 warmup.jsonl 与 eval.jsonl。

    特点：
      - 仅抽取 session_id < C 的独立会话，确保所有并发请求 100% 落在已预热会话池内；
      - 头部可选注入 run_tag，在不依赖 vLLM 专属 cache_salt 的情况下也能跨引擎防串缓存；
      - eval.jsonl 按 turn 轮转排布（S0_T0, S1_T0, ..., S_{C-1}_T0, S0_T1, ...），
        配合 vllm bench serve --disable-shuffle 保证同时在途的 C 条请求属于 C 个独立会话；
      - warmup.jsonl 支持 warmup_copies（如 DP=2 设 2），以 [S0, S0, S1, S1, ...] 交错发送
        引导双 DP rank 同时缓存前缀。
    """
    ds_dir = Path(args.dataset_dir)
    master_dir = ds_dir / "master"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # pure-p-tuned 复用 pure-p 主数据集，仅区分服务端调优档位
    src_mode = "pure-p" if args.mode == "pure-p-tuned" else args.mode
    run_prefix = f"[R={args.run_tag}] " if args.run_tag else ""
    warmup_src = master_dir / f"{src_mode}_warmup.jsonl"
    eval_src = master_dir / f"{src_mode}_eval.jsonl"
    if not eval_src.exists():
        raise FileNotFoundError(f"缺少主评测集：{eval_src}")

    # active_sessions 默认等于 concurrency（严格 1:1 多会话独立历史）；
    # 若显式设 active_sessions < concurrency，则以 K 个热前缀组承接 C 并发（便于避开单机 KV 墙单独看高并发算力上限）
    active_sessions = args.active_sessions if args.active_sessions and args.active_sessions > 0 else args.concurrency

    # 1) 切分 warmup.jsonl（cold-p 模式无预热集）
    warmup_count = 0
    if warmup_src.exists() and args.mode != "cold-p":
        selected_warmups: list[dict] = []
        with warmup_src.open("r", encoding="utf-8") as fh:
            for line in fh:
                obj = json.loads(line)
                if int(obj["session_id"]) < active_sessions:
                    selected_warmups.append(obj)
        selected_warmups.sort(key=lambda x: int(x["session_id"]))
        if len(selected_warmups) < active_sessions:
            raise ValueError(
                f"数据集最大会话数 ({len(selected_warmups)}) 小于所需活跃会话数 ({active_sessions})，"
                "请用更大的 --max-sessions 重新执行 build，或显式设置 --active-sessions。"
            )
        warmup_out_rows: list[dict] = []
        for obj in selected_warmups:
            for _ in range(args.warmup_copies):
                warmup_out_rows.append(
                    {
                        "prompt": run_prefix + obj["prompt"],
                        "output_tokens": 1,
                    }
                )
        warmup_count = write_jsonl(out_dir / "warmup.jsonl", warmup_out_rows)

    # 2) 切分 eval.jsonl（按 turn_id 外层、session_id 内层轮转排序）
    by_turn: dict[int, list[dict]] = {}
    max_sid_seen = -1
    with eval_src.open("r", encoding="utf-8") as fh:
        for line in fh:
            obj = json.loads(line)
            sid = int(obj["session_id"])
            tid = int(obj["turn_id"])
            if sid < active_sessions:
                max_sid_seen = max(max_sid_seen, sid)
                by_turn.setdefault(tid, []).append(obj)

    if max_sid_seen + 1 < active_sessions:
        raise ValueError(
            f"eval 集仅有 {max_sid_seen + 1} 个会话，小于活跃会话数 {active_sessions}。"
        )
    if len(by_turn) < args.turns and active_sessions >= args.concurrency:
        raise ValueError(
            f"eval 集仅有 {len(by_turn)} 轮，小于 --turns {args.turns}。"
        )

    total_eval_needed = args.concurrency * args.turns
    eval_out_rows: list[dict] = []
    avail_turns = sorted(by_turn.keys())
    if active_sessions >= args.concurrency:
        for tid in avail_turns[: args.turns]:
            rows_t = sorted(by_turn[tid], key=lambda x: int(x["session_id"]))
            for obj in rows_t:
                eval_out_rows.append(
                    {
                        "prompt": run_prefix + obj["prompt"],
                        "output_tokens": int(obj["output_tokens"]),
                    }
                )
    else:
        # K < C 共享热前缀池模式（已修复后缀串缓存 Bug）：
        # 从全量 eval_src 收集所有独立后缀，并在 72K/80K 共享前缀与后缀交界处插入唯一 [Q=idx]，
        # 确保共享前缀 100% 命中，而后缀 0% 串缓存（严格锁定 90% 命中率）。
        all_suffixes: list[tuple[str, int]] = []
        with eval_src.open("r", encoding="utf-8") as fh:
            for line in fh:
                obj = json.loads(line)
                pcl = int(obj.get("prefix_char_len", 0))
                suf = obj["prompt"][pcl:]
                all_suffixes.append((suf, int(obj["output_tokens"])))
        if not all_suffixes:
            raise ValueError(f"eval 集为空：{eval_src}")
        for idx in range(total_eval_needed):
            sid_slot = idx % active_sessions
            prefix_part = selected_warmups[sid_slot]["prompt"] if (warmup_src.exists() and args.mode != "cold-p") else ""
            suf_part, out_toks = all_suffixes[idx % len(all_suffixes)]
            boundary_tag = f"[Q={idx:04d}] "
            eval_out_rows.append(
                {
                    "prompt": run_prefix + prefix_part + boundary_tag + suf_part,
                    "output_tokens": out_toks,
                }
            )
    eval_count = write_jsonl(out_dir / "eval.jsonl", eval_out_rows)

    meta = {
        "mode": args.mode,
        "concurrency": args.concurrency,
        "active_sessions": active_sessions,
        "turns": args.turns,
        "warmup_copies": args.warmup_copies,
        "run_tag": args.run_tag,
        "warmup_prompts": warmup_count,
        "eval_prompts": eval_count,
    }
    (out_dir / "slice_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="构建 80K / 90% 多会话独立前缀压测集")
    sub = p.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("build", help="生成 master 数据集与 SHA-256 清单")
    pb.add_argument("--source", choices=["speed-bench", "local", "random"], required=True)
    pb.add_argument("--tokenizer", required=True, help="模型/tokenizer 目录（单测可用 __whitespace__）")
    pb.add_argument("--tokenizer-backend", choices=["auto", "whitespace"], default="auto")
    pb.add_argument("--speed-bench-subset", default="throughput_100k", help="nvidia/SPEED-Bench 子集名（默认 throughput_100k）")
    pb.add_argument("--speed-bench-category", default=None, help="可选领域过滤（如 coding / code / math）")
    pb.add_argument("--hf-cache-dir", default=None, help="HuggingFace 缓存目录")
    pb.add_argument("--local-corpus", default=None, help="--source local 时的语料文件或目录")
    pb.add_argument("--max-sessions", type=int, default=128, help="最大独立并发会话数（默认 128，覆盖 L600 1~128 并发）")
    pb.add_argument("--turns-per-session", type=int, default=3, help="Decode/混部每会话正式评测轮次")
    pb.add_argument("--pure-p-turns", type=int, default=None, help="pure-p 每会话轮次（默认 max(turns_per_session, 6)，提升小并发统计稳定性）")
    pb.add_argument("--prefix-len", type=int, default=72000, help="纯 P/混部 命中前缀长度（tokens）")
    pb.add_argument("--suffix-len", type=int, default=8000, help="纯 P/混部 新增后缀长度（tokens）")
    pb.add_argument("--decode-prefix-len", type=int, default=80000, help="纯 D 预热上下文长度（tokens）")
    pb.add_argument("--decode-suffix-len", type=int, default=64, help="纯 D 新增触发长度（tokens，建议 32~64）")
    pb.add_argument("--output-len", type=int, default=1024, help="Decode / 混部目标输出长度（tokens）")
    pb.add_argument("--workers", type=int, default=0, help="并行构建进程数（0=自动取核数 1/4 且上限 8，不抢占推理 CPU）")
    pb.add_argument("--seed", type=int, default=42)
    pb.add_argument("--out-dir", required=True)
    pb.set_defaults(func=cmd_build)

    ps = sub.add_parser("slice", help="按目标并发切分 warmup.jsonl 与 eval.jsonl")
    ps.add_argument("--dataset-dir", required=True)
    ps.add_argument("--mode", choices=["pure-p", "pure-p-tuned", "pure-d", "colocated", "cold-p"], required=True)
    ps.add_argument("--concurrency", type=int, required=True)
    ps.add_argument("--active-sessions", type=int, default=0, help="活跃独立前缀会话数（0=默认等于 concurrency，严格 1:1 隔离）")
    ps.add_argument("--turns", type=int, default=3)
    ps.add_argument("--warmup-copies", type=int, default=1, help="预热重复份数（DP=2 且并发≤16 建议设 2）")
    ps.add_argument("--run-tag", default="", help="防跨轮串缓存的唯一轮次标签")
    ps.add_argument("--out-dir", required=True)
    ps.set_defaults(func=cmd_slice)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
