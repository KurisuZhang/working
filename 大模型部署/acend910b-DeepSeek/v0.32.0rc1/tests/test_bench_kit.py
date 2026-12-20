"""FILE: test_bench_kit.py —— 验证 bench-kit 数据集切片、指标解析、压测干跑、PD 推算与 6 图渲染。

运行：python3 -B -m unittest discover -s tests -v
"""

from __future__ import annotations

import csv
import dataclasses
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "bench-kit"

sys.path.insert(0, str(KIT))
import analyze_and_plot as ap  # noqa: E402
import build_dataset as bd  # noqa: E402
import metrics_probe as mp  # noqa: E402
import sglang_bench_adapter as sba  # noqa: E402


SAMPLE_METRICS_BEFORE = """\
# HELP vllm:prefix_cache_hits_total Hits
vllm:prefix_cache_hits_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 100000.0
vllm:prefix_cache_hits_total{engine="1",model_name="deepseek-v4.1-flash-1017"} 100000.0
vllm:prefix_cache_queries_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 110000.0
vllm:prefix_cache_queries_total{engine="1",model_name="deepseek-v4.1-flash-1017"} 110000.0
vllm:prompt_tokens_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 100000.0
vllm:prompt_tokens_total{engine="1",model_name="deepseek-v4.1-flash-1017"} 100000.0
vllm:spec_decode_num_drafts_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 1000.0
vllm:spec_decode_num_draft_tokens_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 5000.0
vllm:spec_decode_num_accepted_tokens_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 2250.0
vllm:num_requests_running{engine="0",model_name="deepseek-v4.1-flash-1017"} 0.0
vllm:num_requests_waiting{engine="0",model_name="deepseek-v4.1-flash-1017"} 0.0
vllm:kv_cache_usage_perc{engine="0",model_name="deepseek-v4.1-flash-1017"} 0.12
vllm:kv_cache_usage_perc{engine="1",model_name="deepseek-v4.1-flash-1017"} 0.10
"""

SAMPLE_METRICS_AFTER = """\
vllm:prefix_cache_hits_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 460000.0
vllm:prefix_cache_hits_total{engine="1",model_name="deepseek-v4.1-flash-1017"} 460000.0
vllm:prefix_cache_queries_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 510000.0
vllm:prefix_cache_queries_total{engine="1",model_name="deepseek-v4.1-flash-1017"} 510000.0
vllm:prompt_tokens_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 500000.0
vllm:prompt_tokens_total{engine="1",model_name="deepseek-v4.1-flash-1017"} 480000.0
vllm:spec_decode_num_drafts_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 2000.0
vllm:spec_decode_num_draft_tokens_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 10000.0
vllm:spec_decode_num_accepted_tokens_total{engine="0",model_name="deepseek-v4.1-flash-1017"} 4500.0
vllm:num_requests_running{engine="0",model_name="deepseek-v4.1-flash-1017"} 0.0
vllm:num_requests_waiting{engine="0",model_name="deepseek-v4.1-flash-1017"} 0.0
vllm:kv_cache_usage_perc{engine="0",model_name="deepseek-v4.1-flash-1017"} 0.48
vllm:kv_cache_usage_perc{engine="1",model_name="deepseek-v4.1-flash-1017"} 0.44
"""


