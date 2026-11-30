"""Verify the deployed checkpoint against the bundled immutable ModelScope manifest."""

import argparse
import hashlib
import json
import sys
from pathlib import Path


MANIFEST = Path(__file__).with_name("weights-manifest.json")
MANIFEST_SHA256 = "b7a129c2789321dc95b195a61d44ee2710f0c5388b257963cea15a8029fc5764"


def verify(root, revision, manifest):
    if revision != manifest["revision"]:
        raise ValueError(f"W8A8_REV 必须匹配清单版本 {manifest['revision']}")
    files = {
        name: spec for name, spec in manifest["files"].items()
        if name.endswith((".json", ".safetensors"))
    }
    if not (root / "config.json").is_file():
        raise ValueError(f"缺少 {root / 'config.json'}")

    for path in root.rglob("*.incomplete"):
        raise ValueError(f"存在未完成下载：{path}")
    for directory in (root, root / "optional"):
        if directory.is_dir():
            for path in directory.iterdir():
                name = path.relative_to(root).as_posix()
                if path.suffix in (".json", ".safetensors") and name not in files:
                    raise ValueError(f"发现该 revision 以外的模型文件：{name}")
    for name, spec in files.items():
        path = root / name
        if not path.is_file():
            raise ValueError(f"缺少文件：{name}")
        if path.stat().st_size != spec["size"]:
            raise ValueError(f"文件字节数不符：{name}，期望 {spec['size']}")

    print(f"校验 {len(files)} 个文件的 SHA-256，revision={revision}", flush=True)
    for index, (name, spec) in enumerate(files.items(), 1):
        digest = hashlib.sha256()
        with (root / name).open("rb") as source:
            for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != spec["sha256"]:
            raise ValueError(f"SHA-256 不符：{name}")
        if index % 20 == 0:
            print(f"已核验 {index}/{len(files)}", flush=True)
    print(f"[PASS] {len(files)} 个模型、索引、量化及 tokenizer 文件匹配发布清单")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_path", type=Path)
    parser.add_argument("revision")
    args = parser.parse_args()
    try:
        raw = MANIFEST.read_bytes()
        if hashlib.sha256(raw).hexdigest() != MANIFEST_SHA256:
            raise ValueError(f"部署包清单损坏：{MANIFEST}")
        verify(args.model_path, args.revision, json.loads(raw))
    except (OSError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
