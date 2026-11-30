#!/usr/bin/env python3
import base64
import json
import os
import struct
import sys
import urllib.error
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path

BASE = sys.argv[1].rstrip('/') if len(sys.argv) > 1 else 'http://127.0.0.1:8000'
if not Path('/data').is_mount():
    raise SystemExit('/data未挂载')
OUT = Path('/data/logs/qwen-fp8') / (datetime.now().strftime('features-%Y%m%d-%H%M%S') + f'-{os.getpid()}')
OUT.mkdir(parents=True)
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def chat(name, messages, **extra):
    payload = {'model': 'qwen3.8-27b', 'messages': messages, 'max_tokens': 256,
               'temperature': 0, 'chat_template_kwargs': {'enable_thinking': False}, **extra}
    (OUT / f'{name}-request.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    headers = {'Content-Type': 'application/json'}
    key = os.environ.get('VLLM_API_KEY') or os.environ.get('OPENAI_API_KEY')
    if key:
        headers['Authorization'] = f'Bearer {key}'
    req = urllib.request.Request(BASE + '/v1/chat/completions', data=json.dumps(payload).encode(),
                                 headers=headers)
    try:
        with HTTP.open(req, timeout=1800) as r:
            raw = r.read().decode()
    except urllib.error.HTTPError as error:
        (OUT / f'{name}-error.txt').write_text(error.read().decode(errors='replace'))
        raise
    (OUT / f'{name}-response.json').write_text(raw)
    answer = json.loads(raw)
    if 'error' in answer:
        raise RuntimeError(str(answer['error']))
    msg = answer['choices'][0]['message']
    print(name, json.dumps(msg, ensure_ascii=False), flush=True)
    return msg


def png_data():
    def chunk(tag, content):
        return struct.pack('>I', len(content)) + tag + content + struct.pack('>I', zlib.crc32(tag + content) & 0xffffffff)
    pixels = (b'\x00' + b'\xff\x00\x00' * 128) * 128
    blob = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 128, 128, 8, 2, 0, 0, 0))
    blob += chunk(b'IDAT', zlib.compress(pixels)) + chunk(b'IEND', b'')
    return 'data:image/png;base64,' + base64.b64encode(blob).decode()


text = chat('text', [{'role': 'user', 'content': '请用一句中文介绍你自己。'}])
assert text.get('content'), '中文回答为空'
image = chat('image', [{'role': 'user', 'content': [
    {'type': 'image_url', 'image_url': {'url': png_data()}},
    {'type': 'text', 'text': '这张图片主要是什么颜色？请用中文回答。'}]}])
assert '红' in (image.get('content') or ''), '图片颜色识别未通过，查看原始响应'
tools = [{'type': 'function', 'function': {'name': 'add', 'description': '计算两个整数的和。',
         'parameters': {'type': 'object', 'properties': {'a': {'type': 'integer'}, 'b': {'type': 'integer'}},
                        'required': ['a', 'b'], 'additionalProperties': False}}}]
history = [{'role': 'system', 'content': '进行加法必须调用add工具，不能自行计算。'},
           {'role': 'user', 'content': '请调用add计算17加23。'}]
first = chat('tool-call', history, tools=tools, tool_choice='auto')
calls = first.get('tool_calls') or []
assert len(calls) == 1, '未返回一个结构化tool_calls，查看响应与parser配置'
call = calls[0]
assert call['function']['name'] == 'add'
args = json.loads(call['function']['arguments'])
assert args == {'a': 17, 'b': 23}, f'工具参数不符合预期：{args}'
# Application executes a specific, whitelisted local tool. No eval or arbitrary code.
result = args['a'] + args['b']
history += [first, {'role': 'tool', 'tool_call_id': call['id'], 'content': str(result)}]
last = chat('tool-result', history, tools=tools, tool_choice='none')
assert '40' in (last.get('content') or ''), '工具结果回传后回答未通过'
if len(sys.argv) > 2:
    video = 'data:video/mp4;base64,' + base64.b64encode(Path(sys.argv[2]).read_bytes()).decode()
    answer = chat('video', [{'role': 'user', 'content': [
        {'type': 'video_url', 'video_url': {'url': video}},
        {'type': 'text', 'text': '视频画面主要是什么颜色？请用中文回答。'}]}])
    assert '红' in (answer.get('content') or ''), '视频识别未通过'
    print('VIDEO PASS', flush=True)
else:
    print('视频测试未执行；提供第二个参数（红色视频文件）后才能标记通过。', flush=True)
print('TEXT / IMAGE / TOOL_CALL / TOOL_RESULT PASS；日志：', OUT, flush=True)
