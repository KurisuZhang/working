#!/usr/bin/env python3
import concurrent.futures
import http.client
import json
import os
import re
import statistics
import sys
import time
import urllib.request

PORT = int(os.environ.get("PORT", "26300"))
MODEL = os.environ.get("MODEL", "vllm")
QF = "/data/ningde/cache_code/LMCache-GPU/examples/offline_decoder/test_questions.txt"
LOG_FILE = "/root/pd/decoder_mooncake.log"

qs = [l.rstrip("\n") for l in open(QF, encoding="utf-8") if l.strip()]

def get_mkc_metrics():
    out = {}
    try:
        txt = urllib.request.urlopen("http://127.0.0.1:9003/metrics", timeout=3).read().decode()
        for line in txt.splitlines():
            for k in ("master_key_count", "master_exist_key_requests_total",
                      "master_batch_get_replica_list_items_total",
                      "master_get_replica_list_requests_total"):
                if line.startswith(k + " "):
                    out[k] = int(float(line.split()[1]))
    except Exception:
        pass
    return out

def get_vllm_preemptions():
    try:
        txt = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=3).read().decode()
        total = 0.0
        max_kv = 0.0
        for line in txt.splitlines():
            if line.startswith("vllm:num_preemptions"):
                total += float(line.split()[-1])
            elif line.startswith("vllm:kv_cache_usage_perc") or line.startswith("vllm:gpu_cache_usage_perc"):
                max_kv = max(max_kv, float(line.split()[-1]))
        return total, max_kv
    except Exception:
        return -1.0, -1.0

def log_size():
    try:
        return os.path.getsize(LOG_FILE)
    except Exception:
        return 0

def parse_log_since(offset):
    hits = []
    retrieves = []
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(offset)
            data = f.read().decode("utf-8", errors="ignore")
        for m in re.finditer(r"Total tokens (\d+), Inference Engine computed tokens: (\d+), LMCache hit tokens: (\d+), need to load: (\d+)", data):
            hits.append((int(m.group(1)), int(m.group(3)), int(m.group(4))))
        for m in re.finditer(r"Retrieved (\d+) out of (\d+) required tokens.*size: ([0-9.]+) gb, cost ([0-9.]+) ms, throughput: ([0-9.]+) GB/s", data):
            retrieves.append((int(m.group(1)), int(m.group(2)), float(m.group(3)), float(m.group(4)), float(m.group(5))))
    except Exception:
        pass
    return hits, retrieves

def run_one(prompt, max_tokens=256, ignore_eos=True):
    payload = json.dumps({
        "model": MODEL,
        "prompt": prompt,
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "ignore_eos": ignore_eos,
        "stream_options": {"include_usage": True},
    }).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=600)
    t0 = time.perf_counter()
    conn.request("POST", "/v1/completions", body=payload, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    if resp.status != 200:
        err = resp.read().decode("utf-8", errors="ignore")
        conn.close()
        return {"ok": False, "error": f"HTTP {resp.status}: {err[:200]}"}

    token_times = []
    prompt_tokens = 0
    completion_tokens = 0
    chunks_text = 0
    while True:
        line = resp.readline()
        if not line:
            break
        line = line.strip()
        if not line or not line.startswith(b"data:"):
            continue
        data_str = line[5:].strip()
        if data_str == b"[DONE]":
            continue
        try:
            obj = json.loads(data_str)
        except Exception:
            continue
        choices = obj.get("choices") or []
        if choices and choices[0].get("text"):
            token_times.append(time.perf_counter())
            chunks_text += 1
        u = obj.get("usage")
        if u:
            prompt_tokens = u.get("prompt_tokens", prompt_tokens)
            completion_tokens = u.get("completion_tokens", completion_tokens)
    t_end = time.perf_counter()
    conn.close()

    if not token_times:
        return {"ok": False, "error": "no tokens received"}
    ttft = token_times[0] - t0
    e2e = t_end - t0
    itls = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, len(token_times))]
    gen_toks = completion_tokens if completion_tokens > 0 else len(token_times)
    decode_time = max(token_times[-1] - token_times[0], 1e-6)
    tpot_ms = (decode_time / max(gen_toks - 1, 1)) * 1000.0
    return {
        "ok": True,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": gen_toks,
        "chunks": chunks_text,
        "ttft_ms": ttft * 1000.0,
        "e2e_s": e2e,
        "tpot_ms": tpot_ms,
        "decode_tps": max(gen_toks - 1, 1) / decode_time,
        "itls": itls,
    }

def pct(arr, p):
    if not arr:
        return 0.0
    s = sorted(arr)
    idx = min(int(len(s) * p / 100.0), len(s) - 1)
    return s[idx]

