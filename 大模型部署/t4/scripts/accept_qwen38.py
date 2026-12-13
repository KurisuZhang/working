#!/usr/bin/env python3
"""End-to-end API acceptance checks for Qwen3.8-27B-FP8 on vLLM (stdlib only)."""
import argparse
import base64
from datetime import datetime
import json
import os
from pathlib import Path
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib


SCRIPT_DIR = Path(__file__).resolve().parent
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def load_api_key(env_file: Path) -> str:
    key = os.environ.get("VLLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    if key:
        return key.strip()
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() in ("VLLM_API_KEY", "OPENAI_API_KEY"):
                val = v.strip().strip('"').strip("'")
                if val and val != "CHANGE_ME_GENERATE_WITH_OPENSSL":
                    return val
    return ""


def make_red_png_data_url() -> str:
    def chunk(tag: bytes, content: bytes) -> bytes:
        crc = zlib.crc32(tag + content) & 0xFFFFFFFF
        return struct.pack(">I", len(content)) + tag + content + struct.pack(">I", crc)

    pixels = (b"\x00" + b"\xff\x00\x00" * 128) * 128
    blob = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 128, 128, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(blob).decode("ascii")


def main() -> None:
    parser = argparse.ArgumentParser(description="Qwen3.8-27B vLLM 生产端到端功能验收")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--model", default=os.environ.get("SERVED_MODEL", "qwen3.8-27b"))
    parser.add_argument("--api-key-file", default=os.environ.get("API_KEY_FILE", str(SCRIPT_DIR / "qwen_api.env")))
    parser.add_argument("--out-dir", default=os.environ.get("OUT_DIR", ""))
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("REQUEST_TIMEOUT", "600")))
    parser.add_argument("--multimodal", action="store_true", help="附加测试多模态图片颜色识别")
    parser.add_argument("--video", default="", help="可选：传入测试红色视频 mp4 路径验证视频理解")
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    model = args.model
    timeout = args.timeout
    api_key = load_api_key(Path(args.api_key_file))

    if args.out_dir:
        out = Path(args.out_dir)
    else:
        if not Path("/data").is_mount():
            raise SystemExit("错误：/data 未挂载（本地调试可通过 --out-dir 指定输出目录）")
        out = Path("/data/logs/vllm/acceptance") / (datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}")
    out.mkdir(parents=True, exist_ok=True)

    results: list[dict] = []

    def save(name: str, value: object) -> None:
        (out / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def request(name: str, path: str, payload: dict | None = None, *, stream: bool = False, auth: bool = True):
        save(f"{name}-request", {"url": base + path, "auth": auth, "payload": payload})
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if auth and api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(base + path, data=data, headers=headers)

        if stream:
            raw: list[str] = []
            chunks: list[str] = []
            done = False
            try:
                with HTTP.open(req, timeout=timeout) as resp:
                    for line in resp:
                        text = line.decode("utf-8")
                        raw.append(text)
                        if not text.startswith("data:"):
                            continue
                        item = text[5:].strip()
                        if item == "[DONE]":
                            done = True
                            break
                        event = json.loads(item)
                        if "error" in event:
                            raise AssertionError(str(event["error"]))
                        for choice in event.get("choices", []):
                            token = choice.get("delta", {}).get("content")
                            if token:
                                chunks.append(token)
            finally:
                (out / f"{name}-response.sse").write_text("".join(raw), encoding="utf-8")
            assert done, "SSE 缺少 [DONE] 结束标记"
            joined = "".join(chunks).strip()
            assert joined, "SSE 流式内容为空"
            print("  stream:", joined[:200], flush=True)
            return joined

        try:
            with HTTP.open(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="replace")
            save(f"{name}-http-error", {"status": err.code, "body": err_body})
            raise
        save(f"{name}-response", {"status": status, "body": text})
        return json.loads(text) if text.strip() else None

    def chat(name: str, messages: list[dict], *, max_tokens: int = 128, model_name: str = model, **extra) -> dict:
        payload = {
            "model": model_name,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
            **extra,
        }
        result = request(name, "/v1/chat/completions", payload)
        choice = result["choices"][0]
        msg = choice["message"]
        usage = result.get("usage", {})
        print(f"  finish_reason={choice.get('finish_reason')} usage={usage}", flush=True)
        if msg.get("content"):
            print("  answer:", msg["content"][:300], flush=True)
        return result

    def run_case(name: str, fn) -> bool:
        start = time.monotonic()
        try:
            fn()
            entry = {"name": name, "status": "PASS"}
        except Exception as exc:
            entry = {"name": name, "status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}
        entry["elapsed_seconds"] = round(time.monotonic() - start, 3)
        results.append(entry)
        save("summary", results)
        print(json.dumps(entry, ensure_ascii=False), flush=True)
        return entry["status"] == "PASS"

    def check_auth_401() -> None:
        if not api_key:
            raise AssertionError("未读取到 VLLM_API_KEY，无法验证鉴权（请配置 qwen_api.env 或环境变量）")
        try:
            request("auth-401", "/v1/models", auth=False)
        except urllib.error.HTTPError as err:
            assert err.code == 401, f"期望无 Token 返回 401，实际为 {err.code}"
            return
        raise AssertionError("未携带 API Key 调用 /v1/models 未被拒绝")

    def check_models() -> None:
        result = request("models", "/v1/models")
        ids = [entry["id"] for entry in result.get("data", [])]
        assert model in ids, f"服务模型列表中未找到 {model}：{ids}"

    def check_chinese() -> None:
        result = chat("chinese", [{"role": "user", "content": "请用两句中文介绍人工智能，不要使用英文。"}], max_tokens=128)
        msg = result["choices"][0]["message"]
        text = msg.get("content") or ""
        assert re.search(r"[\u4e00-\u9fff]", text), "回答中未检测到中文字符"
        details = (result.get("usage") or {}).get("completion_tokens_details") or {}
        if "reasoning_tokens" in details:
            assert details["reasoning_tokens"] == 0, f"默认未关闭 thinking：reasoning_tokens={details['reasoning_tokens']}"
        assert not msg.get("reasoning_content"), "默认模式下不应返回 reasoning_content"

    def check_arithmetic() -> None:
        result = chat("arithmetic", [{"role": "user", "content": "17乘以23等于多少？只输出十进制整数。"}], max_tokens=32)
        text = (result["choices"][0]["message"].get("content") or "").strip()
        assert text == "391", f"算术结果不符预期：{text!r}"

    def check_multi_turn() -> None:
        history = [{"role": "user", "content": "请记住验证码732918，后面我会问你。"}]
        first_res = chat("multi-1", history, max_tokens=64)
        first = first_res["choices"][0]["message"].get("content") or ""
        history += [
            {"role": "assistant", "content": first},
            {"role": "user", "content": "刚才的验证码是什么？只输出六位数字。"},
        ]
        second_res = chat("multi-2", history, max_tokens=32)
        second = (second_res["choices"][0]["message"].get("content") or "").strip()
        assert second == "732918", f"多轮上下文记忆不符预期：{second!r}"

    def check_stream() -> None:
        request(
            "stream",
            "/v1/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": "请用一句中文解释什么是GPU。"}],
                "temperature": 0,
                "max_tokens": 128,
                "stream": True,
            },
            stream=True,
        )

    def check_tool_call() -> None:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "查询指定城市的实时天气。",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string", "description": "城市名"}},
                        "required": ["city"],
                        "additionalProperties": False,
                    },
                },
            }
        ]
        history = [
            {"role": "system", "content": "查询天气必须调用 get_weather 工具，不要自行编造。"},
            {"role": "user", "content": "请帮我查一下北京现在的天气。"},
        ]
        first = chat("tool-call", history, max_tokens=128, tools=tools, tool_choice="auto")
        msg = first["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        assert len(calls) == 1, f"未解析出 1 个 tool_call：{msg}"
        call = calls[0]
        assert call["function"]["name"] == "get_weather", f"工具名不符：{call}"
        parsed_args = json.loads(call["function"]["arguments"])
        assert "北京" in str(parsed_args.get("city", "")), f"工具参数不符：{parsed_args}"

        history += [msg, {"role": "tool", "tool_call_id": call["id"], "content": "北京：晴，22°C"}]
        final = chat("tool-result", history, max_tokens=128, tools=tools, tool_choice="none")
        final_text = final["choices"][0]["message"].get("content") or ""
        assert "22" in final_text or "晴" in final_text, f"工具结果回传后回答异常：{final_text!r}"

    def check_unknown_model() -> None:
        try:
            request(
                "unknown-model",
                "/v1/chat/completions",
                {
                    "model": "acceptance-model-does-not-exist",
                    "messages": [{"role": "user", "content": "你好"}],
                    "max_tokens": 16,
                },
            )
        except urllib.error.HTTPError as err:
            assert err.code in (400, 404), f"期望 400/404，实际为 {err.code}"
            return
        raise AssertionError("不存在的模型名未被服务端拒绝")

    def check_image() -> None:
        result = chat(
            "image",
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": make_red_png_data_url()}},
                        {"type": "text", "text": "这张图片主要是什么颜色？请用中文回答。"},
                    ],
                }
            ],
            max_tokens=64,
        )
        text = result["choices"][0]["message"].get("content") or ""
        assert "红" in text, f"图片颜色识别未通过：{text!r}"

    def check_video() -> None:
        video_path = Path(args.video)
        assert video_path.is_file(), f"视频文件不存在：{video_path}"
        video_url = "data:video/mp4;base64," + base64.b64encode(video_path.read_bytes()).decode("ascii")
        result = chat(
            "video",
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "video_url", "video_url": {"url": video_url}},
                        {"type": "text", "text": "视频画面主要是什么颜色？请用中文回答。"},
                    ],
                }
            ],
            max_tokens=64,
        )
        text = result["choices"][0]["message"].get("content") or ""
        assert "红" in text, f"视频识别未通过：{text!r}"

    print(f"验收目标：{base} | 模型：{model} | 日志目录：{out}", flush=True)
    if not run_case("health", lambda: request("health", "/health", auth=False)):
        raise SystemExit("服务尚未就绪（/health 失败），请检查容器日志后重试。")

    cases = [
        ("auth-401", check_auth_401),
        ("models", check_models),
        ("chinese", check_chinese),
        ("arithmetic", check_arithmetic),
        ("multi-turn", check_multi_turn),
        ("stream", check_stream),
        ("tool-call", check_tool_call),
        ("unknown-model", check_unknown_model),
    ]
    if args.multimodal or args.video:
        cases.append(("image", check_image))
    if args.video:
        cases.append(("video", check_video))

    for name, fn in cases:
        run_case(name, fn)

    failed = [item["name"] for item in results if item["status"] == "FAIL"]
    print(f"验收汇总：共 {len(results)} 项，失败项={failed}，原始记录目录={out}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
