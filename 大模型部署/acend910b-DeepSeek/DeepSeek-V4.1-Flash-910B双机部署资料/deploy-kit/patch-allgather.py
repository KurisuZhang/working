import ast
import importlib.util
from pathlib import Path

spec = importlib.util.find_spec('vllm_ascend')
if not spec or not spec.submodule_search_locations:
    raise SystemExit('找不到 vllm_ascend')
path = Path(next(iter(spec.submodule_search_locations))) / 'ascend_forward_context.py'
source = path.read_text()
marker = '# local-back-to-back-allgather-workaround'
if marker in source:
    print('already-patched:', path)
    raise SystemExit(0)
module = ast.parse(source)
functions = [n for n in module.body if isinstance(n, ast.FunctionDef)
             and n.name == 'select_moe_comm_method']
if len(functions) != 1:
    raise SystemExit('函数结构不匹配；拒绝修改')
function = functions[0]
last = function.body[-1]
if not (isinstance(last, ast.Return) and isinstance(last.value, ast.Name)
        and last.value.id == 'moe_comm_type'):
    raise SystemExit('最终返回值不匹配；拒绝修改')
lines = source.splitlines(keepends=True)
indent = ' ' * last.col_offset
lines.insert(last.lineno - 1,
             f'{indent}{marker}\n{indent}moe_comm_type = MoECommType.ALLGATHER\n')
updated = ''.join(lines)
compile(updated, str(path), 'exec')
backup = path.with_suffix('.py.before-allgather')
if backup.exists():
    raise SystemExit('已有备份且当前文件无补丁标记，请人工核对')
backup.write_text(source)
path.write_text(updated)
print('patched:', path)
print('backup:', backup)

