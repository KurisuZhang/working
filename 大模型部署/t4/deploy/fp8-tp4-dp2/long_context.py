#!/usr/bin/env python3
# Run inside the fixed vLLM image as an HTTP client; no GPU passthrough.
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from transformers import AutoTokenizer

base = os.environ.get('BASE_URL', 'http://127.0.0.1:8000').rstrip('/')
target = int(os.environ.get('INPUT_TARGET', '196352'))
output = 256
assert 0 < target <= 196608 - output, '输入目标加输出预算不能超过196608'
p = Path('/results')
p.mkdir(parents=True, exist_ok=True)
tokenizer = AutoTokenizer.from_pretrained('/model', local_files_only=True)
unit = tokenizer.encode('这是用于长上下文容量验收的填充资料，不需要逐句总结。\n', add_special_tokens=False)
pool = unit * (target // len(unit) + 1)

def make(k):
    text = '请记住开头的口令：VX73915。\n' + tokenizer.decode(pool[:k]) + '\n请只回答开头的口令。'
    messages = [{'role': 'user', 'content': text}]
    ids = tokenizer.apply_chat_template(messages, tokenize=True, return_dict=False, add_generation_prompt=True, enable_thinking=False)
    assert isinstance(ids, list), f"预期token ID列表，实际为{type(ids).__name__}"
    return messages, len(ids)

lo, hi = 0, target
while lo < hi:
    mid = (lo + hi + 1) // 2
    if make(mid)[1] <= target:
        lo = mid
    else:
        hi = mid - 1
messages, actual = make(lo)
assert actual <= target and actual + output <= 196608, "本地输入超过预算，停止发送"
body = {'model': 'qwen3.8-27b', 'messages': messages, 'max_tokens': output,
        'temperature': 0, 'chat_template_kwargs': {'enable_thinking': False}}
(p / 'request.json').write_text(json.dumps(body, ensure_ascii=False))
print('本地模板输入token：', actual, '输出预算：', output, '总预算：', actual + output, flush=True)
headers = {'Content-Type': 'application/json'}
key = os.environ.get('VLLM_API_KEY') or os.environ.get('OPENAI_API_KEY')
if key:
    headers['Authorization'] = f'Bearer {key}'
req = urllib.request.Request(base + '/v1/chat/completions', data=json.dumps(body).encode(),
                             headers=headers)
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
start = time.monotonic()
try:
    with http.open(req, timeout=86400) as response:
        raw = response.read().decode()
except urllib.error.HTTPError as error:
    detail = error.read().decode(errors='replace')
    (p / 'error.txt').write_text(detail)
    print('服务端HTTP错误：', error.code, detail, flush=True)
    raise SystemExit(1)
(p / 'response.json').write_text(raw)
r = json.loads(raw)
print('usage:', r.get('usage'), '耗时秒：', round(time.monotonic() - start, 2), flush=True)
content = r['choices'][0]['message'].get('content') or ''
print('回答：', content, flush=True)
assert 'VX73915' in content, '口令检索不正确，容量可运行不等于质量通过'
assert r.get('usage', {}).get('prompt_tokens', 0) >= target - 32, '服务端计数与目标不一致，不能标记目标长度通过'
print('长输入请求完成；只证明本样本的容量及简单检索，不代表全场景长上下文质量。', flush=True)
