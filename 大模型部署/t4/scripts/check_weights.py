#!/usr/bin/env python3
"""Verify Qwen3.8-27B-FP8 safetensors layout and headers without loading weights to GPU."""
from collections import Counter
import json
from pathlib import Path
import struct
import sys


def main() -> None:
    model_dir = Path(sys.argv[1] if len(sys.argv) > 1 else "/data/models/Qwen3.8-27B-FP8").resolve()
    if not model_dir.is_dir():
        raise SystemExit(f"模型目录不存在：{model_dir}")

    required_json = [
        "config.json",
        "tokenizer_config.json",
        "tokenizer.json",
        "model.safetensors.index.json",
    ]
    for name in required_json:
        path = model_dir / name
        assert path.is_file() and path.stat().st_size > 0, f"缺少或空文件：{name}"
        json.loads(path.read_text(encoding="utf-8"))

    config = json.loads((model_dir / "config.json").read_text(encoding="utf-8"))
    architectures = config.get("architectures", [])
    assert "Qwen3_5ForConditionalGeneration" in architectures, f"架构不匹配：{architectures}"

    quant = config.get("quantization_config") or config.get("text_config", {}).get("quantization_config")
    assert quant and quant.get("quant_method") == "fp8", f"量化格式非 fp8：{quant}"

    weight_map = json.loads((model_dir / "model.safetensors.index.json").read_text(encoding="utf-8")).get("weight_map")
    assert weight_map, "model.safetensors.index.json 中 weight_map 为空"

    headers: dict[str, dict] = {}
    dtypes: Counter[str] = Counter()
    total_bytes = 0

    for shard in sorted(set(weight_map.values())):
        shard_path = (model_dir / shard).resolve()
        assert shard_path.is_relative_to(model_dir), f"非法分片路径：{shard}"
        assert shard_path.is_file(), f"缺失权重分片：{shard}"
        size = shard_path.stat().st_size
        assert size > 8, f"权重分片不完整：{shard}"

        with shard_path.open("rb") as fh:
            header_len = struct.unpack("<Q", fh.read(8))[0]
            assert 0 < header_len <= 100 * 1024 * 1024 and 8 + header_len <= size, f"分片头部异常：{shard}"
            header = json.loads(fh.read(header_len).decode("utf-8"))

        data_len = size - 8 - header_len
        for tensor_name, meta in header.items():
            if tensor_name == "__metadata__":
                continue
            begin, end = meta["data_offsets"]
            assert 0 <= begin <= end <= data_len, f"分片张量边界截断：{shard} -> {tensor_name}"
            dtypes[meta["dtype"]] += 1

        headers[shard] = header
        total_bytes += size

    for tensor_name, shard in weight_map.items():
        assert tensor_name in headers[shard], f"索引中的张量在分片中缺失：{tensor_name} ({shard})"

    assert any(dtype.startswith("F8") for dtype in dtypes), f"未检测到 FP8 权重张量：{dict(dtypes)}"

    print(f"模型目录：{model_dir}")
    print(f"量化配置：{quant}")
    print(f"分片数量：{len(headers)} | 索引张量数：{len(weight_map)} | 权重总计：{total_bytes / 1024**3:.2f} GiB")
    print(f"张量 dtype 分布：{dict(dtypes)}")
    print("WEIGHT CHECK PASS")


if __name__ == "__main__":
    main()
