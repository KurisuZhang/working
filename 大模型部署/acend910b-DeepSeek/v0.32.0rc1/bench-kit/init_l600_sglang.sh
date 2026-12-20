#!/usr/bin/env bash
# FILE: init_l600_sglang.sh —— L600（10.157.64.51）同步 /data/catl 后的一键容器初始化与三项零流量自检脚本
#
# 用法（在 L600 宿主机上执行）：
#   1) 从 10.157.64.7 拉取完整目录：
#        mkdir -p /data/catl && rsync -avP root@10.157.64.7:/data/catl/{bench-kit,datasets,run-l600.sh,init-l600-sglang.sh} /data/catl/
#   2) 一键起容器并跑完 3 项零流量实机自检：
#        bash /data/catl/init-l600-sglang.sh
set -euo pipefail

CATL_ROOT="${CATL_ROOT:-/data/catl}"
KIT_DIR="${KIT_DIR:-$CATL_ROOT/bench-kit}"
BENCH_IMAGE="${BENCH_IMAGE:-sglang_client:v1}"
CONTAINER_NAME="${CONTAINER_NAME:-sglang-bench-cpu}"
MODELS_DIR="${MODELS_DIR:-/data/models}"
TOKENIZER_DIR="${TOKENIZER_DIR:-$MODELS_DIR/DeepSeek-V4.1-Flash-1017}"

note() { echo "[init-l600] $*"; }
die()  { echo "[init-l600] ERROR: $*" >&2; exit 1; }

note "=== 0. 检查本地已有镜像（绝不新拉镜像、不改原镜像名）==="
docker image inspect "$BENCH_IMAGE" >/dev/null 2>&1 \
  || die "未找到本地镜像 ${BENCH_IMAGE}，请先确认 docker images。"
