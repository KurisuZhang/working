"""FILE: test_bench_decode.py —— 校验 decode A/B 脚本的解析与 CSV 汇总（不连 NPU）

运行：python3 -m unittest discover -s v0.32.0rc1/tests -t v0.32.0rc1/tests
"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "deploy-kit"

FAKE_BENCH = """#!/usr/bin/env bash
cat >/dev/null
d="$LOG_DIR/bench"
mkdir -p "$d"
f="$d/bench-fake-$RANDOM.log"
{
  echo "Maximum request concurrency:             8"
  echo "Mean TPOT (ms):                          32.43"
  echo "Output token throughput (tok/s):         226.85"
  echo "Acceptance rate (%):                     44.00"
  echo "Acceptance length:                       3.20"
} > "$f"
exit 0
"""

CLUSTER_ENV = """\
NODE_RANK=0
NODE0_IP=127.0.0.1
NODE1_IP=127.0.0.2
LOCAL_IP=127.0.0.1
NIC_NAME=lo
DEPLOY_DIR={root}
MODEL_ROOT={root}
MODEL_PATH={model}
LOG_DIR={logs}
IMAGE=quay.io/ascend/vllm-ascend:v0.32.0rc1
VLLM_API_KEY='test-key'
TOPOLOGY=switch
"""


class BenchDecodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.model = self.root / "model"
        self.model.mkdir()
        (self.model / "config.json").write_text("{}")
        self.env_file = self.root / "cluster.env"
        self.env_file.write_text(
            CLUSTER_ENV.format(root=self.root, model=self.model, logs=self.root / "logs")
        )
        self.fake = self.root / "fake-bench.sh"
        self.fake.write_text(FAKE_BENCH)
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, **extra):
        env = {
            "PATH": os.environ["PATH"],
            "ENV_FILE": str(self.env_file),
            "BENCH_INTERACTIVE": str(self.fake),
            "LOG_DIR": str(self.root / "logs"),
            "READY_CHECK": "0",          # 单测不连服务
            "HOME": os.environ.get("HOME", "/tmp"),
        }
        env.update(extra)
        return subprocess.run(
            ["bash", str(KIT / "bench-decode.sh")],
            env=env, text=True, capture_output=True, timeout=60,
        )

    def test_parses_points_into_csv(self):
        result = self._run(LABEL="E1", CONCURRENCY="8,32", REQUESTS="24,96")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = (self.root / "logs/bench/decode/summary.csv").read_text().splitlines()
        self.assertEqual(summary[0].split(",")[:3], ["label", "concurrency", "requests"])
        self.assertEqual(len(summary), 3)  # 表头 + 2 个点
        self.assertIn("E1,8,24,32.43,226.85,3.20,44.00", summary[1])
        self.assertIn("E1,32,96,32.43,226.85,3.20,44.00", summary[2])
        self.assertTrue((self.root / "logs/bench/decode/decode-E1-c8.log").is_file())
        self.assertTrue((self.root / "logs/bench/decode/decode-E1-c32.log").is_file())

    def test_readiness_gate_fails_fast(self):
        """服务没就绪时 15 秒内报错退出，而不是像旧版那样挂住。"""
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        curl = bin_dir / "curl"
        curl.write_text("#!/usr/bin/env bash\nexit 0\n")   # 输出空 -> 000
        curl.chmod(0o755)
        result = self._run(
            READY_CHECK="1",
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            NODE0_IP="127.0.0.1",
            PORT="7000",
            VLLM_API_KEY="k",
        )
        self.assertEqual(result.returncode, 3)
        self.assertIn("服务未就绪", result.stderr)

    def test_failure_is_visible(self):
        bad = self.root / "bad-bench.sh"
        bad.write_text("#!/usr/bin/env bash\ncat >/dev/null\nexit 7\n")
        bad.chmod(bad.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        result = self._run(BENCH_INTERACTIVE=str(bad), LABEL="X", CONCURRENCY="8", REQUESTS="24")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("压测失败", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
