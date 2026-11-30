#!/usr/bin/env python3
"""FILE: patch-allgather.py —— 背靠背组网的 ALLGATHER 兜底补丁（vllm-ascend #7606）

用途：仅在 TOPOLOGY=b2b（双机 NPU 背靠背直连，无交换机）时使用。
      背靠背组网下 MC2 需要 HCCL 的建链方式，上游 HCCL 尚不支持，只能让 MoE 通信走
      ALLGATHER。交换机互联（TOPOLOGY=switch）不要打这个补丁：MC2 更快。

用法（容器内）：
  python3 /deploy/patch-allgather.py            # 打补丁（幂等，已打会提示）
  python3 /deploy/patch-allgather.py --verify   # 只检查是否已打：0=已打，1=未打，2=结构不匹配

安全设计：修改前用 AST 校验函数结构（必须唯一且末句是 return moe_comm_type），
          打前备份 .py.before-allgather，打后 compile 校验；结构变化则拒绝修改。
注意：补丁改的是容器可写层，删除/重建容器后需要重新执行。
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import sys
from pathlib import Path

MARKER = "# local-back-to-back-allgather-workaround"
TARGET_FUNCTION = "select_moe_comm_method"


def locate_source() -> Path:
    spec = importlib.util.find_spec("vllm_ascend")
    if not spec or not spec.submodule_search_locations:
        raise SystemExit("找不到 vllm_ascend（请在推理容器内执行）")
    return Path(next(iter(spec.submodule_search_locations))) / "ascend_forward_context.py"


def find_function(source: str) -> ast.FunctionDef:
    module = ast.parse(source)
    functions = [
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == TARGET_FUNCTION
    ]
    if len(functions) != 1:
        raise SystemExit(f"{TARGET_FUNCTION} 函数结构不匹配；拒绝修改")
    function = functions[0]
    last = function.body[-1]
    ok = (
        isinstance(last, ast.Return)
        and isinstance(last.value, ast.Name)
        and last.value.id == "moe_comm_type"
    )
    if not ok:
        raise SystemExit("最终返回值不匹配；拒绝修改")
    return function


def is_patched(function: ast.FunctionDef) -> bool:
    """补丁等价判断：函数里出现 moe_comm_type = MoECommType.ALLGATHER 赋值。"""
    for node in ast.walk(function):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not (isinstance(target, ast.Name) and target.id == "moe_comm_type"):
                continue
            value = node.value
            if (
                isinstance(value, ast.Attribute)
                and value.attr == "ALLGATHER"
                and isinstance(value.value, ast.Name)
                and value.value.id == "MoECommType"
            ):
                return True
    return False


def verify(path: Path) -> int:
    if not path.is_file():
        print(f"missing: {path}")
        return 2
    source = path.read_text()
    try:
        function = find_function(source)
    except SystemExit as exc:
        print(str(exc))
        return 2
    if MARKER in source and is_patched(function):
        print(f"patched: {path}")
        return 0
    print(f"not-patched: {path}")
    return 1


def apply(path: Path) -> int:
    source = path.read_text()
    if MARKER in source:
        print("already-patched:", path)
        return 0
    function = find_function(source)
    last = function.body[-1]
    lines = source.splitlines(keepends=True)
    indent = " " * last.col_offset
    lines.insert(
        last.lineno - 1,
        f"{indent}{MARKER}\n{indent}moe_comm_type = MoECommType.ALLGATHER\n",
    )
    updated = "".join(lines)
    compile(updated, str(path), "exec")
    backup = path.with_suffix(".py.before-allgather")
    if backup.exists():
        raise SystemExit("已有备份且当前文件无补丁标记，请人工核对")
    backup.write_text(source)
    path.write_text(updated)
    print("patched:", path)
    print("backup:", backup)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vllm-ascend 背靠背 ALLGATHER 补丁")
    parser.add_argument("--verify", action="store_true", help="只检查，不修改")
    args = parser.parse_args(argv)
    path = locate_source()
    return verify(path) if args.verify else apply(path)


if __name__ == "__main__":
    sys.exit(main())
