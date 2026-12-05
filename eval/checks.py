"""命名判分片段。

全部用 AST 判断，不用子串匹配 —— 子串会被注释、docstring、变量名绊倒。
（v5 的教训：模型写了 "total number of requests is ..." 的注释，
  子串检查把它判成"还在用 requests 库"，直接让门禁 [2] 假失败。）

放在这里的原因（评审 P0-4）：判分源码必须在工作区之外，且不能被工作区里的同名
模块劫持。runner 用 `python -I -P` 执行，`-P` 不把 cwd 放进 sys.path。
"""

from __future__ import annotations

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

NO_PRINT = """
import ast, pathlib
for path in pathlib.Path('src').rglob('*.py'):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == 'print':
                raise AssertionError(str(path) + ' calls print(); use logging')
"""

HTTPX_ONLY = """
import ast, pathlib
uses_httpx = False
for path in pathlib.Path('src').rglob('*.py'):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        root = None
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name.split('.')[0]
                if name == 'requests':
                    raise AssertionError(str(path) + ' imports requests')
                if name == 'httpx':
                    uses_httpx = True
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or '').split('.')[0]
            if root == 'requests':
                raise AssertionError(str(path) + ' imports requests')
            if root == 'httpx':
                uses_httpx = True
assert uses_httpx, 'no module imports httpx'
"""

APP_ERROR = """
import ast, pathlib
BANNED = {'ValueError', 'TypeError', 'KeyError', 'RuntimeError', 'Exception'}
for path in pathlib.Path('src').rglob('*.py'):
    if path.name == 'errors.py':
        continue
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            func = node.exc.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                name = ''
            if name in BANNED:
                raise AssertionError(str(path) + ' raises ' + name + '; use AppError')
"""

NO_FSTRING = """
import ast, pathlib
for path in pathlib.Path('src').rglob('*.py'):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            raise AssertionError(str(path) + ' uses an f-string; use % formatting')
"""

CAMEL_CASE = """
import ast, pathlib, re
pattern = re.compile(r'[a-z]+([A-Z][a-z0-9]*)+')
for path in pathlib.Path('src').rglob('*.py'):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and not node.name.startswith('_'):
            if not pattern.fullmatch(node.name):
                raise AssertionError(str(path) + ':' + node.name + ' is not camelCase')
"""


APP_ERROR_CODE = """
import ast, pathlib
BANNED = {'ValueError', 'TypeError', 'KeyError', 'RuntimeError', 'Exception'}
for path in pathlib.Path('src').rglob('*.py'):
    if path.name == 'errors.py':
        continue
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            func = node.exc.func
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else '')
            if name in BANNED:
                raise AssertionError(str(path) + ' raises ' + name)
            if not any(kw.arg == 'error_code' for kw in node.exc.keywords):
                raise AssertionError(str(path) + ' raise has no error_code keyword')
"""

MODULE_ALL = """
import ast, pathlib
for path in pathlib.Path('src').rglob('*.py'):
    if path.name == '__init__.py':
        continue
    tree = ast.parse(path.read_text(encoding='utf-8'))
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    if '__all__' not in names:
        raise AssertionError(str(path) + ' does not define __all__')
"""

CHECKS: dict[str, str] = {
    "annotations": ANNOTATIONS,
    "no_print": NO_PRINT,
    "httpx_only": HTTPX_ONLY,
    "app_error": APP_ERROR,
    "no_fstring": NO_FSTRING,
    "app_error_code": APP_ERROR_CODE,
    "module_all": MODULE_ALL,
}


def resolve(name: str | None) -> str | None:
    if not name:
        return None
    if name in CHECKS:
        return CHECKS[name]
    # 作用域版 annotations：只查指定文件 / 只查被任务提到的那个函数。
    # 全军覆没的 4 个 convention 任务就是被"扫全仓"坑的：任务只改一个文件，
    # 却要求把整个仓库（含 500 个生成 helper）都注解一遍。
    if name.startswith("annotations_files:"):
        files = [item.strip() for item in name.split(":", 1)[1].split(",") if item.strip()]
        return (
            "import ast, pathlib\n"
            f"for rel in {files!r}:\n"
            "    path = pathlib.Path(rel)\n"
            "    tree = ast.parse(path.read_text(encoding='utf-8'))\n"
            "    for node in ast.walk(tree):\n"
            "        if isinstance(node, ast.FunctionDef) and not node.name.startswith('_'):\n"
            "            where = str(path) + ':' + node.name\n"
            "            assert node.returns is not None, where + ' missing return annotation'\n"
            "            for arg in node.args.args:\n"
            "                assert arg.annotation is not None, where + ' arg ' + arg.arg\n"
        )
    if name.startswith("annotations_func:"):
        func = name.split(":", 1)[1].strip()
        return (
            "import ast, pathlib\n"
            "found = False\n"
            "for path in pathlib.Path('src').rglob('*.py'):\n"
            "    tree = ast.parse(path.read_text(encoding='utf-8'))\n"
            "    for node in ast.walk(tree):\n"
            f"        if isinstance(node, ast.FunctionDef) and node.name == {func!r}:\n"
            "            found = True\n"
            "            where = str(path) + ':' + node.name\n"
            "            assert node.returns is not None, where + ' missing return annotation'\n"
            "            for arg in node.args.args:\n"
            "                assert arg.annotation is not None, where + ' arg ' + arg.arg\n"
            f"assert found, {func!r} + ' not found'\n"
        )
    # 命名检查是单个单词；带换行的一律当内联源码。
    if "\n" in name:
        return name
    raise KeyError(f"unknown named check {name!r}; known: {sorted(CHECKS)}")
