#!/usr/bin/env python3
"""Preflight check inside the locked vLLM v0.32.0 image on an 8x Tesla T4 host."""
import importlib.metadata as meta
import torch
import vllm
import vllm._C_stable_libtorch as vllm_ops
from vllm.model_executor.layers.mamba.gdn import qwen_gdn_linear_attn
from vllm.model_executor.models import ModelRegistry

print("vLLM:", vllm.__version__, flush=True)
assert vllm.__version__.split("+")[0] == "0.32.0", f"Unexpected vLLM version: {vllm.__version__}"

for pkg in ("torch", "transformers", "triton"):
    try:
        print(f"{pkg}: {meta.version(pkg)}", flush=True)
    except meta.PackageNotFoundError:
        print(f"{pkg}: not installed", flush=True)

print("CUDA build:", torch.version.cuda, flush=True)
print("Torch arch list:", torch.cuda.get_arch_list(), flush=True)

assert torch.cuda.is_available(), "CUDA unavailable"
assert torch.cuda.device_count() == 8, f"Expected 8 visible GPUs, got {torch.cuda.device_count()}"

for i in range(8):
    name = torch.cuda.get_device_name(i)
    cap = torch.cuda.get_device_capability(i)
    print(f"GPU {i}: {name} SM{cap[0]}{cap[1]}", flush=True)
    assert cap == (7, 5), f"GPU {i}: expected Tesla T4 SM75 (7, 5), got {cap}"
    with torch.cuda.device(i):
        a = torch.ones((512, 512), device=f"cuda:{i}", dtype=torch.float16)
        b = a @ a
        torch.cuda.synchronize(i)
        assert torch.all(b == 512).item(), f"GPU {i}: FP16 compute mismatch"
        del a, b

print("NCCL:", torch.cuda.nccl.version(), flush=True)
assert torch.distributed.is_nccl_available(), "NCCL backend unavailable"

arch = "Qwen3_5ForConditionalGeneration"
assert arch in ModelRegistry.get_supported_archs(), f"Missing model architecture: {arch}"
print("vLLM compiled extension:", vllm_ops.__name__, flush=True)
print("GDN module:", qwen_gdn_linear_attn.__file__, flush=True)
print("PREFLIGHT PASS; model-specific kernel execution and weight loading NOT tested", flush=True)
