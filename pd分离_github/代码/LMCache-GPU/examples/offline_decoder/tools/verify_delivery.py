#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""verify_delivery.py — 交付目录 vs manifest.json 的校验。

用法: python3 verify_delivery.py path-to-file/d_decouple_export
"""
import hashlib
import json
import os
import sys

base = sys.argv[1]
m = json.load(open(os.path.join(base, "manifest.json")))

# 1. 元信息
total_gib = m["total_bytes"] / 1024**3
print(f"manifest: mode={m['mode']} keys={m['total_keys']} "
      f"size={total_gib:.2f}GiB missing={len(m['missing_keys'])}")

# 2. 文件集合比对
actual = set(os.listdir(os.path.join(base, "kv_cache")))
expect = {v["file"] for v in m["files"].values()}
same = actual == expect
print(f"文件数: 实际 {len(actual)} / manifest {len(expect)} -> "
      f"{'一致' if same else '不一致!'}")
if not same:
    print(f"  仅实际有: {sorted(actual - expect)[:3]}")
    print(f"  仅manifest有: {sorted(expect - actual)[:3]}")

# 3. 逐文件 md5 + size 比对
ok = bad = 0
for k, info in m["files"].items():
    p = os.path.join(base, "kv_cache", info["file"])
    try:
        h = hashlib.md5(open(p, "rb").read()).hexdigest()
        sz = os.path.getsize(p)
    except FileNotFoundError:
        bad += 1
        print(f"  [缺失] {info['file']}")
        continue
    if h == info["md5"] and sz == info["bytes"]:
        ok += 1
    else:
        bad += 1
        print(f"  [不符] {info['file']} md5={h} size={sz} "
              f"vs manifest md5={info['md5']} size={info['bytes']}")

# 4. 逐题 chunk 完整性（4 stage 全命中）
q_bad = 0
for q in m["questions"]:
    if not all(all(ch["stage_hit"]) for ch in q["chunks"]):
        q_bad += 1
        print(f"  [题目不完整] Q{q['index']}")

print(f"md5+size 校验: 通过 {ok} / 不符 {bad}")
print(f"题目完整性: {len(m['questions'])} 题中 {len(m['questions']) - q_bad} "
      f"题 4-stage 全命中")
print("=" * 40)
passed = bad == 0 and q_bad == 0 and not m["missing_keys"] and same
print("验证结论:", "PASS" if passed else "FAIL")
sys.exit(0 if passed else 1)
