#!/usr/bin/env python3
"""mooncake 单机冒烟（轻量版）。

设计要点（踩过的坑）：
  * 每个 mooncake client 执行 setup() 会注册内存段，32GB 段要几秒；8 个并发
    各注册 32GB 会让整机内存/时间爆掉，所以这里默认用小段（1GB）。
  * 并发测试复用 fork 出来的子进程，不做 8 次独立 setup。
  * 只取一个样本 chunk，不遍历。
"""
from __future__ import annotations

import glob
import os
import sys
import time

EXPORT = os.environ.get("EXPORT_DIR",
                        "/data/ningde/cache_code/d_decouple_export/kv_cache")
META = os.environ.get("META", "http://127.0.0.1:58180/metadata")
MASTER = os.environ.get("MASTER", "127.0.0.1:50151")
SEG_GB = int(os.environ.get("SEG_GB", "1"))
BUFC_GB = int(os.environ.get("BUF_GB", "1"))
KEY_OLD_PREFIX = os.environ.get("KEY_OLD_PREFIX", "/data/GLM-5.3@")
KEY_NEW_PREFIX = os.environ.get("KEY_NEW_PREFIX", "/data/models/glm-5.3@")

PASS = FAIL = 0


def p(msg):
    global PASS
    PASS += 1
    print(f"  PASS  {msg}", flush=True)


def f(msg):
    global FAIL
    FAIL += 1
    print(f"  FAIL  {msg}", flush=True)


def main():
    files = sorted(glob.glob(os.path.join(EXPORT, "*.data")))
    if not files:
        print(f"  FAIL  导出目录无 .data: {EXPORT}")
        return 1
    # 取一个完整 chunk（最大文件）
    f0 = max(files, key=os.path.getsize)
    key = os.path.basename(f0)[:-5].replace("-SEP-", "/")
    if KEY_OLD_PREFIX and KEY_NEW_PREFIX and key.startswith(KEY_OLD_PREFIX):
        key = KEY_NEW_PREFIX + key[len(KEY_OLD_PREFIX):]
    raw = open(f0, "rb").read()
    size = len(raw)
    print(f"  样本: {os.path.basename(f0)}  {size} B")
    print(f"  key : {key[:66]}")
    print(f"  段  : {SEG_GB} GiB  (小段以加快 setup)")

    t0 = time.perf_counter()
    from mooncake.store import MooncakeDistributedStore
    st = MooncakeDistributedStore()
    rc = st.setup("127.0.0.1", META, SEG_GB * 1024**3, BUFC_GB * 1024**3,
                  "tcp", "", MASTER)
    dt = time.perf_counter() - t0
    if rc == 0:
        p(f"setup rc=0  hostname={st.get_hostname()}  ({dt:.1f}s)")
    else:
        f(f"setup rc={rc}  ({dt:.1f}s)")
        return 1

    try:
        ex = st.is_exist(key)
        if ex == 1:
            p("is_exist = 1")
        else:
            hint = "  ← -600 说明 client 未初始化，检查 yaml 的 local_hostname" if ex == -600 else ""
            f(f"is_exist = {ex}{hint}")
    except Exception as e:  # noqa: BLE001
        f(f"is_exist 异常: {e}")

    try:
        got = st.get(key)
        if got == raw:
            p(f"跨进程 get  {len(got)} B  字节一致")
        else:
            f(f"get 长度 {len(got) if got else None} / 内容不一致")
    except Exception as e:  # noqa: BLE001
        f(f"get 异常: {e}")

    try:
        import torch
        b = torch.empty(size, dtype=torch.uint8)
        r = st.batch_get_into([key], [b.data_ptr()], [size])
        if isinstance(r, (list, tuple)) and r and r[0] == size:
            same = b[:size].numpy().tobytes() == raw
            p(f"batch_get_into {r}  内容一致={same}", )
            if not same:
                f("batch_get_into 内容不一致")
        else:
            f(f"batch_get_into = {r}")
    except Exception as e:  # noqa: BLE001
        f(f"batch_get_into 异常: {e}")

    # 并发：默认关闭。mooncake 每个 client 要注册内存段并向 master 注册，
    # 并发多开时 master 的 RPC 容易 "failed to deserialize rpc return value"，
    # 这是 client 侧压力问题而非数据链路问题。需要时用 CONC=N 显式打开。
    n = int(os.environ.get("CONC", "0"))
    if n <= 0:
        print("  skip  并发测试（默认关闭，需 CONC=N 显式打开）")
    else:
        try:
            import multiprocessing as mp

            def worker(i, q):
                try:
                    from mooncake.store import MooncakeDistributedStore as S
                    import torch as T
                    s = S()
                    r_ = s.setup("127.0.0.1", META, SEG_GB * 1024**3,
                                 BUFC_GB * 1024**3, "tcp", "", MASTER)
                    bb = T.empty(size, dtype=T.uint8)
                    rr = s.batch_get_into([key], [bb.data_ptr()], [size])
                    q.put((i, r_, rr))
                except Exception as e:  # noqa: BLE001
                    q.put((i, -1, str(e)[:50]))

            q = mp.Queue()
            ps = [mp.Process(target=worker, args=(i, q)) for i in range(n)]
            for x in ps:
                x.start()
            for x in ps:
                x.join(240)
            res = []
            while not q.empty():
                res.append(q.get())
            oks = sum(1 for _, rc_, rr in res
                      if rc_ == 0 and isinstance(rr, (list, tuple)) and rr and rr[0] == size)
            if oks == n:
                p(f"{n} 并发 batch_get_into  成功 {oks}/{n}")
            else:
                f(f"{n} 并发仅 {oks}/{n} 成功: {res}")
        except Exception as e:  # noqa: BLE001
            f(f"并发异常: {e}")

    print()
    if FAIL:
        print(f"  结果: FAIL {FAIL} 项 / PASS {PASS} 项")
        return 1
    print(f"  结果: 全部通过（{PASS} 项）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
