#!/usr/bin/env python3
"""FILE: logsplit.py —— 把 stdin 按天写入 <dir>/<prefix>/YYYY-MM-DD.log

设计要点：
  * 管道接收引擎 stdout/stderr，零点自动切换文件，逐行无缓冲落盘，不丢行、不中断引擎。
  * 维护 <dir>/<prefix>/current.log 软链，tail -f 可跨天连续跟随。
  * 启动及跨天时自动清理超过 keep-days 天的旧文件。
  * 仅依赖标准库；通过 --utc-offset 在缺少 tzdata 的容器内也按本地日期切天。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time

DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.log$")
UTC_OFFSET_HOURS: float | None = None


def set_timezone(tz: str | None) -> None:
    if not tz:
        return
    os.environ["TZ"] = tz
    try:
        time.tzset()
    except (AttributeError, OSError):
        pass


def today_str() -> str:
    if UTC_OFFSET_HOURS is not None:
        from datetime import datetime, timedelta, timezone

        return datetime.now(timezone(timedelta(hours=UTC_OFFSET_HOURS))).strftime("%Y-%m-%d")
    return time.strftime("%Y-%m-%d", time.localtime())


class DailyWriter:
    def __init__(self, base_dir: str, prefix: str, keep_days: int = 14) -> None:
        self.base = os.path.join(base_dir, prefix)
        self.keep_days = max(1, int(keep_days))
        self.link = os.path.join(self.base, "current.log")
        self._fh = None
        self._day: str | None = None
        os.makedirs(self.base, exist_ok=True)
        self.prune()

    def _update_link(self, filename: str) -> None:
        tmp = self.link + ".tmp"
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            os.symlink(filename, tmp)
            os.replace(tmp, self.link)
        except OSError:
            pass

    def _roll(self, day: str) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        path = os.path.join(self.base, f"{day}.log")
        self._fh = open(path, "ab", buffering=0)
        self._day = day
        self._update_link(os.path.basename(path))
        self.prune()

    def write(self, line: bytes) -> None:
        day = today_str()
        if day != self._day or self._fh is None:
            self._roll(day)
        assert self._fh is not None
        try:
            self._fh.write(line)
        except ValueError:
            self._roll(day)
            self._fh.write(line)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None

    def prune(self) -> None:
        try:
            names = sorted(n for n in os.listdir(self.base) if DATE_RE.match(n))
        except OSError:
            return
        for name in names[: -self.keep_days] if len(names) > self.keep_days else []:
            try:
                os.unlink(os.path.join(self.base, name))
            except OSError:
                pass


def run(stream, writer: DailyWriter) -> int:
    count = 0
    for line in iter(stream.readline, b""):
        try:
            writer.write(line)
        except OSError as exc:
            sys.stderr.write(f"[logsplit] write failed: {exc}\n")
            continue
        count += 1
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按天切分引擎日志")
    parser.add_argument("--dir", required=True, help="日志根目录（容器内 /root/logs）")
    parser.add_argument("--prefix", required=True, help="子目录/前缀，例如 serve-node0")
    parser.add_argument("--keep-days", type=int, default=14, help="保留天数（默认 14）")
    parser.add_argument("--tz", default=None, help="时区名，例如 Asia/Shanghai")
    parser.add_argument(
        "--utc-offset",
        type=float,
        default=None,
        help="固定 UTC 偏移小时数（如 8）；镜像缺少 tzdata 时保证按本地日期切天",
    )
    args = parser.parse_args(argv)

    global UTC_OFFSET_HOURS
    if args.utc_offset is not None:
        UTC_OFFSET_HOURS = args.utc_offset
    set_timezone(args.tz)
    writer = DailyWriter(args.dir, args.prefix, args.keep_days)
    zone = f"UTC{args.utc_offset:+g}" if args.utc_offset is not None else (args.tz or "system")
    sys.stderr.write(f"[logsplit] {args.prefix}: {writer.base}，保留 {writer.keep_days} 天，时区 {zone}\n")
    sys.stderr.flush()
    try:
        run(sys.stdin.buffer, writer)
    finally:
        writer.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
