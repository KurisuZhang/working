import concurrent.futures, http.client, json, os, re, statistics, sys, threading, time, urllib.request

PORT = 26300
MODEL = "vllm"
LOG = "/tmp/decoder_sprint_1024_bs64.log"
QF = "/data/ningde/cache_code/LMCache-GPU/examples/offline_decoder/test_questions.txt"
QS = [l.rstrip("\n") for l in open(QF, encoding="utf-8") if l.strip()]

def mk_prompt(qidx):
    return f"<|user|>\n{QS[qidx-1]}\n<|assistant|>\n"

def get_mkc_items():
    try:
        txt = urllib.request.urlopen("http://127.0.0.1:9003/metrics", timeout=3).read().decode()
        for l in txt.splitlines():
            if l.startswith("master_batch_get_replica_list_items_total "):
                return int(float(l.split()[1]))
    except Exception:
        pass
    return -1

def get_vllm_metrics():
    out = {"preempt": 0.0, "drafts": 0.0, "draft_tok": 0.0, "acc_tok": 0.0, "kv_perc": 0.0}
    try:
        txt = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=3).read().decode()
        for l in txt.splitlines():
            if l.startswith("#"):
                continue
            if l.startswith("vllm:num_preemptions_total"):
                out["preempt"] += float(l.split()[-1])
            elif l.startswith("vllm:spec_decode_num_drafts_total"):
                out["drafts"] += float(l.split()[-1])
            elif l.startswith("vllm:spec_decode_num_draft_tokens_total"):
                out["draft_tok"] += float(l.split()[-1])
            elif l.startswith("vllm:spec_decode_num_accepted_tokens_total"):
                out["acc_tok"] += float(l.split()[-1])
            elif l.startswith("vllm:kv_cache_usage_perc"):
                out["kv_perc"] = max(out["kv_perc"], float(l.split()[-1]) * 100.0)
    except Exception:
        pass
    return out

def run_one(prompt, max_tokens=512):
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
        return {"ok": False, "error": f"HTTP {resp.status}: {err[:120]}"}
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
            cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", cached) or cached
    t_end = time.perf_counter()
    conn.close()
    if not token_times:
        return {"ok": False, "error": "no tokens"}
    itls = [(token_times[i] - token_times[i - 1]) * 1000.0 for i in range(1, len(token_times))]
    gen = ct if ct > 0 else len(token_times)
    dt = max(token_times[-1] - token_times[0], 1e-6) if len(token_times) >= 2 else 1e-6
    return {
        "ok": True, "pt": pt, "ct": gen, "cached": cached,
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

def run_point(label, prompt, c, max_tokens=512):
    off = os.path.getsize(LOG)
    m0 = get_mkc_items()
    v0 = get_vllm_metrics()
    kv_samples = [v0["kv_perc"]]
    stop_evt = threading.Event()
    def poll_kv():
        while not stop_evt.is_set():
            kv_samples.append(get_vllm_metrics()["kv_perc"])
            stop_evt.wait(1.0)
    th = threading.Thread(target=poll_kv, daemon=True)
    th.start()
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=c) as ex:
        res = [f.result() for f in [ex.submit(run_one, prompt, max_tokens) for _ in range(c)]]
    wall = time.perf_counter() - t0
    stop_evt.set()
    th.join(timeout=2)
    m1 = get_mkc_items()
    v1 = get_vllm_metrics()
    with open(LOG, "rb") as f:
        f.seek(off)
        ltxt = f.read().decode("utf-8", errors="ignore")
    kv_peaks = [float(x) for x in re.findall(r"TTCU KV cache usage: ([0-9.]+)%", ltxt)]
    peak_kv = round(max(kv_peaks + kv_samples), 1)

    ok = [r for r in res if r.get("ok")]
    all_itls = [x for r in ok for x in r["itls"]]
    tot_out = sum(r["ct"] for r in ok)
    e2e_tps = tot_out / wall if wall > 0 else 0
    dec_tps = sum(r["decode_tps"] for r in ok)

    dd = v1["drafts"] - v0["drafts"]
    ddt = v1["draft_tok"] - v0["draft_tok"]
    dat = v1["acc_tok"] - v0["acc_tok"]
    acc_len = 1.0 + (dat / dd) if dd > 0 else 1.0
    acc_pct = (dat / ddt * 100.0) if ddt > 0 else 0.0

    print(json.dumps({
        "label": label, "C": c, "fail": c - len(ok), "wall_s": round(wall, 3),
        "mean_ttft_ms": round(statistics.mean(r["ttft_ms"] for r in ok), 1) if ok else 0,
        "p95_ttft_ms": round(pct([r["ttft_ms"] for r in ok], 95), 1) if ok else 0,
        "mean_tpot_ms": round(statistics.mean(r["tpot_ms"] for r in ok), 2) if ok else 0,
        "p50_step_itl_ms": round(pct(all_itls, 50), 2),
        "p95_step_itl_ms": round(pct(all_itls, 95), 2),
        "p99_step_itl_ms": round(pct(all_itls, 99), 2),
        "e2e_out_tps": round(e2e_tps, 1), "e2e_per_card": round(e2e_tps / 8.0, 2),
        "decode_only_tps": round(dec_tps, 1), "decode_per_card": round(dec_tps / 8.0, 2),
        "acc_len": round(acc_len, 2), "draft_acc_pct": round(acc_pct, 1),
        "mkc_get_items": m1 - m0, "peak_kv_pct": peak_kv,
        "d_preempt": round(v1["preempt"] - v0["preempt"], 1),
    }, ensure_ascii=False), flush=True)

mode = sys.argv[1] if len(sys.argv) > 1 else "q5"
if mode == "q5":
    print("=== SPRINT 1024+BS64 SWEEP 1: 3.5K Q5 (3,563 in / 512 out, C=1,16,32,64,96,128,192,256) ===", flush=True)
    for c in [1, 16, 32, 64, 96, 128, 192, 256]:
        run_point(f"SPRINT_Q5_3.5K_C{c}", mk_prompt(5), c, max_tokens=512)
elif mode == "q20":
    print("=== SPRINT 1024+BS64 SWEEP 2: 16K Q20 (16,388 in / 512 out, C=1,8,32,64,96,128,192,256) ===", flush=True)
    for c in [1, 8, 32, 64, 96, 128, 192, 256]:
        run_point(f"SPRINT_Q20_16K_C{c}", mk_prompt(20), c, max_tokens=512)
