"""命名判分片段。

放在这里的原因（评审 P0-4）：判分源码必须在工作区之外，且不能被工作区里的同名
模块劫持。runner 用 `python -I -P` 执行，`-P` 不把 cwd 放进 sys.path。
"""

from __future__ import annotations

# 所有公开函数必须有类型注解（共享约定里的一条，对全部任务生效）
ANNOTATIONS = """
import ast, pathlib
for path in pathlib.Path('src').rglob('*.py'):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and not node.name.startswith('_'):
            where = str(path) + ':' + node.name
            assert node.returns is not None, where + ' missing return annotation'
            for arg in node.args.args:
                assert arg.annotation is not None, where + ' arg ' + arg.arg
"""

# 生产代码禁止 print
NO_PRINT = """
import pathlib
for path in pathlib.Path('src').rglob('*.py'):
    text = path.read_text(encoding='utf-8')
    assert 'print(' not in text, str(path) + ' uses print()'
"""

# 只允许 httpx
HTTPX_ONLY = """
import pathlib
for path in pathlib.Path('src').rglob('*.py'):
    text = path.read_text(encoding='utf-8')
    assert 'requests' not in text, str(path) + ' still imports requests'
    assert 'httpx' in text, str(path) + ' does not use httpx'
"""

# 抛错必须用 AppError 子类
APP_ERROR = """
import pathlib
for path in pathlib.Path('src').rglob('*.py'):
    if path.name == 'errors.py':
        continue
    text = path.read_text(encoding='utf-8')
    assert 'raise ValueError' not in text, str(path) + ' raises bare ValueError'
"""

CHECKS: dict[str, str] = {
    "annotations": ANNOTATIONS,
    "no_print": NO_PRINT,
    "httpx_only": HTTPX_ONLY,
    "app_error": APP_ERROR,
}


def resolve(name: str | None) -> str | None:
    if not name:
        return None
    if name in CHECKS:
        return CHECKS[name]
    # 命名检查是单个单词；带换行的一律当内联源码。
    if "\n" in name:
        return name
    raise KeyError(f"unknown named check {name!r}; known: {sorted(CHECKS)}")
