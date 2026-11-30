import time
import torch

assert torch.cuda.device_count() == 8
# A PyTorch copy checks correctness and end-to-end latency; it does not prove
# that a particular direct P2P transport was used internally.
nbytes = 64 * 1024 * 1024
iterations = 5
print('64 MiB copies; host-timed, synchronized, one direction at a time.', flush=True)
print('src,dst,peer_capable,copy_ms,effective_GBps,correct', flush=True)
for src in range(8):
    with torch.cuda.device(src):
        source = torch.full((nbytes,), src + 1, dtype=torch.uint8, device=f'cuda:{src}')
    for dst in range(8):
        if src == dst:
            continue
        capable = torch.cuda.can_device_access_peer(src, dst)
        with torch.cuda.device(dst):
            target = torch.empty((nbytes,), dtype=torch.uint8, device=f'cuda:{dst}')
        torch.cuda.synchronize(src)
        target.copy_(source)
        torch.cuda.synchronize(dst)
        start = time.perf_counter()
        for _ in range(iterations):
            target.copy_(source)
            torch.cuda.synchronize(dst)
        elapsed = (time.perf_counter() - start) / iterations
        assert torch.all(target == src + 1).item(), f'Copy {src}->{dst} failed'
        print(f'{src},{dst},{capable},{elapsed * 1000:.3f},{nbytes / elapsed / 1e9:.3f},PASS', flush=True)
        del target
    del source
    torch.cuda.empty_cache()
print('ALL 56 DIRECTED COPIES PASS', flush=True)