class BenchKitTest(unittest.TestCase):
    def test_shell_syntax(self):
        for sh in ("run_bench_suite.sh", "run_l600_sglang.example.sh", "init_l600_sglang.sh"):
            r = subprocess.run(["bash", "-n", str(KIT / sh)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{sh}: {r.stderr}")

    def test_dataset_build_and_slice_exact_90pct_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            corpus = tmp_p / "corpus.txt"
            # 构造足够丰富的真实风格英文语料
            corpus.write_text(
                "\n\n".join(
                    f"Module {i} implements distributed KV cache routing and speculative decoding verification for layer {i % 40}."
                    for i in range(600)
                ),
                encoding="utf-8",
            )
            ds_dir = tmp_p / "ds_local"
            rc = bd.main([
                "build",
                "--source", "local",
                "--local-corpus", str(corpus),
                "--tokenizer", "__whitespace__",
                "--tokenizer-backend", "whitespace",
                "--max-sessions", "6",
                "--turns-per-session", "3",
                "--prefix-len", "900",
                "--suffix-len", "100",
                "--decode-prefix-len", "1000",
                "--decode-suffix-len", "16",
                "--output-len", "128",
                "--out-dir", str(ds_dir),
            ])
            self.assertEqual(rc, 0)

            manifest = json.loads((ds_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["max_sessions"], 6)
            # 校验 90% 前缀命中比例（900 / 1000 = 0.90）
            self.assertGreaterEqual(manifest["modes"]["pure-p"]["verified_avg_prefix_ratio"], 0.89)
            self.assertLessEqual(manifest["modes"]["pure-p"]["verified_avg_prefix_ratio"], 0.91)
            self.assertGreaterEqual(manifest["modes"]["pure-d"]["verified_avg_prefix_ratio"], 0.97)
            self.assertEqual(manifest["modes"]["cold-p"]["verified_avg_prefix_ratio"], 0.0)

            # 校验 slice 轮转排布与 DP=2 预热双份复制
            slice_dir = tmp_p / "slice_c4"
            rc2 = bd.main([
                "slice",
                "--dataset-dir", str(ds_dir),
                "--mode", "colocated",
                "--concurrency", "4",
                "--turns", "2",
                "--warmup-copies", "2",
                "--run-tag", "t01",
                "--out-dir", str(slice_dir),
            ])
            self.assertEqual(rc2, 0)

            warmups = [json.loads(l) for l in (slice_dir / "warmup.jsonl").read_text().splitlines()]
            evals = [json.loads(l) for l in (slice_dir / "eval.jsonl").read_text().splitlines()]
            self.assertEqual(len(warmups), 8)   # 4 sessions * 2 copies
            self.assertEqual(len(evals), 8)     # 4 sessions * 2 turns
            # 前 2 条 warmup 应为 SESS=0000（交错喂给双 DP rank）
            self.assertEqual(warmups[0]["prompt"], warmups[1]["prompt"])
            self.assertNotEqual(warmups[0]["prompt"], warmups[2]["prompt"])
            # eval 前 4 条必须覆盖 4 个独立会话（round-robin），且每条严格以对应 warmup 为前缀
            seen_prefixes = set()
            for i in range(4):
                w_prompt = warmups[i * 2]["prompt"]
                self.assertTrue(evals[i]["prompt"].startswith(w_prompt))
                self.assertTrue(evals[i + 4]["prompt"].startswith(w_prompt))
                self.assertNotEqual(evals[i]["prompt"], evals[i + 4]["prompt"])
                seen_prefixes.add(w_prompt)
            # 校验 active_sessions < concurrency 共享热前缀池模式（如 2 个热会话承接 4 并发）
            slice_pool_dir = tmp_p / "slice_pool"
            rc3 = bd.main([
                "slice",
                "--dataset-dir", str(ds_dir),
                "--mode", "colocated",
                "--concurrency", "4",
                "--active-sessions", "2",
                "--turns", "2",
                "--warmup-copies", "1",
                "--run-tag", "p01",
                "--out-dir", str(slice_pool_dir),
            ])
            self.assertEqual(rc3, 0)
            pool_w = [json.loads(l) for l in (slice_pool_dir / "warmup.jsonl").read_text().splitlines()]
            pool_e = [json.loads(l) for l in (slice_pool_dir / "eval.jsonl").read_text().splitlines()]
            self.assertEqual(len(pool_w), 2)
            self.assertEqual(len(pool_e), 8)
            for idx, er in enumerate(pool_e):
                self.assertTrue(er["prompt"].startswith(pool_w[idx % 2]["prompt"]))
            # 超出原轮次后应带唯一后缀标记 [REQ=...] 防止后缀串缓存
            self.assertEqual(len({r["prompt"] for r in pool_e}), 8)

    def test_metrics_probe_delta_and_hit_rate(self):
        before = mp.parse_prometheus_text(SAMPLE_METRICS_BEFORE)
        after = mp.parse_prometheus_text(SAMPLE_METRICS_AFTER)
        watch = {
            "available": True,
            "samples": 5,
            "peak_kv_cache_usage_max": 0.83,
            "peak_running_requests": 16.0,
            "peak_waiting_requests": 3.0,
        }
        delta = mp.compute_delta(before, after, watch=watch)
        self.assertTrue(delta["available"])
        # delta hits = 720000, delta queries = 800000 -> 0.9000
        self.assertAlmostEqual(delta["prefix_cache_hit_rate"], 0.9, places=4)
        # delta accepted = 2250, delta drafts = 1000 -> accept_len = 3.25
        self.assertAlmostEqual(delta["spec_acceptance_length"], 3.25, places=3)
        self.assertAlmostEqual(delta["post_kv_cache_usage_max"], 0.48, places=2)
        # 应优先采用 watch 捕获的在途 KV 峰值与排队峰值，并给出逐 engine prompt 增量
        self.assertAlmostEqual(delta["peak_kv_cache_usage_max"], 0.83, places=4)
        self.assertAlmostEqual(delta["peak_waiting_requests"], 3.0, places=2)
        self.assertEqual(delta["per_engine_delta_prompt_tokens"], {"0": 400000.0, "1": 380000.0})

    def test_metrics_probe_watch_captures_live_peak(self):
        """回归验证：后台 watch 子命令能捕获压测期间真实 KV 峰值（即使压测结束回落到 0）。"""
        payloads = [
            'vllm:kv_cache_usage_perc{engine="0"} 0.72\nvllm:num_requests_running{engine="0"} 8\nvllm:num_requests_waiting{engine="0"} 2\n',
            'vllm:kv_cache_usage_perc{engine="0"} 0.00\nvllm:num_requests_running{engine="0"} 0\nvllm:num_requests_waiting{engine="0"} 0\n',
        ]
        idx = {"n": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = payloads[min(idx["n"], len(payloads) - 1)].encode("utf-8")
                idx["n"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out_path = Path(tmp) / "watch.json"
                rc = mp.run_watch(f"http://127.0.0.1:{port}/metrics", interval=0.05, out_path=out_path, max_samples=2)
                self.assertEqual(rc, 0)
                res = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertTrue(res["available"])
                self.assertEqual(res["samples"], 2)
                self.assertAlmostEqual(res["peak_kv_cache_usage_max"], 0.72, places=4)
                self.assertAlmostEqual(res["peak_running_requests"], 8.0, places=2)
                self.assertAlmostEqual(res["peak_waiting_requests"], 2.0, places=2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_run_bench_suite_dry_run_both_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            ds_dir = tmp_p / "ds_rand"
            tok_dir = tmp_p / "tok"
            tok_dir.mkdir()
            (tok_dir / "config.json").write_text("{}")

            bd.main([
                "build",
                "--source", "random",
                "--tokenizer", "__whitespace__",
                "--tokenizer-backend", "whitespace",
                "--max-sessions", "4",
                "--turns-per-session", "2",
                "--prefix-len", "180",
                "--suffix-len", "20",
                "--decode-prefix-len", "200",
                "--decode-suffix-len", "8",
                "--output-len", "32",
                "--out-dir", str(ds_dir),
            ])

            env = os.environ.copy()
            env.update({
                "HARDWARE_NAME": "Test-910B",
                "NUM_CARDS": "16",
                "NUM_NODES": "2",
                "DP_SIZE": "2",
                "SERVICE_URL": "http://127.0.0.1:7000",
                "MODEL": "deepseek-v4.1-flash-1017",
                "TOKENIZER_DIR": str(tok_dir),
                "TRACK": "prefix_rep_paired",
                "DATASET_DIR": str(ds_dir),
                "MODES": "pure-p,pure-d,colocated",
                "CONCURRENCIES": "2,4",
                "TURNS": "2",
                "DRY_RUN": "1",
                "OUT_ROOT": str(tmp_p / "out_paired"),
            })
            r = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("--skip-chat-template", r.stdout)
            self.assertIn("--disable-shuffle", r.stdout)
            self.assertIn("--goodput ttft:10000 tpot:30", r.stdout)
            # DP_SIZE=2 且 conc=4 时，预热并发必须锁死为 DP_SIZE=2 保证双 DP 确定性预热
            self.assertIn("max_concurrency=2", r.stdout)
            self.assertNotIn("max_concurrency=4", r.stdout.split("阶段 2/2")[0])

            # 校验 pure-p-tuned 切片复用 pure-p 主数据集
            env["MODES"] = "pure-p-tuned"
            env["OUT_ROOT"] = str(tmp_p / "out_ptuned")
            r_pt = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(r_pt.returncode, 0, r_pt.stderr)
            self.assertIn("--skip-chat-template", r_pt.stdout)

            # 同时校验原生 prefix_repetition 轨道：pure-p 与 colocated 必须派生不同 --seed 防止跨模式串缓存
            env["MODES"] = "pure-p,colocated"
            env["CONCURRENCIES"] = "4"
            env["TRACK"] = "prefix_repetition_native"
            env["OUT_ROOT"] = str(tmp_p / "out_native")
            r2 = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("--dataset-name prefix_repetition", r2.stdout)
            seeds = re.findall(r"--seed (\d+)", r2.stdout)
            self.assertEqual(len(seeds), 2, f"期望 2 个 seed，实际：{seeds}")
            self.assertNotEqual(seeds[0], seeds[1], "pure-p 与 colocated 不得复用同一个 --seed")

            # 校验 PURE_P_TURNS=auto 在 c=16 时自动收紧至 TURNS=3（留足 910B KV 余量）
            ds16 = tmp_p / "ds_rand16"
            bd.main([
                "build",
                "--source", "random",
                "--tokenizer", "__whitespace__",
                "--tokenizer-backend", "whitespace",
                "--max-sessions", "16",
                "--turns-per-session", "4",
                "--prefix-len", "180",
                "--suffix-len", "20",
                "--decode-prefix-len", "200",
                "--decode-suffix-len", "8",
                "--output-len", "32",
                "--out-dir", str(ds16),
            ])
            env_c16 = env.copy()
            env_c16.pop("TURNS", None)
            env_c16.update({
                "TRACK": "prefix_rep_paired",
                "DATASET_DIR": str(ds16),
                "MODES": "pure-p",
                "CONCURRENCIES": "16",
                "PURE_P_TURNS": "auto",
                "OUT_ROOT": str(tmp_p / "out_c16"),
            })
            r3 = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env_c16, capture_output=True, text=True)
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("MODE=pure-p CONC=16 TURNS=3", r3.stdout)

    def test_make_exact_text_no_negative_zero_bug(self):
        """回归验证：当 header 长度已大于 target_len 时，不触发 cur_body[:-0] 清空 bug。"""
        tok = bd.WhitespaceTokenizer()
        rng = bd.random.Random(42)
        long_hdr = " ".join(f"w{i}" for i in range(40)) + "\n"
        text, enc = bd.make_exact_text(tok, long_hdr, [1, 2, 3], target_len=16, fallback_pool=None, rng=rng)
        self.assertTrue(text.startswith(long_hdr))
        self.assertGreaterEqual(len(enc), 40)

    def test_pure_p_tuned_joins_with_pure_d_in_pd_projection(self):
        """回归验证：同硬件下存在 pure-p-tuned 时，同时输出默认与 P 专职档两组 PD 配比推算。"""
        raw = ap.generate_demo_dataframe()
        tuned = raw[(raw["hardware"] == "Enflame-L600-1x8 (DEMO)") & (raw["mode"] == "pure-p")].copy()
        tuned["mode"] = "pure-p-tuned"
        tuned["req_throughput"] = tuned["req_throughput"] * 1.25
        combined = ap.enrich_dataframe(ap.pd.concat([raw, tuned], ignore_index=True))
        summary_df, sizing_df = ap.compute_pd_projections(combined, output_len=1024)
        hw_names = set(summary_df["hardware"].tolist())
        self.assertIn("Enflame-L600-1x8 (DEMO) (P专职档)", hw_names)
        tuned_row = summary_df[
            (summary_df["hardware"] == "Enflame-L600-1x8 (DEMO) (P专职档)")
            & (summary_df["track"] == "speed_bench")
        ].iloc[0]
        base_row = summary_df[
            (summary_df["hardware"] == "Enflame-L600-1x8 (DEMO)")
            & (summary_df["track"] == "speed_bench")
        ].iloc[0]
        self.assertGreater(tuned_row["pure_p_req_s"], base_row["pure_p_req_s"])
        self.assertGreater(tuned_row["pd_per_card_tps_cons"], base_row["pd_per_card_tps_cons"])
        self.assertFalse(sizing_df[sizing_df["hardware"] == "Enflame-L600-1x8 (DEMO) (P专职档)"].empty)

    def test_analyze_dedup_peak_kv_and_audit_alerts(self):
        """回归验证：summary.csv 重复点位保留最新、meta.json 优先用 peak KV，且报告自动标出输出截断/命中率告警。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            # 1) summary.csv 同点位重跑去重
            csv_path = tmp_p / "summary.csv"
            header = [
                "hardware", "num_cards", "num_nodes", "precision", "engine", "track", "mode", "concurrency", "turns",
                "completed", "failed", "duration_s", "avg_output_tokens",
                "req_throughput", "req_goodput", "out_throughput", "total_throughput",
                "mean_ttft_ms", "p50_ttft_ms", "p95_ttft_ms", "p99_ttft_ms",
                "mean_tpot_ms", "p50_tpot_ms", "p95_tpot_ms", "p99_tpot_ms",
                "mean_itl_ms", "p50_itl_ms", "p95_itl_ms", "p99_itl_ms",
                "accept_len", "accept_rate_pct", "srv_cache_hit_rate", "srv_kv_usage_max", "peak_waiting_requests", "result_json",
            ]
            row_old = [
                "L600-Test", 8, 1, "FP8", "vllm", "speed_bench", "colocated", 4, 2,
                8, 0, 50.0, 1024.0, 0.16, 0.16, 100.0, 8000.0,
                2000, 1900, 2500, 2700, 20.0, 19.5, 24.0, 26.0, 60.0, 55.0, 90.0, 120.0,
                3.2, 44.0, 0.90, 0.45, 0.0, "/tmp/old.json",
            ]
            row_new = [
                "L600-Test", 8, 1, "FP8", "vllm", "speed_bench", "colocated", 4, 2,
                8, 0, 40.0, 420.0, 0.20, 0.20, 222.0, 9000.0,
                1800, 1750, 2100, 2300, 18.0, 17.5, 21.0, 23.0, 52.0, 48.5, 80.0, 100.0,
                3.1, 42.0, 0.65, 0.91, 2.0, "/tmp/new.json",
            ]
            with csv_path.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(header)
                w.writerow(row_old)
                w.writerow(row_new)

            df_csv = ap.load_records([str(csv_path)])
            self.assertEqual(len(df_csv), 1)
            r0 = df_csv.iloc[0]
            self.assertAlmostEqual(float(r0["out_throughput"]), 222.0, places=2)
            self.assertAlmostEqual(float(r0["p50_itl_ms"]), 48.5, places=2)
            self.assertAlmostEqual(float(r0["avg_output_tokens"]), 420.0, places=2)
            self.assertAlmostEqual(float(r0["peak_waiting_requests"]), 2.0, places=2)

            # 校验报告告警输出（同时触发输出截断与命中率 <80% 两条告警）
            summary_df, sizing_df = ap.compute_pd_projections(df_csv, output_len=1024)
            out_dir = tmp_p / "rep"
            out_dir.mkdir()
            ap.write_markdown_summary(
                df_csv,
                summary_df,
                sizing_df,
                out_dir,
                Namespace(
                    sla_stat="mean",
                    ttft_sla_ms=10000.0,
                    tpot_sla_ms=30.0,
                    pd_efficiency=0.85,
                    pd_efficiency_opt=0.90,
                    output_len=1024,
                ),
            )
            md = (out_dir / "report_summary.md").read_text(encoding="utf-8")
            self.assertIn("输出长度偏离（疑似忽略 ignore_eos）", md)
            self.assertIn("缓存命中率跌破 80%", md)

            # 2) meta.json + result.json 优先取 peak_kv_cache_usage_max（不被 post=0.0 覆盖）
            run_dir = tmp_p / "meta_run"
            run_dir.mkdir()
            (run_dir / "meta.json").write_text(json.dumps({
                "hardware": "910B-Test", "num_cards": 16, "num_nodes": 2,
                "track": "speed_bench", "mode": "pure-d", "concurrency": 8,
                "actual_avg_output_tokens": 1024.0,
                "server_metrics_delta": {
                    "prefix_cache_hit_rate": 0.99,
                    "peak_kv_cache_usage_max": 0.81,
                    "post_kv_cache_usage_max": 0.0,
                    "peak_waiting_requests": 1.0,
                },
            }), encoding="utf-8")
            (run_dir / "result.json").write_text(json.dumps({
                "completed": 16, "failed": 0, "duration": 60.0,
                "total_output_tokens": 16384, "request_throughput": 0.25,
                "output_throughput": 256.0, "total_token_throughput": 256.0,
                "mean_ttft_ms": 300.0, "median_ttft_ms": 290.0, "p95_ttft_ms": 400.0, "p99_ttft_ms": 450.0,
                "mean_tpot_ms": 28.0, "median_tpot_ms": 27.5, "p95_tpot_ms": 31.0, "p99_tpot_ms": 33.0,
                "mean_itl_ms": 88.0, "median_itl_ms": 84.0, "p95_itl_ms": 120.0, "p99_itl_ms": 150.0,
            }), encoding="utf-8")
            df_meta = ap.load_records([str(run_dir)])
            self.assertAlmostEqual(float(df_meta.iloc[0]["srv_kv_usage_max"]), 0.81, places=4)
            self.assertAlmostEqual(float(df_meta.iloc[0]["peak_waiting_requests"]), 1.0, places=2)

    def test_metrics_probe_sglang_v05_counters_watch_and_dp_rank(self):
        """回归验证：SGLang 0.5.x 下划线前缀、cached_tokens_total 增量、dp_rank 与 watch 在途 Gauge 均值。"""
        sgl_before = """\
sglang_cached_tokens_total{dp_rank="0"} 10000.0
sglang_cached_tokens_total{dp_rank="1"} 10000.0
sglang_prompt_tokens_total{dp_rank="0"} 20000.0
sglang_prompt_tokens_total{dp_rank="1"} 20000.0
sglang_num_running_reqs{dp_rank="0"} 0.0
sglang_token_usage{dp_rank="0"} 0.05
"""
        sgl_after = """\
sglang_cached_tokens_total{dp_rank="0"} 370000.0
sglang_cached_tokens_total{dp_rank="1"} 370000.0
sglang_prompt_tokens_total{dp_rank="0"} 420000.0
sglang_prompt_tokens_total{dp_rank="1"} 420000.0
sglang_num_running_reqs{dp_rank="0"} 0.0
sglang_token_usage{dp_rank="0"} 0.0
sglang_spec_accept_length{dp_rank="0"} 3.45
sglang_spec_accept_rate{dp_rank="0"} 0.49
"""
        delta = mp.compute_delta(
            mp.parse_prometheus_text(sgl_before),
            mp.parse_prometheus_text(sgl_after),
        )
        self.assertTrue(delta["available"])
        # delta cached = 720000, delta prompt = 800000 -> 0.9000
        self.assertAlmostEqual(delta["prefix_cache_hit_rate"], 0.9, places=4)
        self.assertEqual(delta["per_engine_delta_prompt_tokens"], {"0": 400000.0, "1": 400000.0})
        self.assertAlmostEqual(delta["spec_acceptance_length"], 3.45, places=3)
        self.assertAlmostEqual(delta["spec_acceptance_rate_pct"], 49.0, places=2)

        # 仅暴露 Gauge（无 cached_tokens_total Counter）且压测结束回落为 0 时，应采用 watch 在途均值
        payloads = [
            'sglang:token_usage 0.78\nsglang:num_running_reqs 8\nsglang:num_queue_reqs 1\nsglang:cache_hit_rate 0.88\nsglang:spec_accept_length 3.30\n',
            'sglang:token_usage 0.00\nsglang:num_running_reqs 0\nsglang:num_queue_reqs 0\nsglang:cache_hit_rate 0.00\nsglang:spec_accept_length 0.00\n',
        ]
        idx = {"n": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = payloads[min(idx["n"], len(payloads) - 1)].encode("utf-8")
                idx["n"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                watch_p = Path(tmp) / "watch.json"
                self.assertEqual(mp.run_watch(f"http://127.0.0.1:{port}/metrics", 0.05, watch_p, max_samples=2), 0)
                wdata = json.loads(watch_p.read_text(encoding="utf-8"))
                d2 = mp.compute_delta(
                    mp.parse_prometheus_text(payloads[1]),
                    mp.parse_prometheus_text(payloads[1]),
                    watch=wdata,
                )
                self.assertAlmostEqual(d2["peak_kv_cache_usage_max"], 0.78, places=4)
                self.assertAlmostEqual(d2["prefix_cache_hit_rate"], 0.88, places=4)
                self.assertAlmostEqual(d2["spec_acceptance_length"], 3.30, places=3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_sglang_adapter_run_preserves_order_and_normalizes_result(self):
        """回归验证：sglang_bench_adapter.py 保序注入 DatasetRow、禁用内部 warmup、补全 usage/ignore_eos 并产出同构 result.json。"""
        @dataclasses.dataclass
        class FakeDatasetRow:
            prompt: str
            prompt_len: int
            output_len: int
            text_prompt_len: int | None = None
            vision_prompt_len: int = 0

        captured: dict = {}
        fake_serving = types.ModuleType("sglang.benchmark.serving")
        fake_serving.DatasetRow = FakeDatasetRow
        fake_serving.ASYNC_REQUEST_FUNCS = {"vllm-chat": object(), "sglang-oai-chat": object()}
        fake_serving._BACKEND_API_PATHS = {"vllm-chat": "/v1/chat/completions", "sglang-oai-chat": "/v1/chat/completions"}

        async def fake_benchmark(
            backend,
            api_url,
            base_url,
            model_id,
            tokenizer,
            input_requests,
            request_rate,
            max_concurrency,
            disable_tqdm,
            extra_request_body,
            flush_cache=False,
            warmup_requests=1,
        ):
            captured.update({
                "backend": backend,
                "api_url": api_url,
                "input_requests": list(input_requests),
                "max_concurrency": max_concurrency,
                "extra_request_body": dict(extra_request_body),
                "flush_cache": flush_cache,
                "warmup_requests": warmup_requests,
                "global_args": getattr(fake_serving, "args", None),
            })
            # 模拟 4 条请求：3 条成功（其中 2 条满足 TTFT<=10s 且 TPOT<=30ms，1 条 TTFT 超标）、1 条失败
            return {
                "backend": backend,
                "dataset_name": "paired_jsonl",
                "max_concurrency": max_concurrency,
                "duration": 10.0,
                "completed": 3,
                "total_input_tokens": 40,
                "total_output_tokens": 3072,
                "total_output_tokens_retokenized": 3060,
                "request_throughput": 0.3,
                "input_throughput": 4.0,
                "output_throughput": 307.2,
                "total_throughput": 311.2,
                "mean_ttft_ms": 5000.0,
                "median_ttft_ms": 2000.0,
                "p90_ttft_ms": 9600.0,
                "p95_ttft_ms": 10800.0,
                "p99_ttft_ms": 11760.0,
                "mean_tpot_ms": 25.0,
                "median_tpot_ms": 25.0,
                "p90_tpot_ms": 27.0,
                "p95_tpot_ms": 27.5,
                "p99_tpot_ms": 27.9,
                "mean_itl_ms": 75.0,
                "median_itl_ms": 74.0,
                "p90_itl_ms": 90.0,
                "p95_itl_ms": 95.0,
                "p99_itl_ms": 99.0,
                "accept_length": 3.4,
                "ttfts": [1.0, 2.0, 12.0, 0.0],
                "itls": [[0.025] * 1023, [0.025] * 1023, [0.028] * 1023, []],
                "output_lens": [1024, 1024, 1024, 0],
                "errors": ["", "", "", "timeout"],
            }

        fake_serving.benchmark = fake_benchmark
        fake_common = types.ModuleType("sglang.benchmark.datasets.common")
        fake_common.DatasetRow = FakeDatasetRow
        fake_sglang = types.ModuleType("sglang")
        fake_sglang.__version__ = "0.5.19-mock"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            eval_p = tmp_p / "eval.jsonl"
            prompts_in = [
                {"prompt": "S0 T0 alpha beta", "output_tokens": 1024},
                {"prompt": "S1 T0 gamma delta", "output_tokens": 1024},
                {"prompt": "S0 T1 epsilon zeta", "output_tokens": 1},
                {"prompt": "S1 T1 eta theta", "output_tokens": 1024},
            ]
            eval_p.write_text("\n".join(json.dumps(r) for r in prompts_in) + "\n", encoding="utf-8")
            res_p = tmp_p / "result.json"
            raw_p = tmp_p / "sglang_raw.jsonl"

            with mock.patch.dict(
                sys.modules,
                {
                    "sglang": fake_sglang,
                    "sglang.benchmark": types.ModuleType("sglang.benchmark"),
                    "sglang.benchmark.serving": fake_serving,
                    "sglang.benchmark.datasets": types.ModuleType("sglang.benchmark.datasets"),
                    "sglang.benchmark.datasets.common": fake_common,
                },
            ):
                rc = sba.main([
                    "run",
                    "--backend", "vllm-chat",
                    "--base-url", "http://127.0.0.1:8000",
                    "--model", "deepseek-v4.1-flash-1017",
                    "--tokenizer", "__whitespace__",
                    "--tokenizer-backend", "whitespace",
                    "--dataset-path", str(eval_p),
                    "--max-concurrency", "2",
                    "--extra-request-body", '{"temperature":0}',
                    "--raw-output-file", str(raw_p),
                    "--result-json", str(res_p),
                ])
                self.assertEqual(rc, 0)

                # self-check 也应可运行
                self.assertEqual(sba.main(["self-check"]), 0)

            # 1) 验证严格保序且允许 output_len=1
            self.assertEqual([r.prompt for r in captured["input_requests"]], [p["prompt"] for p in prompts_in])
            self.assertEqual([r.output_len for r in captured["input_requests"]], [1024, 1024, 1, 1024])
            # 2) 验证禁用内部 warmup/flush，自动注入 ignore_eos 与 stream_options.include_usage
            self.assertEqual(captured["warmup_requests"], 0)
            self.assertFalse(captured["flush_cache"])
            self.assertTrue(captured["extra_request_body"]["ignore_eos"])
            self.assertEqual(captured["extra_request_body"]["stream_options"], {"include_usage": True})
            self.assertEqual(captured["api_url"], "http://127.0.0.1:8000/v1/chat/completions")
            # 3) 验证规范化 result.json 字段与 Goodput/failed 精确计算
            norm = json.loads(res_p.read_text(encoding="utf-8"))
            self.assertEqual(norm["bench_client"], "sglang")
            self.assertEqual(norm["itl_mode"], "raw_chunk_interval")
            self.assertEqual(norm["completed"], 3)
            self.assertEqual(norm["failed"], 1)
            self.assertAlmostEqual(norm["request_goodput"], 0.2, places=4)  # 2 passed / 10s
            self.assertAlmostEqual(norm["total_token_throughput"], 311.2, places=2)
            self.assertAlmostEqual(norm["spec_decode_acceptance_length"], 3.4, places=3)
            self.assertAlmostEqual(norm["actual_avg_output_tokens_retokenized"], 1020.0, places=1)

    def test_sglang_normalize_retokenized_audit_and_cross_client_report(self):
        """回归验证：sglang_raw.jsonl 取最新行、补算缺失 P95、检出 retokenized 截断并与 vLLM 联合出报告。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            raw_jsonl = tmp_p / "sglang_raw.jsonl"
            stale = {"backend": "sglang-oai-chat", "duration": 99.0, "completed": 1, "output_throughput": 1.0}
            latest = {
                "backend": "sglang-oai-chat",
                "dataset_name": "generated-shared-prefix",
                "max_concurrency": 4,
                "duration": 20.0,
                "completed": 4,
                "total_input_tokens": 320000,
                "total_output_tokens": 4096,
                "total_output_tokens_retokenized": 1600,  # 实际仅 400 tokens/req（截断！）
                "request_throughput": 0.2,
                "output_throughput": 204.8,
                "total_throughput": 16204.8,
                "mean_ttft_ms": 2000.0,
                "median_ttft_ms": 2000.0,
                "p99_ttft_ms": 2400.0,
                "mean_tpot_ms": 20.0,
                "median_tpot_ms": 20.0,
                "p99_tpot_ms": 23.0,
                "mean_itl_ms": 20.0,
                "median_itl_ms": 20.0,
                "p99_itl_ms": 24.0,
                "accept_length": 3.1,
                "cache_report": {"cache_hit_rate_pct": 89.5},
                "ttfts": [1.8, 1.9, 2.1, 2.4],
                "itls": [[0.02] * 1023] * 4,
                "output_lens": [1024, 1024, 1024, 1024],
                "errors": ["", "", "", ""],
            }
            raw_jsonl.write_text(json.dumps(stale) + "\n" + json.dumps(latest) + "\n", encoding="utf-8")

            sgl_dir = tmp_p / "l600_run"
            sgl_dir.mkdir()
            rc = sba.main([
                "normalize",
                "--raw-jsonl", str(raw_jsonl),
                "--out", str(sgl_dir / "result.json"),
                "--num-prompts", "4",
                "--expected-output-len", "1024",
            ])
            self.assertEqual(rc, 0)
            norm = json.loads((sgl_dir / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(norm["completed"], 4)
            self.assertEqual(norm["itl_mode"], "retokenized_per_token")
            self.assertGreater(norm["p95_ttft_ms"], 2000.0)
            self.assertAlmostEqual(norm["actual_avg_output_tokens_retokenized"], 400.0, places=1)

            (sgl_dir / "meta.json").write_text(json.dumps({
                "hardware": "Enflame-L600-1x8", "num_cards": 8, "num_nodes": 1,
                "bench_client": "sglang", "backend": "sglang-oai-chat", "itl_mode": "retokenized_per_token",
                "track": "speed_bench", "mode": "colocated", "concurrency": 4,
                "actual_avg_output_tokens": 1024.0,
                "actual_avg_output_tokens_retokenized": 400.0,
                "server_metrics_delta": {},  # 空 delta，验证从 sglang_cache_report 回退命中率
            }), encoding="utf-8")

            vllm_dir = tmp_p / "910b_run"
            vllm_dir.mkdir()
            (vllm_dir / "meta.json").write_text(json.dumps({
                "hardware": "Ascend-910B-2x8", "num_cards": 16, "num_nodes": 2,
                "bench_client": "vllm", "backend": "openai-chat", "itl_mode": "raw_chunk_interval",
                "track": "speed_bench", "mode": "colocated", "concurrency": 4,
                "actual_avg_output_tokens": 1024.0,
                "server_metrics_delta": {"prefix_cache_hit_rate": 0.90, "peak_kv_cache_usage_max": 0.40},
            }), encoding="utf-8")
            (vllm_dir / "result.json").write_text(json.dumps({
                "completed": 8, "failed": 0, "duration": 60.0, "total_output_tokens": 8192,
                "request_throughput": 0.13, "output_throughput": 136.5, "total_token_throughput": 10800.0,
                "mean_ttft_ms": 3200.0, "median_ttft_ms": 3100.0, "p95_ttft_ms": 4000.0, "p99_ttft_ms": 4300.0,
                "mean_tpot_ms": 29.0, "median_tpot_ms": 28.5, "p95_tpot_ms": 34.0, "p99_tpot_ms": 36.0,
                "mean_itl_ms": 92.0, "median_itl_ms": 88.0, "p95_itl_ms": 130.0, "p99_itl_ms": 160.0,
            }), encoding="utf-8")

            df = ap.load_records([str(vllm_dir), str(sgl_dir)])
            l600_row = df[df["hardware"] == "Enflame-L600-1x8"].iloc[0]
            self.assertAlmostEqual(float(l600_row["srv_cache_hit_rate"]), 0.895, places=4)

            rep_dir = tmp_p / "rep"
            rep_dir.mkdir()
            summary_df, sizing_df = ap.compute_pd_projections(df, output_len=1024)
            ap.write_markdown_summary(
                df, summary_df, sizing_df, rep_dir,
                Namespace(sla_stat="mean", ttft_sla_ms=10000.0, tpot_sla_ms=30.0,
                          pd_efficiency=0.85, pd_efficiency_opt=0.90, output_len=1024),
            )
            md = (rep_dir / "report_summary.md").read_text(encoding="utf-8")
            self.assertIn("跨压测客户端对比提示", md)
            self.assertIn("ITL 口径说明", md)
            self.assertIn("Retokenized 输出长度偏离", md)

    def test_run_bench_suite_dry_run_sglang_tracks(self):
        """回归验证：run_bench_suite.sh BENCH_CLIENT=sglang 的配对双轨与 gsp_native 干跑及镜像名保护。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            ds_dir = tmp_p / "ds_rand"
            tok_dir = tmp_p / "tok"
            tok_dir.mkdir()
            (tok_dir / "config.json").write_text("{}")

            bd.main([
                "build", "--source", "random",
                "--tokenizer", "__whitespace__", "--tokenizer-backend", "whitespace",
                "--max-sessions", "4", "--turns-per-session", "2",
                "--prefix-len", "180", "--suffix-len", "20",
                "--decode-prefix-len", "200", "--decode-suffix-len", "8",
                "--output-len", "32", "--out-dir", str(ds_dir),
            ])

            base_env = os.environ.copy()
            base_env.update({
                "HARDWARE_NAME": "Enflame-L600-1x8",
                "NUM_CARDS": "8",
                "NUM_NODES": "1",
                "DP_SIZE": "1",
                "BENCH_CLIENT": "sglang",
                "SERVICE_URL": "http://127.0.0.1:8000",
                "MODEL": "deepseek-v4.1-flash-1017",
                "TOKENIZER_DIR": str(tok_dir),
                "DRY_RUN": "1",
            })

            # 1) 配对集轨道：默认保持原镜像名 sglang_client:v1，默认 backend=vllm-chat，注入 stream_options 与 ignore_eos
            env1 = base_env.copy()
            env1.update({
                "TRACK": "prefix_rep_paired",
                "DATASET_DIR": str(ds_dir),
                "MODES": "pure-p,colocated",
                "CONCURRENCIES": "2,4",
                "TURNS": "2",
                "OUT_ROOT": str(tmp_p / "out_sgl_paired"),
            })
            r1 = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env1, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertIn("[sglang/docker-run/sglang_client:v1]", r1.stdout)
            self.assertIn("sglang_bench_adapter.py run", r1.stdout)
            self.assertIn("warmup.jsonl", r1.stdout)
            self.assertIn("eval.jsonl", r1.stdout)
            self.assertIn("result.json", r1.stdout)
            self.assertIn("--backend vllm-chat", r1.stdout)
            self.assertIn("--warmup-requests 0", r1.stdout)
            self.assertIn('"stream_options":{"include_usage":true}', r1.stdout)
            self.assertIn('"ignore_eos":true', r1.stdout)
            self.assertNotIn("--flush-cache", r1.stdout)

            # 2) 原生 gsp_native 轨道：pure-p 与 colocated 派生不同 --seed
            env2 = base_env.copy()
            env2.update({
                "TRACK": "gsp_native",
                "BACKEND": "sglang-oai-chat",
                "MODES": "pure-p,colocated",
                "CONCURRENCIES": "4",
                "OUT_ROOT": str(tmp_p / "out_sgl_gsp"),
            })
            r2 = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env2, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("-m sglang.benchmark.serving", r2.stdout)
            self.assertIn("--dataset-name generated-shared-prefix", r2.stdout)
            self.assertIn("--gsp-num-groups 4", r2.stdout)
            seeds = re.findall(r"--seed (\d+)", r2.stdout)
            self.assertEqual(len(seeds), 2, f"期望 2 个 seed，实际：{seeds}")
            self.assertNotEqual(seeds[0], seeds[1])

            # 3) 错配保护：sglang 客户端拒绝 prefix_repetition_native
            env_bad = base_env.copy()
            env_bad.update({"TRACK": "prefix_repetition_native", "OUT_ROOT": str(tmp_p / "out_bad")})
            r_bad = subprocess.run(["bash", str(KIT / "run_bench_suite.sh")], env=env_bad, capture_output=True, text=True)
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("gsp_native", r_bad.stderr)

    def test_pareto_and_pd_projection_and_charts(self):
        pts = [(10.0, 100.0), (20.0, 90.0), (15.0, 80.0), (35.0, 50.0), (30.0, 40.0)]
        pf = ap.pareto_frontier(pts)
        # (15, 80) 被 (20, 90) 支配，(30, 40) 被 (35, 50) 支配
        self.assertEqual(pf, [(10.0, 100.0), (20.0, 90.0), (35.0, 50.0)])

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "charts"
            rc = ap.main(["--demo", "--out-dir", str(out_dir)])
            self.assertEqual(rc, 0)
            for fname in [
                "01_pareto_frontier.png",
                "02_concurrency_sweep.png",
                "03_sla_goodput_comparison.png",
                "04_pd_disagg_projection.png",
                "05_latency_tail_and_itl.png",
                "06_mtp_and_cache_health.png",
                "pd_sizing_table.csv",
                "report_summary.md",
            ]:
                fp = out_dir / fname
                self.assertTrue(fp.is_file(), f"缺少输出文件：{fname}")
                self.assertGreater(fp.stat().st_size, 500, f"输出文件过小：{fname}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
