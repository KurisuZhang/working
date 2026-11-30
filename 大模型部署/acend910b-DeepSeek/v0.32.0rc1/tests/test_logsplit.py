"""FILE: test_logsplit.py —— 验证引擎日志按天切分、软链更新、保留天数与不丢行

运行：python3 -m unittest discover -s v0.32.0rc1/tests -v
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOGSPLIT = ROOT / "deploy-kit" / "logsplit.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("logsplit_under_test", LOGSPLIT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class DailyWriterTest(unittest.TestCase):
    def setUp(self):
        self.module = _load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.base = self.dir / "serve-node0"

    def tearDown(self):
        self.tmp.cleanup()

    def _patch_days(self, days):
        """按顺序返回日期，模拟跨零点。"""
        queue = list(days)
        original = self.module.today_str

        def fake():
            return queue.pop(0) if queue else original()

        self.module.today_str = fake
        self.addCleanup(lambda: setattr(self.module, "today_str", original))

    def test_rotates_at_midnight_without_losing_lines(self):
        self._patch_days(["2026-11-16", "2026-11-16", "2026-11-17"])
        writer = self.module.DailyWriter(str(self.dir), "serve-node0", keep_days=14)
        try:
            writer.write(b"line-a\n")
            writer.write(b"line-b\n")
            writer.write(b"line-c\n")
        finally:
            writer.close()
        self.assertEqual((self.base / "2026-11-16.log").read_bytes(), b"line-a\nline-b\n")
        self.assertEqual((self.base / "2026-11-17.log").read_bytes(), b"line-c\n")
        self.assertEqual(os.readlink(self.base / "current.log"), "2026-11-17.log")

    def test_prune_keeps_latest_n_days(self):
        self.base.mkdir(parents=True, exist_ok=True)
        for day in ("2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"):
            (self.base / f"{day}.log").write_text(day)
        writer = self.module.DailyWriter(str(self.dir), "serve-node0", keep_days=2)
        writer.close()
        remaining = sorted(p.name for p in self.base.glob("*.log"))
        self.assertEqual(remaining, ["2026-11-03.log", "2026-11-04.log"])

    def test_write_failure_does_not_lose_subsequent_lines(self):
        self._patch_days(["2026-11-16"] * 10)
        writer = self.module.DailyWriter(str(self.dir), "serve-node0", keep_days=14)
        writer.write(b"before\n")
        writer._fh.close()  # 模拟文件句柄被外部关闭/磁盘异常
        writer.write(b"after\n")  # 不应抛异常，也不应静默丢弃后续行
        writer.close()
        self.assertEqual((self.base / "2026-11-16.log").read_bytes(), b"before\nafter\n")


class TimezoneTest(unittest.TestCase):
    def test_utc_offset_names_file_by_local_date(self):
        """镜像没有 tzdata 时，固定 UTC 偏移仍要按本地日期命名。"""
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, str(LOGSPLIT), "--dir", tmp, "--prefix", "p", "--utc-offset", "8"],
                input=b"x\n", capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d") + ".log"
            self.assertTrue((Path(tmp) / "p" / expected).is_file(), f"期望 {expected}")


class CommandLineTest(unittest.TestCase):
    def test_stdin_lines_land_in_dated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    sys.executable,
                    str(LOGSPLIT),
                    "--dir",
                    tmp,
                    "--prefix",
                    "serve-node1",
                    "--keep-days",
                    "5",
                    "--tz",
                    "Asia/Shanghai",
                ],
                input=b"alpha\nbeta\ntail-without-newline",
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            base = Path(tmp) / "serve-node1"
            logs = sorted(p for p in base.glob("*.log") if p.name != "current.log")
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].read_bytes(), b"alpha\nbeta\ntail-without-newline")
            self.assertEqual(os.readlink(base / "current.log"), logs[0].name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
