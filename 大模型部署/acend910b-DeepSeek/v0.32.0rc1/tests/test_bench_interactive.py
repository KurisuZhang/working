"""FILE: test_bench_interactive.py —— 断言压测脚本用 random 数据集，且每轮换 cache_salt

目的：固定种子会生成完全相同的 prompt，第二轮会命中服务端 prefix cache，
      数字会变好看。脚本必须默认带新 salt，避免把"热缓存"当成性能提升。
运行：python3 -m unittest discover -s v0.32.0rc1/tests -t v0.32.0rc1/tests
"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "deploy-kit"

DOCKER_STUB = """#!/usr/bin/env bash
{
  printf '%s\\n' "$@"
} >> "$CAPTURE_DIR/docker.txt"
exit 0
"""

CLUSTER_ENV = """\
NODE_RANK=0
NODE0_IP=127.0.0.1
NODE1_IP=127.0.0.2
LOCAL_IP=127.0.0.1
NIC_NAME=lo
DEPLOY_DIR={deploy}
MODEL_ROOT={root}
MODEL_PATH={model}
LOG_DIR={logs}
IMAGE=quay.io/ascend/vllm-ascend:v0.32.0rc1
VLLM_API_KEY='test-key'
TOPOLOGY=switch
"""


class BenchInteractiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.capture = self.root / "capture"
        self.capture.mkdir()
        self.model = self.root / "model"
        self.model.mkdir()
        (self.model / "config.json").write_text("{}")
        self.env_file = self.root / "cluster.env"
        self.env_file.write_text(
            CLUSTER_ENV.format(root=self.root, deploy=self.root, model=self.model, logs=self.root / "logs")
        )
        docker = self.bin / "docker"
        docker.write_text(DOCKER_STUB)
        docker.chmod(docker.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, extra_env=None):
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "CAPTURE_DIR": str(self.capture),
            "ENV_FILE": str(self.env_file),
            "HOME": os.environ.get("HOME", "/tmp"),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(KIT / "bench-interactive.sh")],
            input="10\n2\n42\n7000\n1024\n16\n",
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )

    def _calls(self):
        return (self.capture / "docker.txt").read_text()

    @staticmethod
    def _salt(stdout):
        line = [l for l in stdout.splitlines() if l.startswith("cache_salt=")][0]
        return line.split("cache_salt=", 1)[1].split("（", 1)[0].strip()

    def test_random_dataset_and_fresh_cache_salt_each_run(self):
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr)
        calls_first = self._calls()
        self.assertIn("--dataset-name random", calls_first)
        self.assertIn("--backend openai-chat", calls_first)
        self.assertIn("--request-rate inf", calls_first)
        self.assertIn("--extra-body", calls_first)
        self.assertIn("cache_salt", calls_first)
        self.assertIn("\n42\n", calls_first)          # seed 作为位置参数传给 bench
        salt1 = self._salt(first.stdout)
        self.assertIn(salt1, calls_first)

        # 第二轮：同样种子、同样长度，但 salt 必须不同（否则命中 prefix cache）
        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr)
        salt2 = self._salt(second.stdout)
        self.assertNotEqual(salt1, salt2)
        self.assertIn(salt2, self._calls())

    def test_fixed_salt_for_cache_hit_reproduction(self):
        result = self._run({"BENCH_CACHE_SALT": "fixed"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._salt(result.stdout), "bench-fixed-salt")
        self.assertIn("bench-fixed-salt", self._calls())
        self.assertIn("prefix cache", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
