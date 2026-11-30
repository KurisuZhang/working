"""FILE: test_serve_args.py —— 用替身 vllm / docker 断言 serve.sh 与 start-engine.sh 的行为

不连接 NPU、不启动真实引擎：只验证“脚本最终交给 vllm 的参数”和“失败门禁”是否符合方案。
运行：python3 -m unittest discover -s v0.32.0rc1/tests -v
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "deploy-kit"

BASE_ENV = """\
NODE_RANK={rank}
NODE0_IP=10.0.0.1
LOCAL_IP=10.0.0.{last}
NIC_NAME=bond1
DEPLOY_DIR={deploy}
MODEL_ROOT={model_root}
MODEL_PATH={model}
LOG_DIR={logs}
LOG_TZ=Asia/Shanghai
IMAGE=quay.io/ascend/vllm-ascend:v0.32.0rc1
VLLM_API_KEY='test-key'
TOPOLOGY={topology}
MAX_MODEL_LEN=262144
MAX_NUM_SEQS=64
MAX_BATCHED_TOKENS=8192
MEMORY_UTIL=0.90
MODEL_RUNNER_V2=1
ENABLE_DSPARK={dspark}
SPEC_NUM_TOKENS=5
ENABLE_ASYNC_SCHED=1
ENABLE_PREFIX_CACHE=1
ENABLE_FLASHCOMM1=1
ENABLE_SHARED_EXPERT_DP=1
ENABLE_NPUGRAPH_EX=1
ENABLE_STATIC_KERNEL=0
ENABLE_SWA_REPLAY={swa}
ENABLE_ITER_LOG=1
LOG_STATS_INTERVAL=10
LOG_KEEP_DAYS=14
"""

VLLM_STUB = """#!/usr/bin/env bash
set -u
{
  printf '%s\\n' "$@"
} > "$CAPTURE_DIR/args.txt"
{
  env | grep -E '^(HCCL_INTRA_ROCE_ENABLE|HCCL_BUFFSIZE|VLLM_USE_V2_MODEL_RUNNER|VLLM_LOG_STATS_INTERVAL|VLLM_ENGINE_READY_TIMEOUT_S|PYTORCH_NPU_ALLOC_CONF|VLLM_API_KEY)=' | sort
} > "$CAPTURE_DIR/env.txt"
exit 0
"""

DOCKER_STUB = """#!/usr/bin/env bash
set -u
cmd=${1:-}
case "$cmd" in
  inspect)
    # docker inspect -f '{{.State.Running}}' <name>
    printf 'true\\n'
    exit 0
    ;;
  exec)
    shift
    if [[ "${1:-}" == "-d" ]]; then shift; fi
    shift  # container
    # 记录后台启动调用
    printf '%s\\n' "$*" >> "$CAPTURE_DIR/docker_exec.txt"
    if [[ "${1:-}" == "python3" && "$*" == *"--verify"* ]]; then
      exit "${STUB_PATCH_EXIT:-0}"
    fi
    if [[ "${1:-}" == "bash" && "${2:-}" == "-c" ]]; then
      # pgrep 检查一律返回“没有进程”，mkdir 返回成功
      exit 1
    fi
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
"""


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class ServeArgsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.capture = self.root / "capture"
        self.capture.mkdir()
        self.model = self.root / "model"
        self.model.mkdir()
        (self.model / "config.json").write_text("{}")
        # serve.sh 从 cluster.env 所在目录加载 model-path.sh，测试里同样放一份
        shutil.copy(KIT / "model-path.sh", self.root / "model-path.sh")
        self.deploy = self.root / "deploy"
        self.deploy.mkdir()
        self.env_path = self.root / "cluster.env"
        self.patch_ok = self.root / "patch-ok.py"
        self.patch_ok.write_text("raise SystemExit(0)\n")
        self.patch_bad = self.root / "patch-bad.py"
        self.patch_bad.write_text("raise SystemExit(1)\n")
        _make_executable(self.bin / "vllm", VLLM_STUB)
        _make_executable(self.bin / "docker", DOCKER_STUB)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_env(self, **overrides) -> None:
        params = dict(
            rank=overrides.pop("rank", 0),
            last=overrides.pop("last", 1),
            deploy=self.deploy,
            model_root=str(self.root),
            model=self.model,
            logs=self.root / "logs",
            topology=overrides.pop("topology", "switch"),
            dspark=overrides.pop("dspark", 1),
            swa=overrides.pop("swa", 0),
        )
        self.env_path.write_text(BASE_ENV.format(**params))

    def _run(self, script: str, extra_env=None):
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "CAPTURE_DIR": str(self.capture),
            "CLUSTER_ENV": str(self.env_path),
            "PATCH_SCRIPT": str(self.patch_ok),
            "HOME": os.environ.get("HOME", "/tmp"),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(KIT / script)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _args(self) -> list[str]:
        return (self.capture / "args.txt").read_text().splitlines()

    def _env(self) -> dict[str, str]:
        out = {}
        for line in (self.capture / "env.txt").read_text().splitlines():
            key, _, value = line.partition("=")
            out[key] = value
        return out

    # ---- serve.sh 参数 ----
    def test_node0_switch_dspark_on(self):
        self._write_env()
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self._args()
        self.assertNotIn("--headless", args)
        self.assertIn("--data-parallel-size", args)
        self.assertEqual(args[args.index("--max-model-len") + 1], "262144")
        self.assertEqual(args[args.index("--max-num-seqs") + 1], "64")
        self.assertEqual(args[args.index("--max-num-batched-tokens") + 1], "8192")
        self.assertIn("--async-scheduling", args)
        self.assertIn("--enable-prefix-caching", args)
        self.assertIn("--enable-logging-iteration-details", args)
        self.assertIn("--trust-remote-code", args)
        self.assertIn("--safetensors-load-strategy", args)
        spec = args[args.index("--speculative-config") + 1]
        self.assertIn('"method":"dspark"', spec)
        self.assertIn('"num_speculative_tokens":5', spec)
        self.assertIn('"enforce_eager":true', spec)
        engram = args[args.index("--engram-config") + 1]
        self.assertIn('"cpu_offload":true', engram)
        self.assertIn('"dp_shared_memory":true', engram)
        additional = args[args.index("--additional-config") + 1]
        self.assertIn('"enable_npugraph_ex":true', additional)
        self.assertIn('"enable_flashcomm1":true', additional)
        self.assertIn('"enable_shared_expert_dp":true', additional)
        env = self._env()
        self.assertEqual(env["HCCL_INTRA_ROCE_ENABLE"], "1")
        self.assertEqual(env["VLLM_USE_V2_MODEL_RUNNER"], "1")
        self.assertEqual(env["VLLM_LOG_STATS_INTERVAL"], "10")
        self.assertEqual(env["HCCL_BUFFSIZE"], "1024")
        self.assertEqual(env["VLLM_API_KEY"], "test-key")

    def test_node1_is_headless(self):
        self._write_env(rank=1, last=2)
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self._args()
        self.assertIn("--headless", args)
        self.assertEqual(args[args.index("--data-parallel-start-rank") + 1], "1")

    def test_b2b_sets_intra_roce_zero_and_requires_patch(self):
        self._write_env(topology="b2b")
        # 未打补丁：应拒绝启动
        result = self._run("serve.sh", {"PATCH_SCRIPT": str(self.patch_bad)})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.capture / "args.txt").exists())
        # 已打补丁：正常启动且 HCCL_INTRA_ROCE_ENABLE=0
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._env()["HCCL_INTRA_ROCE_ENABLE"], "0")

    def test_intra_roce_override_for_t0(self):
        self._write_env()                                       # switch → 默认 1
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._env()["HCCL_INTRA_ROCE_ENABLE"], "1")
        # T0 调优：显式覆盖为 0 后应生效
        result = self._run("serve.sh", {"HCCL_INTRA_ROCE_OVERRIDE": "0"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._env()["HCCL_INTRA_ROCE_ENABLE"], "0")

    def test_swa_forces_flashcomm_off(self):
        self._write_env(swa=1)
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self._args()
        self.assertIn("--swa-bounded-replay", args)
        self.assertIn('"enable_flashcomm1":false', args[args.index("--additional-config") + 1])

    def test_dspark_off_removes_speculative_config(self):
        self._write_env(dspark=0)
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--speculative-config", self._args())

    def test_hash_suffixed_model_path_is_resolved(self):
        hashed = self.root / (self.model.name + "-" + "a" * 40)
        self._write_env()
        text = self.env_path.read_text().replace(f"MODEL_PATH={self.model}", f"MODEL_PATH={hashed}")
        self.assertIn(str(hashed), text)
        self.env_path.write_text(text)
        result = self._run("serve.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARN", result.stderr)
        self.assertEqual(self._args()[1], str(self.model))

    def test_missing_model_path_lists_candidates(self):
        self._write_env()
        text = self.env_path.read_text().replace(f"MODEL_PATH={self.model}", f"MODEL_PATH={self.root}/nx")
        self.env_path.write_text(text)
        result = self._run("serve.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("模型不可读", result.stderr)
        self.assertIn(str(self.model), result.stderr)

    # ---- start-engine.sh 门禁 ----
    def test_start_rejects_dspark_off(self):
        self._write_env(dspark=0)
        result = self._run("start-engine.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ENABLE_DSPARK", result.stderr)

    def test_start_allows_explicit_override(self):
        self._write_env(dspark=0)
        result = self._run("start-engine.sh", {"ALLOW_DSPARK_OFF": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_start_launches_serve_bg(self):
        self._write_env()
        result = self._run("start-engine.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = (self.capture / "docker_exec.txt").read_text()
        self.assertIn("/deploy/serve-bg.sh", calls)

    def test_start_rejects_b2b_without_patch(self):
        self._write_env(topology="b2b")
        result = self._run("start-engine.sh", {"STUB_PATCH_EXIT": "1"})
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
