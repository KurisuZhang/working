import os
import time
from datetime import timedelta

import torch
import torch.distributed as dist
import torch.multiprocessing as mp

GPUS = 8
REPEATS = 5
COPY_BYTES = 64 * 1024 * 1024


def compute_test():
    print("\n=== 1. 逐卡 FP16 计算 ===", flush=True)
    print("PyTorch:", torch.__version__, "CUDA:", torch.version.cuda)
    assert torch.cuda.is_available(), "CUDA 不可用"
    assert torch.cuda.device_count() == GPUS, "未识别八张 GPU"

    for i in range(GPUS):
        with torch.cuda.device(i):
            a = torch.ones((2048, 2048), device=f"cuda:{i}",
                           dtype=torch.float16)
            b = torch.ones_like(a)

            for _ in range(3):
                c = a @ b
            torch.cuda.synchronize(i)

            start = torch.cuda.Event(enable_timing=True)
            end = torch.cuda.Event(enable_timing=True)
            start.record()
            for _ in range(REPEATS):
                c = a @ b
            end.record()
            end.synchronize()

            assert torch.all(c == 2048).item(), f"GPU{i} 计算错误"
            ms = start.elapsed_time(end) / REPEATS
            print(f"GPU{i}: FP16 PASS，{ms:.3f} ms", flush=True)
            del a, b, c
            torch.cuda.empty_cache()


def copy_test():
    print("\n=== 2. 全部 56 个方向的卡间复制 ===", flush=True)
    print("每次 64MiB，速度为端到端速度，不保证纯直接 P2P。")
    print("源卡,目标卡,P2P能力,平均毫秒,GB/s,结果", flush=True)
    rates = {"组内": [], "跨NUMA": []}

    for src in range(GPUS):
        with torch.cuda.device(src):
            a = torch.full((COPY_BYTES,), src + 1,
                           device=f"cuda:{src}", dtype=torch.uint8)
        torch.cuda.synchronize(src)

        for dst in range(GPUS):
            if src == dst:
                continue

            peer = torch.cuda.can_device_access_peer(src, dst)
            with torch.cuda.device(dst):
                b = torch.empty((COPY_BYTES,), device=f"cuda:{dst}",
                                dtype=torch.uint8)

            b.copy_(a)
            torch.cuda.synchronize(src)
            torch.cuda.synchronize(dst)

            start = time.perf_counter()
            for _ in range(REPEATS):
                b.copy_(a)
                torch.cuda.synchronize(src)
                torch.cuda.synchronize(dst)
            seconds = (time.perf_counter() - start) / REPEATS

            assert torch.all(b == src + 1).item(), \
                f"GPU{src}->{dst} 数据错误"

            speed = COPY_BYTES / seconds / 1e9
            # 根据此前实测：GPU0–3、GPU4–7 分属两个 NUMA。
            group = "组内" if src // 4 == dst // 4 else "跨NUMA"
            rates[group].append(speed)
            print(f"{src},{dst},{peer},{seconds*1000:.3f},"
                  f"{speed:.3f},PASS", flush=True)
            del b
        del a

    for group, values in rates.items():
        print(f"{group}: 平均 {sum(values)/len(values):.3f} GB/s，"
              f"最低 {min(values):.3f}，最高 {max(values):.3f}",
              flush=True)

    for i in range(GPUS):
        with torch.cuda.device(i):
            torch.cuda.empty_cache()


def nccl_worker(rank, rendezvous):
    torch.cuda.set_device(rank)
    dist.init_process_group(
        "nccl", init_method=rendezvous,
        rank=rank, world_size=GPUS,
        timeout=timedelta(seconds=120)
    )

    try:
        expected = GPUS * (GPUS + 1) / 2  # 36
        for count in (1024, 1024 * 1024, 16 * 1024 * 1024):
            a = torch.empty(count, device=f"cuda:{rank}",
                            dtype=torch.float32)

            for _ in range(3):
                a.fill_(rank + 1)
                dist.all_reduce(a)
            torch.cuda.synchronize(rank)
            dist.barrier()

            elapsed = 0.0
            start = torch.cuda.Event(enable_timing=True)
            end = torch.cuda.Event(enable_timing=True)

            for _ in range(REPEATS):
                a.fill_(rank + 1)
                start.record()
                dist.all_reduce(a)
                end.record()
                end.synchronize()
                elapsed += start.elapsed_time(end)
                assert torch.all(a == expected).item(), \
                    f"Rank{rank} AllReduce 数据错误"

            seconds = elapsed / REPEATS / 1000
            if rank == 0:
                print(
                    f"AllReduce {count*4/1024**2:.4f} MiB: "
                    f"{seconds*1000:.3f} ms，"
                    f"payload/time={count*4/seconds/1e9:.3f} GB/s，PASS",
                    flush=True
                )
            del a
        dist.barrier()
    finally:
        dist.destroy_process_group()


def main():
    compute_test()
    copy_test()
    print("\n=== 3. 八卡同时 NCCL AllReduce ===", flush=True)
    print("NCCL:", torch.cuda.nccl.version(), flush=True)

    os.environ.setdefault("NCCL_DEBUG", "INFO")
    os.environ.setdefault("TORCH_NCCL_ASYNC_ERROR_HANDLING", "1")
    rendezvous = f"file:///tmp/t4-nccl-{os.getpid()}"

    mp.spawn(nccl_worker, args=(rendezvous,),
             nprocs=GPUS, join=True)

    print("\nALL TESTS PASS: COMPUTE + 56 COPIES + 8-GPU NCCL",
          flush=True)


if __name__ == "__main__":
    main()
