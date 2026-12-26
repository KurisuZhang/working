#!/usr/bin/env python3
"""按题号测试离线 KV 命中（92 环境）。"""
import json
import os
import sys
import time
import urllib.request

PORT = sys.argv[1] if len(sys.argv) > 1 else "26300"
IDS = [int(x) for x in sys.argv[2].split(",")] if len(sys.argv) > 2 else [3, 5, 8]
BASE = f"http://127.0.0.1:{PORT}"

QF = os.environ.get(
    "QF",
    "/data/ningde/cache_code/LMCache-GPU/examples/offline_decoder/test_questions.txt",
)
MODEL = os.environ.get("MODEL", "vllm")

qs = [l.rstrip("\n") for l in open(QF, encoding="utf-8") if l.strip()]
print(f"题库: {QF}  共 {len(qs)} 题\n")


def ask(prompt, mt=64):
    body = json.dumps({"model": MODEL, "prompt": prompt, "max_tokens": mt,
                       "temperature": 0, "stream": False}).encode()
    req = urllib.request.Request(f"{BASE}/v1/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=1800) as r:
        d = json.load(r)
    dt = time.perf_counter() - t0
    u = d.get("usage", {})
    return (d["choices"][0].get("text") or "", u.get("prompt_tokens", 0),
            u.get("completion_tokens", 0), dt)


for i in IDS:
    if i > len(qs):
        print(f"=== Q{i} 超出题库范围 ===")
        continue
    q = qs[i - 1]
    prompt = f"<|user|>\n{q}\n<|assistant|>\n"
    try:
        txt, pt, ct, dt = ask(prompt)
        print(f"=== Q{i} ({len(q)} 字符) ===")
        print(f"  prompt_tokens={pt}  out={ct}  {dt:.1f}s")
        print(f"  答: {txt[:200]!r}")
        print()
    except Exception as e:  # noqa: BLE001
        print(f"=== Q{i} === ERROR {type(e).__name__}: {str(e)[:140]}\n")
