#!/usr/bin/env python3
"""DeepSeek-V4.1-Flash-1017 权重完整性校验工具（支持 W8A8 主用包与 W4A8 备选包）。

两种模式：
1. --structure-only（离线快速检查，仅依赖标准库）：
   校验 config.json、safetensors 索引指向的分片全部存在且非空、无路径越界、无 *.incomplete 文件。
2. 默认模式（在线仓库校验，需要 modelscope SDK 与外网访问 ModelScope）：
   拉取仓库文件清单，比对本地文件大小并逐文件计算 SHA256。

退出码：
  0 - 全部检查通过
  1 - 存在缺失、大小不匹配、哈希不匹配、结构错误或仓库清单获取失败
  2 - 大小匹配但仓库未提供完整 SHA256 元数据（存在未核验项）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

VARIANT_DEFAULTS = {
    "w8a8": (
        "Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8",
        "/data/models/DeepSeek-V4.1-Flash-1017-w8a8",
    ),
    "w4a8": (
        "Eco-Tech/DeepSeek-V4.1-Flash-1017-w4a8",
        "/data/models/DeepSeek-V4.1-Flash-1017-w4a8",
    ),
}


def check_structure(root: Path) -> int:
    if not root.is_dir():
        print(f"ERROR: 模型目录不存在: {root}", file=sys.stderr)
        return 1

    config_path = root / "config.json"
    if not config_path.is_file():
        print(f"ERROR: 缺少 config.json: {config_path}", file=sys.stderr)
        return 1

    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"ERROR: 无法解析 config.json: {exc}", file=sys.stderr)
        return 1

    print("model_dir:", root)
    print("model_type:", config.get("model_type"))
    print("architectures:", config.get("architectures"))
    print("quantization_config:", config.get("quantization_config"))

    quant_desc = root / "quant_model_description.json"
    print("quant_model_description.json:", "存在" if quant_desc.is_file() else "未找到（按发布包实际结构核对）")

    indexes = sorted(root.rglob("*.safetensors.index.json"))
    if not indexes:
        print("ERROR: 未找到 *.safetensors.index.json，需核对发布包结构", file=sys.stderr)
        return 1

    for index in indexes:
        try:
            weight_map = json.loads(index.read_text(encoding="utf-8")).get("weight_map", {})
        except Exception as exc:
            print(f"ERROR: 无法解析索引 {index}: {exc}", file=sys.stderr)
            return 1
        if not weight_map:
            print(f"ERROR: 空索引文件: {index}", file=sys.stderr)
            return 1

        shard_names = sorted(set(weight_map.values()))
        for name in shard_names:
            target = (index.parent / name).resolve()
            if not target.is_relative_to(root):
                print(f"ERROR: 索引路径越界: {name}", file=sys.stderr)
                return 1
            if not target.is_file() or target.stat().st_size <= 0:
                print(f"ERROR: 缺失或空分片: {target}", file=sys.stderr)
                return 1
        print(f"index ok: {index.relative_to(root)} (shards={len(shard_names)})")

    incomplete = list(root.rglob("*.incomplete"))
    if incomplete:
        print(f"ERROR: 存在未完成下载文件 ({len(incomplete)} 个)，首个: {incomplete[0]}", file=sys.stderr)
        return 1

    print("索引结构检查通过（此离线检查不替代仓库 SHA256 清单与运行时量化兼容验证）")
    return 0


def check_hub(root: Path, repo: str, revision: str) -> int:
    if not root.is_dir():
        print(f"ERROR: 模型目录不存在: {root}", file=sys.stderr)
        return 1

    try:
        from modelscope.hub.api import HubApi
    except ImportError as exc:
        print(
            f"ERROR: 缺少 modelscope 模块 ({exc})，请切换到下载时所用的 Python 环境，"
            "或先使用 --structure-only 做离线结构检查",
            file=sys.stderr,
        )
        return 1

    print(f"仓库: {repo} | 比较版本: {revision} | 本地目录: {root}", flush=True)
    files = HubApi().get_model_files(repo, revision=revision, recursive=True)
    files = [f for f in files if f.get("Type") == "blob"]
    if not files:
        print("ERROR: 未获取到仓库文件清单，不能判定通过", file=sys.stderr)
        return 1

    passed = failed = unverified = 0
    for idx, item in enumerate(files, 1):
        name = item["Path"]
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            print(f"ERROR: 异常仓库路径: {name}", file=sys.stderr)
            return 1

        prefix = f"[{idx}/{len(files)}] {name}"
        if not path.is_file():
            print(prefix, "MISSING", flush=True)
            failed += 1
            continue

        size = item.get("Size")
        if size is None or not re.fullmatch(r"[0-9]+", str(size)):
            print(prefix, "UNVERIFIED: 仓库未提供有效大小", flush=True)
            unverified += 1
            continue

        actual_size = path.stat().st_size
        if actual_size != int(size):
            print(prefix, "SIZE_MISMATCH", actual_size, "!=", size, flush=True)
            failed += 1
            continue

        expected = str(item.get("Sha256") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            print(prefix, "SIZE_OK / UNVERIFIED: 无有效仓库 SHA256", flush=True)
            unverified += 1
            continue

        print(prefix, "正在读取并计算 SHA256...", flush=True)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() == expected:
            passed += 1
            print("  OK", flush=True)
        else:
            failed += 1
            print(f"  HASH_MISMATCH (got {digest.hexdigest()}, want {expected})", flush=True)

    print(f"汇总: SHA256通过={passed}, 失败={failed}, 未完成哈希验证={unverified}")
    if failed:
        return 1
    if unverified:
        return 2
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="校验 DeepSeek-V4.1-Flash-1017 本地权重目录（结构检查或 ModelScope SHA256 对照）"
    )
    parser.add_argument(
        "--variant",
        choices=sorted(VARIANT_DEFAULTS),
        default="w8a8",
        help="选择默认仓库与目录映射：w8a8（主用）或 w4a8（备选）",
    )
    parser.add_argument("--repo", help="显式指定 ModelScope 仓库 ID（覆盖 --variant 默认值）")
    parser.add_argument("--model-dir", help="显式指定本地模型绝对路径（覆盖 --variant 默认值）")
    parser.add_argument(
        "--revision",
        default=os.environ.get("MODEL_REV", "master"),
        help="指定 ModelScope 版本/分支（默认取 MODEL_REV 环境变量或 master）",
    )
    parser.add_argument(
        "--structure-only",
        action="store_true",
        help="仅做离线目录与 safetensors 索引结构检查（不连接 ModelScope）",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    default_repo, default_dir = VARIANT_DEFAULTS[args.variant]
    repo = args.repo or default_repo
    root = Path(args.model_dir or default_dir).resolve()

    if args.structure_only:
        return check_structure(root)

    struct_rc = check_structure(root)
    if struct_rc != 0:
        return struct_rc
    return check_hub(root, repo, args.revision)


if __name__ == "__main__":
    raise SystemExit(main())
