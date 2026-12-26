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
QF = "/data/ningde/cache_code/LMCache-GPU/examples/offline_decoder/test_questions.txt"
LOG_FILE = "/root/pd/decoder_mooncake.log"
qs = [l.rstrip("\n") for l in open(QF, encoding="utf-8") if l.strip()]

def mk_prompt(qidx, perturb=False):
    q = qs[qidx - 1]
    if perturb:
        q = " " + q
    return f"<|user|>\n{q}\n<|assistant|>\n"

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
    pt = ct = 0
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
    t_end = time.perf_counter()
    conn.close()
    itls = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, len(token_times))]
    gen = ct if ct > 0 else len(token_times)
    dt = max(token_times[-1] - token_times[0], 1e-6) if len(token_times) >= 2 else 1e-6
    return {
        "ok": True, "tag": tag, "pt": pt, "ct": gen,
        "ttft_ms": (token_times[0] - t0) * 1000.0 if token_times else 0,
        "tpot_ms": (dt / max(gen - 1, 1)) * 1000.0,
        "e2e_s": t_end - t0,
        "itls": itls,
    }

def pct(arr, p):
    if not arr:
        return 0.0
    s = sorted(arr)
    return s[min(int(len(s) * p / 100.0), len(s) - 1)]

def summarize(name, results, log_off):
    bg = [r for r in results if r.get("ok") and r["tag"] == "bg"]
    inj = [r for r in results if r.get("ok") and r["tag"] == "inj"]
    fails = [r for r in results if not r.get("ok")]
    bg_itls = [x for r in bg for x in r["itls"]]
    top_spikes = sorted(bg_itls, reverse=True)[:10]
    stalls_200 = sum(1 for x in bg_itls if x >= 200.0)
    stalls_500 = sum(1 for x in bg_itls if x >= 500.0)
    stalls_1000 = sum(1 for x in bg_itls if x >= 1000.0)

    with open(LOG_FILE, "rb") as f:
        f.seek(log_off)
        log_txt = f.read().decode("utf-8", errors="ignore")
    rets = re.findall(r"Retrieved (\d+) out of (\d+) required tokens.*size: ([0-9.]+) gb, cost ([0-9.]+) ms", log_txt)
    ret_16k_ms = [float(x[3]) for x in rets if int(x[0]) >= 15000]

    out = {
        "scenario": name,
        "fail": len(fails),
        "bg_C": len(bg),
        "bg_mean_tpot_ms": round(statistics.mean(r["tpot_ms"] for r in bg), 2),
        "bg_p50_itl_ms": round(pct(bg_itls, 50), 2),
        "bg_p95_itl_ms": round(pct(bg_itls, 95), 2),
        "bg_p99_itl_ms": round(pct(bg_itls, 99), 2),
        "bg_max_itl_ms": round(max(bg_itls) if bg_itls else 0, 1),
        "bg_stalls_ge200ms": stalls_200,
        "bg_stalls_ge500ms": stalls_500,
        "bg_stalls_ge1000ms": stalls_1000,
        "bg_top5_itls_ms": [round(x, 1) for x in top_spikes[:5]],
        "inj_count": len(inj),
        "inj_mean_ttft_ms": round(statistics.mean(r["ttft_ms"] for r in inj), 1) if inj else 0,
        "inj_16k_retrieve_ms_list": [round(x, 1) for x in ret_16k_ms],
    }
    print(json.dumps(out, ensure_ascii=False), flush=True)

print("=== EXP C0: Clean Baseline (8x Q5 512 out, NO staggered arrivals) ===", flush=True)
off = os.path.getsize(LOG_FILE)
with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
    futs = [ex.submit(run_stream, mk_prompt(5), 512, 0.0, "bg") for _ in range(8)]
    summarize("C0_clean_8xQ5", [f.result() for f in futs], off)

print("=== EXP C1: 8x Q5 active Decode + 5 staggered 16K OFFLINE-KV Q20 injections (t=4,7,10,13,16s) ===", flush=True)
off = os.path.getsize(LOG_FILE)
with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
    futs = [ex.submit(run_stream, mk_prompt(5), 512, 0.0, "bg") for _ in range(8)]
    for t_inj in [4.0, 7.0, 10.0, 13.0, 16.0]:
        futs.append(ex.submit(run_stream, mk_prompt(20), 64, t_inj, "inj"))
    summarize("C1_stagger_16K_offlineKV", [f.result() for f in futs], off)

print("=== EXP C2: 8x Q5 active Decode + 5 staggered 16K 0%-HIT LIVE-PREFILL Q20 injections (t=4,7,10,13,16s) ===", flush=True)
off = os.path.getsize(LOG_FILE)
with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
    futs = [ex.submit(run_stream, mk_prompt(5), 512, 0.0, "bg") for _ in range(8)]
    for t_inj in [4.0, 7.0, 10.0, 13.0, 16.0]:
        futs.append(ex.submit(run_stream, mk_prompt(20, perturb=True), 64, t_inj, "inj"))
    summarize("C2_stagger_16K_livePrefill", [f.result() for f in futs], off)
