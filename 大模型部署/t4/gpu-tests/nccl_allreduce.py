import os
from datetime import timedelta
import torch
import torch.distributed as dist

rank = int(os.environ['LOCAL_RANK'])
torch.cuda.set_device(rank)
dist.init_process_group('nccl', timeout=timedelta(seconds=180))
world = dist.get_world_size()
assert world == 8
try:
    # Three payload sizes, each rank contributes rank+1; the expected sum is 36.
    for count in [1024, 1024 * 1024, 16 * 1024 * 1024]:
        data = torch.empty(count, device=f'cuda:{rank}', dtype=torch.float32)
        for _ in range(3):
            data.fill_(rank + 1)
            dist.all_reduce(data)
        torch.cuda.synchronize()
        dist.barrier()
        start, end = torch.cuda.Event(enable_timing=True), torch.cuda.Event(enable_timing=True)
        total_ms = 0.0
        for _ in range(10):
            data.fill_(rank + 1)
            start.record()
            dist.all_reduce(data)
            end.record()
            end.synchronize()
            total_ms += start.elapsed_time(end)
            assert torch.all(data == world * (world + 1) / 2).item(), 'AllReduce mismatch'
        seconds = total_ms / 10 / 1000
        if rank == 0:
            print(f'AllReduce {count * 4} bytes: {seconds * 1000:.3f} ms, '
                  f'payload/time={count * 4 / seconds / 1e9:.3f} GB/s, PASS', flush=True)
        del data
    if rank == 0:
        print('EIGHT GPU NCCL ALLREDUCE PASS', flush=True)
finally:
    dist.destroy_process_group()
