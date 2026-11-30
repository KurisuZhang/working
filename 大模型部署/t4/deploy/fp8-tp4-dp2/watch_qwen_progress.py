#!/usr/bin/env python3
import re
import time
import urllib.request
from datetime import datetime

url = 'http://127.0.0.1:8000/metrics'
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
keys = ('num_requests_running', 'num_requests_waiting', 'kv_cache_usage_perc',
        'prompt_tokens_total', 'generation_tokens_total', 'num_preemptions_total')
previous = {}
previous_time = time.monotonic()
print('仅观察服务指标，不发推理请求。增量是引擎级统计，非单请求完成百分比；Ctrl+C退出。', flush=True)
try:
    while True:
        try:
            with http.open(url, timeout=5) as response:
                text = response.read().decode()
            current = {}
            for line in text.splitlines():
                for key in keys:
                    if line.startswith('vllm:' + key + '{'):
                        engine = re.search(r'engine="([^"]+)"', line)
                        if engine:
                            current.setdefault(engine.group(1), {})[key] = float(line.split()[1])
            now = time.monotonic()
            print('\n' + datetime.now().strftime('%H:%M:%S'), flush=True)
            for engine, values in sorted(current.items()):
                old = previous.get(engine, {})
                def delta(key):
                    if key not in old or key not in values:
                        return '—'
                    change = values[key] - old[key]
                    return f'+{change:.0f}' if change >= 0 else '计数已重置'
                kv = values.get('kv_cache_usage_perc')
                usage = f'{kv:.1%}' if kv is not None else '未暴露'
                print(f'引擎{engine}  运行={values.get("num_requests_running", "?")} '
                      f'排队={values.get("num_requests_waiting", "?")}  KV={usage}  '
                      f'最近{now - previous_time:.1f}秒：输入{delta("prompt_tokens_total")} '
                      f'输出{delta("generation_tokens_total")} 抢占{delta("num_preemptions_total")}', flush=True)
            previous = current
            previous_time = now
        except Exception as error:
            print('指标读取失败：', error, flush=True)
        time.sleep(5)
except KeyboardInterrupt:
    print('\n已停止观察，原推理请求不受影响。')