mkdir -p "$CATL_ROOT"/{results,hf_cache}
chmod +x "$KIT_DIR"/*.sh "$KIT_DIR"/*.py

note "=== 1. 启动常驻无卡压测容器 ${CONTAINER_NAME} (${BENCH_IMAGE}) ==="
docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
docker run -d \
  --name "$CONTAINER_NAME" \
  --network host \
  --restart unless-stopped \
  --entrypoint bash \
  -e HF_ENDPOINT=https://hf-mirror.com \
  -e HF_HOME="$CATL_ROOT/hf_cache" \
  -e TOKENIZERS_PARALLELISM=false \
  -v "$CATL_ROOT:$CATL_ROOT" \
  -v "$MODELS_DIR:$MODELS_DIR:ro" \
  "$BENCH_IMAGE" -c "sleep infinity" >/dev/null
docker ps --filter "name=^/${CONTAINER_NAME}$" --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"

note "=== 2. 自检 1/3：Shell/Python 语法校验 + sglang 0.5.19 接口探测 ==="
bash -n "$KIT_DIR/run_bench_suite.sh" "$KIT_DIR/run_l600_sglang.example.sh"
docker exec "$CONTAINER_NAME" python3 -m py_compile \
  "$KIT_DIR/build_dataset.py" \
  "$KIT_DIR/metrics_probe.py" \
  "$KIT_DIR/sglang_bench_adapter.py" \
  "$KIT_DIR/analyze_and_plot.py"
docker exec "$CONTAINER_NAME" python3 "$KIT_DIR/sglang_bench_adapter.py" self-check

note "=== 3. 自检 2/3：全链路 Mock OpenAI SSE 冒烟测试（实跑 sglang 0.5.19 原生发压引擎）==="
docker exec "$CONTAINER_NAME" python3 - "$KIT_DIR" "$TOKENIZER_DIR" <<'PY'
import http.server, json, subprocess, sys, tempfile, threading
from pathlib import Path

kit_dir, tok_dir = sys.argv[1], sys.argv[2]
received = []

class MockOpenAI(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        received.append(json.loads(self.rfile.read(n).decode("utf-8")))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for tok in ["Hello", " world", " from", " L600"]:
            chunk = {"choices": [{"index": 0, "delta": {"content": tok}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
            self.wfile.flush()
        usage = {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}}
        self.wfile.write(f"data: {json.dumps(usage)}\n\n".encode("utf-8"))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, *args):
        pass

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAI)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        ev = p / "eval.jsonl"
        ev.write_text(
            "\n".join(json.dumps({"prompt": f"Session {i} hello benchmark", "output_tokens": 4}) for i in range(4)) + "\n",
            encoding="utf-8",
        )
        rj = p / "result.json"
        tok_args = ["--tokenizer", tok_dir] if Path(tok_dir).exists() else ["--tokenizer", "__whitespace__", "--tokenizer-backend", "whitespace"]
        subprocess.run(
            [
                sys.executable, f"{kit_dir}/sglang_bench_adapter.py", "run",
                "--backend", "vllm-chat",
                "--base-url", f"http://127.0.0.1:{port}",
                "--model", "deepseek-v4.1-flash-1017",
                *tok_args,
                "--dataset-path", str(ev),
                "--max-concurrency", "2",
                "--extra-request-body", '{"temperature":0,"chat_template_kwargs":{"enable_thinking":false}}',
                "--result-json", str(rj),
            ],
            check=True,
        )
        res = json.loads(rj.read_text(encoding="utf-8"))
        assert res["completed"] == 4 and res["failed"] == 0, res
        assert res["actual_avg_output_tokens"] == 4.0, res
        assert res["request_goodput"] > 0, res
        assert all(b.get("ignore_eos") is True for b in received), received[0]
        assert all(b.get("stream_options") == {"include_usage": True} for b in received), received[0]
        print("SMOKE_OK:", json.dumps({
            "completed": res["completed"],
            "failed": res["failed"],
            "avg_out": res["actual_avg_output_tokens"],
            "avg_out_retok": res["actual_avg_output_tokens_retokenized"],
            "request_goodput": round(res["request_goodput"], 2),
        }, ensure_ascii=False))
finally:
    srv.shutdown()
    srv.server_close()
PY

note "=== 4. 自检 3/3：DRY_RUN=1 压测编排预览（128 并发与 gsp_native）==="
if [[ -f "$CATL_ROOT/datasets/track_b_speedbench/manifest.json" ]]; then
  DRY_RUN=1 MODES="pure-p,colocated" CONCURRENCIES="4,128" \
    TOKENIZER_DIR="$TOKENIZER_DIR" \
    OUT_ROOT="$CATL_ROOT/results/_dryrun_sgl" \
    bash "$KIT_DIR/run_l600_sglang.example.sh" \
    | grep -E "开始点位|阶段 1/2|阶段 2/2|DRY_RUN"
else
  note "WARN: 未找到 $CATL_ROOT/datasets/track_b_speedbench/manifest.json，跳过 speed_bench 干跑（请先同步 datasets）。"
fi

DRY_RUN=1 TRACK="gsp_native" BACKEND="sglang-oai-chat" \
  MODES="pure-p,colocated" CONCURRENCIES="4" \
  TOKENIZER_DIR="$TOKENIZER_DIR" \
  OUT_ROOT="$CATL_ROOT/results/_dryrun_gsp" \
  bash "$KIT_DIR/run_l600_sglang.example.sh" \
  | grep -E "开始点位|--seed"

rm -rf "$CATL_ROOT/results/_dryrun_sgl" "$CATL_ROOT/results/_dryrun_gsp"

note "=== 全部自检通过！待 L600 推理服务拉起后可直接执行：==="
echo "  SERVICE_URL=http://127.0.0.1:8000 MODEL=deepseek-v4.1-flash-1017 MODES=pure-p,colocated CONCURRENCIES=1 TURNS=1 OUT_ROOT=$CATL_ROOT/results/l600_verify bash $CATL_ROOT/run-l600.sh"
