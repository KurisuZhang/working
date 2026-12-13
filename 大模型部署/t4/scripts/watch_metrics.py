#!/usr/bin/env python3
"""Watch live vLLM per-engine queue, KV cache usage, and token deltas from /metrics."""
from datetime import datetime
import os
import re
import sys
import time
import urllib.request


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("METRICS_URL", "http://127.0.0.1:8000/metrics")
    interval = float(os.environ.get("INTERVAL", "5"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    keys = (
        "num_requests_running",
        "num_requests_waiting",
        "kv_cache_usage_perc",
        "prompt_tokens_total",
        "generation_tokens_total",
        "num_preemptions_total",
    )

    previous: dict[str, dict[str, float]] = {}
    previous_time = time.monotonic()
    print(f"实时观察 {url}（每 {interval:g}s 刷新，不发推理请求；Ctrl+C 退出）", flush=True)

    try:
        while True:
            try:
                with opener.open(url, timeout=5) as resp:
                    text = resp.read().decode("utf-8")
                current: dict[str, dict[str, float]] = {}
                for line in text.splitlines():
                    for key in keys:
                        if line.startswith("vllm:" + key + "{"):
                            match = re.search(r'engine="([^"]+)"', line)
                            if match:
                                current.setdefault(match.group(1), {})[key] = float(line.split()[-1])
                now = time.monotonic()
                dt = now - previous_time
                print("\n" + datetime.now().strftime("%H:%M:%S"), flush=True)
                if not current:
                    print("未解析到 vllm:* 引擎指标，请确认服务已就绪。", flush=True)
                for engine, values in sorted(current.items()):
                    old = previous.get(engine, {})

                    def delta(metric: str) -> str:
                        if metric not in old or metric not in values:
                            return "—"
                        diff = values[metric] - old[metric]
                        return f"+{diff:.0f}" if diff >= 0 else "已重置"

                    kv = values.get("kv_cache_usage_perc")
                    kv_text = f"{kv:.1%}" if kv is not None else "N/A"
                    running = values.get("num_requests_running", "?")
                    waiting = values.get("num_requests_waiting", "?")
                    print(
                        f"DP引擎 {engine} | 运行={running} 排队={waiting} KV={kv_text} | "
                        f"近{dt:.1f}s：输入{delta('prompt_tokens_total')} "
                        f"输出{delta('generation_tokens_total')} 抢占{delta('num_preemptions_total')}",
                        flush=True,
                    )
                previous = current
                previous_time = now
            except Exception as err:
                print(f"指标读取失败：{err}", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已停止监控。")


if __name__ == "__main__":
    main()