def run_batch(label, prompts, max_tokens=256, ignore_eos=True):
    off = log_size()
    m0 = get_mkc_metrics()
    p0, _ = get_vllm_preemptions()
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(prompts)) as ex:
        futs = [ex.submit(run_one, p, max_tokens, ignore_eos) for p in prompts]
        res = [f.result() for f in futs]
    wall = time.perf_counter() - t0
    m1 = get_mkc_metrics()
    p1, kv_now = get_vllm_preemptions()
    hits, retrieves = parse_log_since(off)

    ok_res = [r for r in res if r.get("ok")]
    fail_cnt = len(res) - len(ok_res)
    all_itls = [x for r in ok_res for x in r["itls"]]
    tot_in = sum(r["prompt_tokens"] for r in ok_res)
    tot_out = sum(r["completion_tokens"] for r in ok_res)
    mean_ttft = statistics.mean(r["ttft_ms"] for r in ok_res) if ok_res else 0
    p95_ttft = pct([r["ttft_ms"] for r in ok_res], 95)
    mean_tpot = statistics.mean(r["tpot_ms"] for r in ok_res) if ok_res else 0
    p50_itl = pct(all_itls, 50)
    p95_itl = pct(all_itls, 95)
    p99_itl = pct(all_itls, 99)
    sys_out_tps = tot_out / wall if wall > 0 else 0
    # Pure decode window (after median/mean TTFT or sum of per-req decode tps for concurrent steady state)
    steady_decode_tps = sum(r["decode_tps"] for r in ok_res)

    hit_sum = sum(h[1] for h in hits)
    tot_log_in = sum(h[0] for h in hits)
    hit_pct = (hit_sum / tot_log_in * 100.0) if tot_log_in else 0.0
    ret_ms_sum = sum(r[3] for r in retrieves)
    ret_gb_sum = sum(r[2] for r in retrieves)
    ret_bw = (ret_gb_sum / (ret_ms_sum / 1000.0)) if ret_ms_sum > 0 else 0.0
    d_mkc_items = m1.get("master_batch_get_replica_list_items_total", 0) - m0.get("master_batch_get_replica_list_items_total", 0)
    d_mkc_exist = m1.get("master_exist_key_requests_total", 0) - m0.get("master_exist_key_requests_total", 0)
    d_preempt = (p1 - p0) if (p0 >= 0 and p1 >= 0) else -1

    row = {
        "label": label, "C": len(prompts), "fail": fail_cnt,
        "tot_in": tot_in, "tot_out": tot_out, "wall_s": round(wall, 3),
        "mean_ttft_ms": round(mean_ttft, 1), "p95_ttft_ms": round(p95_ttft, 1),
        "mean_tpot_ms": round(mean_tpot, 2),
        "p50_itl_ms": round(p50_itl, 2), "p95_itl_ms": round(p95_itl, 2), "p99_itl_ms": round(p99_itl, 2),
        "e2e_out_tps": round(sys_out_tps, 1), "e2e_out_per_card": round(sys_out_tps / 8.0, 2),
        "decode_only_tps": round(steady_decode_tps, 1), "decode_only_per_card": round(steady_decode_tps / 8.0, 2),
        "lmc_hit_tok": hit_sum, "lmc_hit_pct": round(hit_pct, 2),
        "ret_gb": round(ret_gb_sum, 4), "ret_ms": round(ret_ms_sum, 1), "ret_gbps": round(ret_bw, 2),
        "mkc_get_items": d_mkc_items, "mkc_exist": d_mkc_exist, "d_preempt": d_preempt,
    }
    print(json.dumps(row, ensure_ascii=False), flush=True)
    return row

def mk_prompt(qidx, perturb=False):
    q = qs[qidx - 1]
    if perturb:
        q = " " + q
    return f"<|user|>\n{q}\n<|assistant|>\n"

mode = sys.argv[1] if len(sys.argv) > 1 else "part1"

if mode == "part1":
    print("=== SUITE 1: Single-req COLD Mooncake pull scaling (Q4,Q7,Q10,Q13,Q16,Q19, max_tokens=256) ===", flush=True)
    for qid in [4, 7, 10, 13, 16, 19]:
        run_batch(f"cold_mkc_Q{qid}", [mk_prompt(qid)], max_tokens=256, ignore_eos=True)

    print("=== SUITE 2: 3-way TTFT/Decode comparison on Q19 (15.6K) & Q20 (16.4K) ===", flush=True)
    run_batch("warm_cpu_Q19", [mk_prompt(19)], max_tokens=256, ignore_eos=True)
    run_batch("nocache_prefill_Q19", [mk_prompt(19, perturb=True)], max_tokens=256, ignore_eos=True)
    run_batch("warm_cpu_Q20", [mk_prompt(20)], max_tokens=256, ignore_eos=True)
    run_batch("nocache_prefill_Q20", [mk_prompt(20, perturb=True)], max_tokens=256, ignore_eos=True)

    print("=== SUITE 3: C=8 ALL-COLD Mooncake concurrent pull+decode (8 untouched Q6,9,11,12,14,15,17,18) ===", flush=True)
    cold8_ids = [6, 9, 11, 12, 14, 15, 17, 18]
    run_batch("cold_mkc_C8_8distinct", [mk_prompt(i) for i in cold8_ids], max_tokens=256, ignore_eos=True)
    run_batch("warm_cpu_C8_8distinct", [mk_prompt(i) for i in cold8_ids], max_tokens=256, ignore_eos=True)

elif mode == "part2":
    print("=== SUITE 4A: 16K Pure-D Concurrency Sweep (Q20, 16388 in / 512 out, 99.98% offline KV hit) ===", flush=True)
    for c in [1, 4, 8, 16, 24]:
        run_batch(f"Q20_16K_C{c}", [mk_prompt(20)] * c, max_tokens=512, ignore_eos=True)

    print("=== SUITE 4B: 3.5K High-Concurrency Decode Sweep (Q5, 3563 in / 512 out, 86.2% offline KV hit) ===", flush=True)
    for c in [1, 8, 16, 32, 48, 64]:
        run_batch(f"Q5_3.5K_C{c}", [mk_prompt(5)] * c, max_tokens=512, ignore_eos=True)
