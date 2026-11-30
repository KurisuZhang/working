"""FILE: test_analyze_iterations.py —— 校验 decode 日志统计脚本

运行：python3 -m unittest discover -s v0.32.0rc1/tests -t v0.32.0rc1/tests
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / "deploy-kit"
SCRIPT = KIT / "analyze-iterations.py"

ITER = (
    "(EngineCore_DP0 pid=386) INFO 11-15 21:43:40 [loggers.py:123] "
    "Iteration({idx}): 0 context requests, 0 context tokens, "
    "{reqs} generation requests, {tokens} generation tokens, "
    "iteration elapsed time: {ms:.2f} ms, NPU KV cache usage: 1.0%"
)
SPEC = (
    "(EngineCore_DP0 pid=386) INFO 11-15 21:43:41 [metrics.py:120] "
    "SpecDecoding metrics: Mean acceptance length: {length:.2f}, "
    "Accepted throughput: 226.85 tokens/s, Drafted throughput: 400.00 tokens/s, "
    "Accepted: 16913 tokens, Drafted: 38435 tokens, "
    "Per-position acceptance rate: 0.755, 0.554, 0.402, 0.290, 0.200, "
    "Avg Draft acceptance rate: {rate:.1f}%"
)


class AnalyzeIterationsTest(unittest.TestCase):
    def _run(self, text, *args):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "engine.log"
            log.write_text(text)
            return subprocess.run(
                [sys.executable, str(SCRIPT), str(log), *args],
                capture_output=True, text=True, timeout=30,
            )

    def test_step_time_and_acceptance(self):
        lines = [
            ITER.format(idx=1, reqs=8, tokens=25, ms=100.0),
            ITER.format(idx=2, reqs=8, tokens=26, ms=200.0),
            SPEC.format(length=3.20, rate=44.0),
        ]
        result = self._run("\n".join(lines) + "\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("迭代样本: 2", result.stdout)
        self.assertIn("mean=150.00", result.stdout)
        self.assertIn("每步生成 token: mean=25.50", result.stdout)
        self.assertIn("Mean acceptance length=3.20", result.stdout)
        self.assertIn("44.0%", result.stdout)
        # 50 ms/token、255 tok/s 的推导
        self.assertIn("每输出 token≈5.88 ms", result.stdout)
        self.assertIn("170.0 tok/s", result.stdout)

    def test_warns_when_iteration_logging_is_off(self):
        result = self._run("nothing useful here\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("没有 Iteration(...) 行", result.stdout)
        self.assertIn("--enable-logging-iteration-details", result.stdout)

    def test_missing_file(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "/nonexistent/engine.log"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("读不到日志", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
