#!/usr/bin/env python3
"""Run only on the Ubuntu GPU server after installing PyTorch."""
import argparse
import json
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected-gpus", type=int, default=8)
    args = parser.parse_args()
    import torch
    result = {"torch": torch.__version__, "cuda_runtime": torch.version.cuda, "gpus": [],
              "expected_gpus": args.expected_gpus, "gpu_count": torch.cuda.device_count(), "passed": False}
    for i in range(torch.cuda.device_count()):
        with torch.cuda.device(i):
            x = torch.randn(1024, 1024, device=f"cuda:{i}", dtype=torch.bfloat16)
            y = x @ x
            torch.cuda.synchronize(i)
            result["gpus"].append({"index": i, "name": torch.cuda.get_device_name(i),
                                   "capability": torch.cuda.get_device_capability(i),
                                   "memory_bytes": torch.cuda.get_device_properties(i).total_memory,
                                   "matmul_passed": bool(torch.isfinite(y).all().item())})
    result["passed"] = (result["gpu_count"] == args.expected_gpus and
                        all(gpu["matmul_passed"] for gpu in result["gpus"]))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, RuntimeError) as exc:
        print(json.dumps({"passed": False, "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)
