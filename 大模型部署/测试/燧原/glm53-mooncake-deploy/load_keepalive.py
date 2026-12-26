#!/usr/bin/env python3
"""把 FS 格式离线 KV 灌进 Mooncake store，并常驻（保持内存段不释放）。

关键：mooncake 的数据存在客户端注册的内存段里，进程退出数据即消失。
所以灌完后必须保持进程存活，decoder 才能通过 master 定位并从本进程拉取。

用法（容器内）：
    python3 load_keepalive.py <kv_cache 目录> [段大小GB] --keep-alive
    或
    EXPORT_DIR=<kv_cache 目录> python3 load_keepalive.py --keep-alive
"""
from __future__ import annotations
import glob
import os
import sys
import time

from mooncake.store import MooncakeDistributedStore, ReplicateConfig

DEFAULT_DIR = "/data/ningde/cache_code/d_decouple_export/kv_cache"
# 离线导出 key 默认以 /data/GLM-5.3@ 开头，与实际模型路径 /data/models/glm-5.3 对齐
# 若无需重映射，可设 KEY_OLD_PREFIX=""
KEY_OLD_PREFIX = os.environ.get("KEY_OLD_PREFIX", "/data/GLM-5.3@")
KEY_NEW_PREFIX = os.environ.get("KEY_NEW_PREFIX", "/data/models/glm-5.3@")


def to_store_key(filepath: str) -> str:
    key = os.path.basename(filepath)[:-5].replace("-SEP-", "/")
    if KEY_OLD_PREFIX and KEY_NEW_PREFIX and key.startswith(KEY_OLD_PREFIX):
        key = KEY_NEW_PREFIX + key[len(KEY_OLD_PREFIX):]
    return key


# 目录：优先命令行第一个非选项参数，其次 EXPORT_DIR 环境变量，最后默认值
_pos = [a for a in sys.argv[1:] if not a.startswith("-") and not a.isdigit()]
CACHE_DIR = _pos[0] if _pos else os.environ.get("EXPORT_DIR", DEFAULT_DIR)
SEG_GB = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 32
KEEP_ALIVE = "--keep-alive" in sys.argv

files = sorted(glob.glob(os.path.join(CACHE_DIR, "*.data")))
total = sum(os.path.getsize(f) for f in files)
print(
    f"[loader] 文件数={len(files)} 总量={total/2**30:.2f}GiB keep_alive={KEEP_ALIVE} "
    f"remap=({KEY_OLD_PREFIX!r} -> {KEY_NEW_PREFIX!r})",
    flush=True,
)

store = MooncakeDistributedStore()
rc = store.setup(
    "127.0.0.1",
    "http://127.0.0.1:58180/metadata",
    SEG_GB * 1024**3,
    2 * 1024**3,
    "tcp",
    "",
    "127.0.0.1:50151",
)
print(f"[loader] setup rc={rc} hostname={store.get_hostname()}", flush=True)
rep_cfg = ReplicateConfig()
rep_cfg.preferred_segment = store.get_hostname()

t0 = time.perf_counter()
ok = fail = 0
done = 0
for i, f in enumerate(files, 1):
    key = to_store_key(f)
    with open(f, "rb") as fh:
        data = fh.read()
    try:
        r = store.put(key, data, rep_cfg)
        if r == 0:
            ok += 1
            done += len(data)
        else:
            fail += 1
    except Exception:  # noqa: BLE001
        fail += 1
    if i % 100 == 0:
        el = time.perf_counter() - t0
        print(f"  [{i}/{len(files)}] ok={ok} fail={fail} {done/2**30:.2f}GiB "
              f"{done/2**20/el:.0f}MiB/s", flush=True)

el = time.perf_counter() - t0
print(f"[loader] 灌完 ok={ok} fail={fail} {done/2**30:.2f}GiB {el:.1f}s", flush=True)

# 抽样验证
sample = to_store_key(files[0])
print(f"[loader] 抽样 exists({sample[:66]}...) = {store.is_exist(sample)}", flush=True)

if KEEP_ALIVE:
    print("[loader] 进入常驻，保持内存段存活（Ctrl-C / kill 才释放）", flush=True)
    while True:
        time.sleep(3600)
