import torch

print('PyTorch:', torch.__version__, 'CUDA:', torch.version.cuda, flush=True)
print('Architectures:', torch.cuda.get_arch_list(), flush=True)
assert torch.cuda.is_available()
assert torch.cuda.device_count() == 8, 'Expected eight visible GPUs'
for i in range(8):
    device = torch.device(f'cuda:{i}')
    print(i, torch.cuda.get_device_name(i), torch.cuda.get_device_capability(i), flush=True)
    x = torch.ones((2048, 2048), device=device, dtype=torch.float16)
    y = torch.ones_like(x)
    result = x @ y
    torch.cuda.synchronize(i)
    assert torch.all(result == 2048).item(), f'GPU {i}: result mismatch'
    print(f'GPU {i}: FP16 matrix multiplication PASS', flush=True)
    del x, y, result
    torch.cuda.empty_cache()
print('ALL EIGHT GPUs COMPUTE PASS', flush=True)
