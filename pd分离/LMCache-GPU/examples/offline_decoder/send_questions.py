#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""send_questions.py — 直连 decoder 逐题流式验证（默认 chat 模式）。

- 每题实时打印:  [HH:MM:SS] Qi/N tok=K ttft=X.XXs total=Y.YYs tps=Z.Z
                  OUT: 输出预览（前 300 字符）
- 全量结果（完整输出文本 + ttft/total/n_out_tokens/tps/prompt_tokens）写入 JSON（--out），
  供结果留档与复核。

用法:
  python3 send_questions.py                        # 默认即为本目录题目/chat 模式
  python3 send_questions.py --limit 1 --max-output-tokens 32   # 单题冒烟
  python3 send_questions.py --max-output-tokens 512 \
      --decoder http://127.0.0.1:26300 --limit 0 [--mode completion]

输出 JSON 结构:
  { "mode": ..., "results": [ {"index", "prompt_tokens"(真实token数,来自usage),
    "output_text", "ttft_s", "total_s", "n_out_tokens", "tps"}, ... ] }
"""
import argparse
import json
import os
import time
import urllib.error
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions",
                    default=os.path.join(SCRIPT_DIR, "test_questions.txt"))
    ap.add_argument("--decoder", default="http://127.0.0.1:26300")
    ap.add_argument("--max-output-tokens", type=int, default=512)
    ap.add_argument("--out",
                    default=os.path.join(
                        SCRIPT_DIR,
                        time.strftime("results_%Y%m%d-%H%M%S.json")))
    ap.add_argument("--sleep-sec", type=float, default=1.0)
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 题，0=全部")
    ap.add_argument("--mode", choices=["completion", "chat"], default="chat",
                    help="chat=套 xpyd_proxy 同款手写模板后仍走 /v1/completions，"
                         "保证与在线 chat 发题的 token 序列一致")
    args = ap.parse_args()

    if not os.path.isfile(args.questions):
        print(f"[ERROR] 题目文件不存在: {args.questions}")
        return

    questions = [ln.rstrip("\n") for ln in open(args.questions, encoding="utf-8")]
    questions = [q for q in questions if q.strip()]
    if args.limit:
        questions = questions[: args.limit]
    total_n = len(questions)

    def _save(recs):
        """每答完一题就整体落盘一次：中断也能保留已完成的结果。"""
        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"mode": args.mode, "results": recs}, f,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, args.out)

    print(f"[decoder] {args.decoder}")
    print(f"[mode]    {args.mode}")
    print(f"[题目]    {args.questions}（{total_n} 题）")
    print(f"[log]     {args.out}")

    results = []
    n_fail = 0
    for i, q in enumerate(questions, 1):
        prompt = q if args.mode == "completion" \
            else f"<|user|>\n{q}\n<|assistant|>\n"
        body = json.dumps({"model": "vllm", "prompt": prompt,
                           "max_tokens": args.max_output_tokens,
                           "temperature": 0, "stream": True,
                           "stream_options": {"include_usage": True}}).encode()
        req = urllib.request.Request(args.decoder + "/v1/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        t0 = time.time()
        ttft = None
        text_parts = []
        n_tok = 0
        usage = None
        err = None
        try:
            with urllib.request.urlopen(req, timeout=900) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:"):].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("usage"):
                        usage = chunk["usage"]          # 流末 usage 块
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("text") or ""
                    if delta:
                        if ttft is None:
                            ttft = time.time() - t0
                        text_parts.append(delta)
                        n_tok += 1
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            err = repr(e)
        total = time.time() - t0
        output_text = "".join(text_parts)
        n_out_tokens = (usage or {}).get("completion_tokens", n_tok)
        ptokens = (usage or {}).get("prompt_tokens")
        tps = round(n_out_tokens / total, 1) if total > 0 else 0.0
        ts = time.strftime("%H:%M:%S")
        if err is None:
            ttft_s = round(ttft, 3) if ttft is not None else None
            print(f"[{ts}] Q{i}/{total_n} tok={n_out_tokens} ttft={ttft_s}s "
                  f"total={total:.2f}s tps={tps}")
            print(f"  OUT: {output_text[:300]}")
        else:
            n_fail += 1
            print(f"[{ts}] Q{i}/{total_n} FAILED ({err}) total={total:.2f}s")
        rec = {
            "index": i,
            "prompt_tokens": ptokens,        # 真实 prompt token 数（usage）
            "output_text": output_text,
            "ttft_s": round(ttft, 3) if ttft is not None else None,
            "tps": tps,                      # 输出吞吐 = n_out_tokens / total
            "total_s": round(total, 3),
            "n_out_tokens": n_out_tokens,    # 输出 token 数
        }
        if err is not None:
            rec["error"] = err
        results.append(rec)
        _save(results)
        if err is None:
            print(f"saved -> {args.out}")
        time.sleep(args.sleep_sec)

    print("=" * 40)
    print(f"完成: {total_n - n_fail}/{total_n} 成功 ({n_fail} 失败)")
    print(f"saved -> {args.out}")


if __name__ == "__main__":
    main()
