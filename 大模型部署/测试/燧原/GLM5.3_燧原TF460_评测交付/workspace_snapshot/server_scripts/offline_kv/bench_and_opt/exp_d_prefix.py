#!/usr/bin/env python3
import concurrent.futures
import http.client
import json
import os
import re
import statistics
import time
import urllib.request

PORT = 26300
MODEL = "vllm"
LOG = "/tmp/decoder_exp_bd.log"
QF = "/data/ningde/cache_code/LMCache-GPU/examples/offline_decoder/test_questions.txt"
qs = [l.rstrip("\n") for l in open(QF, encoding="utf-8") if l.strip()]

def mk_prompt(qidx):
    return f"<|user|>\n{qs[qidx - 1]}\n<|assistant|>\n"

def get_mkc_items():
    try:
        txt = urllib.request.urlopen("http://127.0.0.1:9003/metrics", timeout=3).read().decode()
        for l in txt.splitlines():
            if l.startswith("master_batch_get_replica_list_items_total "):
                return int(float(l.split()[1]))
    except Exception:
        pass
    return -1

def get_vllm_stats():
    try:
        txt = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=3).read().decode()
        pre = 0.0
        kv = 0.0
        for l in txt.splitlines():
            if l.startswith("vllm:num_preemptions"):
                pre += float(l.split()[-1])
            elif l.startswith("vllm:kv_cache_usage_perc") or l.startswith("vllm:gpu_cache_usage_perc"):
                kv = max(kv, float(l.split()[-1]))
        return pre, kv
    except Exception:
        return -1.0, -1.0

def run_stream(prompt, max_tokens=512, delay_s=0.0, tag="bg"):
    if delay_s > 0:
        time.sleep(delay_s)
    payload = json.dumps({
        "model": MODEL, "prompt": prompt, "max_tokens": max_tokens,
        "temperature": 0, "stream": True, "ignore_eos": True,
        "stream_options": {"include_usage": True},
    }).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=600)
    t0 = time.perf_counter()
    conn.request("POST", "/v1/completions", body=payload, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    if resp.status != 200:
        err = resp.read().decode("utf-8", errors="ignore")
        conn.close()
        return {"ok": False, "tag": tag, "error": f"HTTP {resp.status}: {err[:120]}"}
    token_times = []
    pt = ct = cached = 0
    while True:
        line = resp.readline()
        if not line:
            break
        line = line.strip()
        if not line or not line.startswith(b"data:"):
            continue
        ds = line[5:].strip()
        if ds == b"[DONE]":
            continue
        try:
            obj = json.loads(ds)
        except Exception:
            continue
        ch = obj.get("choices") or []
        if ch and ch[0].get("text"):
            token_times.append(time.perf_counter())
        u = obj.get("usage")
        if u:
            pt = u.get("prompt_tokens", pt)
            ct = u.get("completion_tokens", ct)
            det = u.get("prompt_tokens_details") or {}
            cached = det.get("cached_tokens", 0) or 0
    t_end = time.perf_counter()
    conn.close()
    if not token_times:
        return {"ok": False, "tag": tag, "error": "no tokens"}
    itls = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, len(token_times))]
    gen = ct if ct > 0 else len(token_times)
    dt = max(token_times[-1] - token_times[0], 1e-6) if len(token_times) >= 2 else 1e-6
    return {
        "ok": True, "tag": tag, "pt": pt, "ct": gen, "cached": cached,
        "ttft_ms": (token_times[0] - t0) * 1000.0,
        "tpot_ms": (dt / max(gen - 1, 1)) * 1000.0,
        "decode_tps": max(gen - 1, 1) / dt,
        "e2e_s": t_end - t0, "itls": itls,
    }

def pct(arr, p):
    if not arr:
        return 0.0
    s = sorted(arr)
    return s[min(int(len(s) * p / 100.0), len(s) - 1)]

