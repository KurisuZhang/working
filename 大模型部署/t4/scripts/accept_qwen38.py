#!/usr/bin/env python3
"""Sequential API acceptance checks. No GPU libraries or service changes."""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = os.environ.get('BASE_URL', 'http://127.0.0.1:8000').rstrip('/')
MODEL = 'qwen3.8-27b'
TIMEOUT = int(os.environ.get('REQUEST_TIMEOUT', '600'))
if not Path('/data').is_mount():
    raise SystemExit('/data未挂载，停止，避免日志写入系统盘')
OUT = Path('/data/logs/vllm/acceptance') / (datetime.now().strftime('%Y%m%d-%H%M%S') + f'-{os.getpid()}')
OUT.mkdir(parents=True)
# Do not send local API checks through a host HTTP proxy.
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULTS = []


def save(name, value):
    (OUT / f'{name}.json').write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def request(name, path, payload=None, stream=False):
    save(name + '-request', {'url': BASE + path, 'payload': payload})
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(BASE + path, data=data, headers={'Content-Type': 'application/json'})
    if stream:
        raw = []
        content = []
        done = False
        try:
            with HTTP.open(req, timeout=TIMEOUT) as response:
                for line in response:
                    text = line.decode('utf-8')
                    raw.append(text)
                    if not text.startswith('data:'):
                        continue
                    item = text[5:].strip()
                    if item == '[DONE]':
                        done = True
                        break
                    event = json.loads(item)
                    if 'error' in event:
                        raise AssertionError(str(event['error']))
                    for choice in event.get('choices', []):
                        token = choice.get('delta', {}).get('content')
                        if token:
                            content.append(token)
        finally:
            (OUT / f'{name}-response.sse').write_text(''.join(raw))
        assert done, 'SSE缺少[DONE]结束标记'
        assert ''.join(content).strip(), '流式content为空'
        print('  stream:', ''.join(content), flush=True)
        return
    try:
        with HTTP.open(req, timeout=TIMEOUT) as response:
            text = response.read().decode('utf-8')
            status = response.status
    except urllib.error.HTTPError as error:
        text = error.read().decode('utf-8', errors='replace')
        save(name + '-http-error', {'status': error.code, 'body': text})
        raise
    save(name + '-response', {'status': status, 'body': text})
    return json.loads(text) if text.strip() else None


def body(messages, tokens=128, stream=False, model=MODEL):
    return {'model': model, 'messages': messages, 'temperature': 0,
            'max_tokens': tokens, 'stream': stream,
            'chat_template_kwargs': {'enable_thinking': False}}


def message(text):
    return {'role': 'user', 'content': text}


def chat(name, messages, tokens=128):
    result = request(name, '/v1/chat/completions', body(messages, tokens))
    choice = result['choices'][0]
    content = choice['message'].get('content')
    assert isinstance(content, str) and content.strip(), '回答content为空'
    assert choice.get('finish_reason') in ('stop', 'length'), f'异常结束原因：{choice}'
    usage = result.get('usage', {})
    assert usage.get('completion_tokens', 0) > 0, '未报告有效输出token数'
    assert usage['completion_tokens'] <= tokens, '输出超出请求上限'
    print('  finish_reason:', choice['finish_reason'], 'usage:', usage, flush=True)
    print('  answer:', content[:1200], flush=True)
    return content


def run(name, fn):
    start = time.monotonic()
    try:
        fn()
        result = {'name': name, 'status': 'PASS'}
    except Exception as error:
        result = {'name': name, 'status': 'FAIL', 'error': f'{type(error).__name__}: {error}'}
    result['elapsed_seconds'] = round(time.monotonic() - start, 3)
    RESULTS.append(result)
    save('summary', RESULTS)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return result['status'] == 'PASS'


def models():
    result = request('models', '/v1/models')
    assert MODEL in [entry['id'] for entry in result['data']], '服务模型名不匹配'


def chinese():
    text = chat('chinese', [message('请用两句中文介绍人工智能，不要使用英文。')])
    assert re.search(r'[\u4e00-\u9fff]', text), '未检测到中文字符'


def arithmetic():
    text = chat('arithmetic', [message('17乘以23等于多少？只输出十进制整数。')], 32)
    assert text.strip() == '391', f'计算或格式不符合预期：{text!r}'


def multi_turn():
    history = [message('请记住验证码732918，后面我会问你。')]
    first = chat('multi-1', history, 64)
    history += [{'role': 'assistant', 'content': first}, message('刚才的验证码是什么？只输出六位数字。')]
    second = chat('multi-2', history, 32)
    assert second.strip() == '732918', '多轮上下文提取或输出格式未通过'


def long_answer():
    chat('long-output', [message('请用中文详细介绍大语言模型推理的完整过程，分六部分展开，每部分至少一段。')], 1024)


def unknown_model():
    try:
        request('unknown-model', '/v1/chat/completions', body([message('你好')], 16, model='acceptance-model-does-not-exist'))
    except urllib.error.HTTPError as error:
        assert error.code in (400, 404), f'未预期状态码：{error.code}'
        return
    raise AssertionError('不存在的模型名未被拒绝')


print('日志目录:', OUT, flush=True)
if not run('health', lambda: request('health', '/health')):
    raise SystemExit('服务尚未就绪，停止；检查容器日志后再重试。')
if not run('models', models):
    raise SystemExit('模型列表不符合预期，停止。')
for name, fn in [
    ('chinese', chinese), ('arithmetic', arithmetic), ('multi-turn', multi_turn),
    ('stream', lambda: request('stream', '/v1/chat/completions', body([message('请用一句中文解释什么是GPU。')], 128, True), stream=True)),
    ('long-output', long_answer), ('unknown-model', unknown_model),
]:
    run(name, fn)
failed = [r['name'] for r in RESULTS if r['status'] == 'FAIL']
print('失败项:', failed, '；所有原始响应见:', OUT, flush=True)
print('自动检查不等于全面质量验收；总耗时不作为decode tokens/s。', flush=True)
sys.exit(1 if failed else 0)
