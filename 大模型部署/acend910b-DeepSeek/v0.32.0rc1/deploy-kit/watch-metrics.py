"""Extract the five per-engine gauges and counters used by the DP2 watchdog."""

import math
import re
import sys

METRICS = ("num_requests_running", "num_requests_waiting", "kv_cache_usage_perc",
           "prompt_tokens_total", "generation_tokens_total")
SAMPLE = re.compile(r'^vllm:(\w+)\{((?:[^"{}]|"(?:\\.|[^"\\])*")*)\}\s+(\S+)')
LABEL = re.compile(r'(\w+)="((?:\\.|[^"\\])*)"')


def engine_metrics(lines):
    engines = {"0": {}, "1": {}}
    for line in lines:
        match = SAMPLE.match(line)
        if not match or match[1] not in METRICS:
            continue
        labels = dict(LABEL.findall(match[2]))
        engine = labels.get("engine")
        if labels.get("model_name") != "deepseek-v4.1-flash-1017" or engine not in engines:
            continue
        name = match[1]
        values = engines[engine]
        try:
            value = float(match[3])
            if not math.isfinite(value) or value < 0 or name in values:
                raise ValueError
            if name != "kv_cache_usage_perc":
                if not value.is_integer():
                    raise ValueError
                value = int(value)
        except ValueError:
            value = None
        values[name] = value
    return engines


if __name__ == "__main__":
    for engine, values in engine_metrics(sys.stdin).items():
        missing = [name for name in METRICS if values.get(name) is None]
        if missing:
            print(engine, "ERROR", ",".join(missing))
        else:
            print(engine, "OK", *(values[name] for name in METRICS))