def run_sweep_point(label, prompt, c, max_tokens=512):
    off = os.path.getsize(LOG)
    m0 = get_mkc_items()
    p0, _ = get_vllm_stats()
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=c) as ex:
        res = [f.result() for f in [ex.submit(run_stream, prompt, max_tokens) for _ in range(c)]]
    wall = time.perf_counter() - t0
    m1 = get_mkc_items()
    p1, _ = get_vllm_stats()
    with open(LOG, "rb") as f:
        f.seek(off)
        log_txt = f.read().decode("utf-8", errors="ignore")
    hits = re.findall(r"Total tokens (\d+), Inference Engine computed tokens: (\d+), LMCache hit tokens: (\d+), need to load: (\d+)", log_txt)
    kv_peaks = [float(x) for x in re.findall(r"TTCU KV cache usage: ([0-9.]+)%", log_txt)]

    ok = [r for r in res if r.get("ok")]
    all_itls = [x for r in ok for x in r["itls"]]
    tot_out = sum(r["ct"] for r in ok)
    e2e_tps = tot_out / wall if wall > 0 else 0
    dec_tps = sum(r["decode_tps"] for r in ok)
    vllm_cached_sum = sum(int(h[1]) for h in hits)
    need_load_sum = sum(int(h[3]) for h in hits)
    print(json.dumps({
        "label": label, "C": c, "fail": c - len(ok), "wall_s": round(wall, 3),
        "mean_ttft_ms": round(statistics.mean(r["ttft_ms"] for r in ok), 1),
        "p95_ttft_ms": round(pct([r["ttft_ms"] for r in ok], 95), 1),
        "mean_tpot_ms": round(statistics.mean(r["tpot_ms"] for r in ok), 2),
        "p50_itl_ms": round(pct(all_itls, 50), 2),
        "p95_itl_ms": round(pct(all_itls, 95), 2),
        "p99_itl_ms": round(pct(all_itls, 99), 2),
        "e2e_out_tps": round(e2e_tps, 1), "e2e_per_card": round(e2e_tps / 8.0, 2),
        "decode_only_tps": round(dec_tps, 1), "decode_per_card": round(dec_tps / 8.0, 2),
        "vllm_hbm_cached_tok": vllm_cached_sum, "lmc_need_load_tok": need_load_sum,
        "mkc_get_items": m1 - m0, "peak_kv_pct": max(kv_peaks) if kv_peaks else -1,
        "d_preempt": round(p1 - p0, 1) if p0 >= 0 else -1,
    }, ensure_ascii=False), flush=True)

print("--- EXP D1: 16K Q20 Shared-Prefix Sweep C=1,8,16,24,32,48,64 (512 out, with --enable-prefix-caching) ---", flush=True)
for c in [1, 8, 16, 24, 32, 48, 64]:
    run_sweep_point(f"D1_Q20_16K_pc_C{c}", mk_prompt(20), c, max_tokens=512)

print("--- EXP D2: Staggered 16K Q20 injection during 8x Q5 Decode (after warmup, verifying 0 stalls!) ---", flush=True)
# Warmup Q5 once so Q5 is also in HBM prefix cache
run_stream(mk_prompt(5), max_tokens=16)
off = os.path.getsize(LOG)
m0 = get_mkc_items()
with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
    futs = [ex.submit(run_stream, mk_prompt(5), 512, 0.0, "bg") for _ in range(8)]
    for t_inj in [4.0, 7.0, 10.0, 13.0, 16.0]:
        futs.append(ex.submit(run_stream, mk_prompt(20), 64, t_inj, "inj"))
    res = [f.result() for f in futs]
m1 = get_mkc_items()
bg = [r for r in res if r.get("ok") and r["tag"] == "bg"]
inj = [r for r in res if r.get("ok") and r["tag"] == "inj"]
bg_itls = [x for r in bg for x in r["itls"]]
print(json.dumps({
    "scenario": "D2_stagger_16K_with_prefix_cache",
    "fail": len(res) - len(bg) - len(inj),
    "bg_mean_tpot_ms": round(statistics.mean(r["tpot_ms"] for r in bg), 2),
    "bg_p50_itl_ms": round(pct(bg_itls, 50), 2),
    "bg_p95_itl_ms": round(pct(bg_itls, 95), 2),
    "bg_p99_itl_ms": round(pct(bg_itls, 99), 2),
    "bg_max_itl_ms": round(max(bg_itls), 1),
    "bg_stalls_ge200ms": sum(1 for x in bg_itls if x >= 200.0),
    "bg_stalls_ge1000ms": sum(1 for x in bg_itls if x >= 1000.0),
    "inj_mean_ttft_ms": round(statistics.mean(r["ttft_ms"] for r in inj), 1),
    "mkc_get_items": m1 - m0,
}, ensure_ascii=False), flush=True)

print("--- EXP D3: 2-tier HBM + Mooncake handoff on fresh Q18 (14.7K) ---", flush=True)
for run_no in [1, 2]:
    off = os.path.getsize(LOG)
    m0 = get_mkc_items()
    r = run_stream(mk_prompt(18), max_tokens=32)
    m1 = get_mkc_items()
    with open(LOG, "rb") as f:
        f.seek(off)
        log_txt = f.read().decode("utf-8", errors="ignore")
    h = re.findall(r"Total tokens (\d+), Inference Engine computed tokens: (\d+), LMCache hit tokens: (\d+), need to load: (\d+)", log_txt)
    print(json.dumps({
        "run": f"D3_Q18_run{run_no}", "pt": r["pt"], "ttft_ms": round(r["ttft_ms"], 1),
        "mkc_get_items": m1 - m0, "hit_line": h,
    }, ensure_ascii=False), flush=True)
