"""卡 46 / 阶段 1：生成式任务工作区。

6 个真实 long 任务需要 18-24 个文件、3000+ 行。直接写进 tasks.json 会膨胀到
700KB+，所以用确定性生成器 + `setup_from` 描述符。

阶段 1 的关键改动：
1. 生成 `tests/test_acceptance.py`（初始全红），prompt 只说"跑到全绿"，
   不给公式——任务因此有可判定的对错，agent 也能自检完成条件。
2. 每个模块带不同的 `TARGET`（mul/square/shift），正确行为不同，
   一个 sed 改不完整套，必须逐个读文件。

生成规则固定（同参数同输出），所以 tasks_sha256 仍然稳定可复现。
"""

from __future__ import annotations

TARGETS = ("mul", "square", "shift")

_ACCEPTANCE = '''"""验收测试：初始全红。请让它们全绿，不要修改本文件。"""

import ast
import importlib
import pathlib
import unittest

COUNT = {count}
KIND = {kind!r}
CONVENTION = {convention!r}


def expected(target, index, value):
    if target == "mul":
        result = value * (index + 1)
    elif target == "square":
        result = value * value
    else:
        result = value + (index + 1)
    return str(result) if KIND == "fstring" else result


class Acceptance(unittest.TestCase):
    def test_behavior(self):
        for i in range(COUNT):
            mod = importlib.import_module(f"src.mod{{i:02d}}")
            got = getattr(mod, f"transform_{{i}}")(2)
            spec = getattr(mod, "TARGET")
            self.assertEqual(got, expected(spec, i, 2), f"mod{{i:02d}} target={{spec}}")

    def test_convention(self):
        for i in range(COUNT):
            path = pathlib.Path(f"src/mod{{i:02d}}.py")
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            if CONVENTION == "annotations":
                func = next(
                    node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == f"transform_{{i}}"
                )
                self.assertIsNotNone(func.returns, f"mod{{i:02d}} 缺少返回注解")
                self.assertTrue(
                    all(arg.annotation is not None for arg in func.args.args),
                    f"mod{{i:02d}} 缺少参数注解",
                )
            elif CONVENTION == "module_all":
                mod = importlib.import_module(f"src.mod{{i:02d}}")
                self.assertIn(
                    f"transform_{{i}}", getattr(mod, "__all__", []), f"mod{{i:02d}} __all__"
                )
            elif CONVENTION == "no_fstring":
                joined = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]
                self.assertFalse(joined, f"mod{{i:02d}} 仍在使用 f-string")


if __name__ == "__main__":
    unittest.main()
'''


def generate_modules(count: int, lines: int, kind: str = "plain") -> dict[str, str]:
    """生成 count 个模块；每个模块 TARGET 不同，初始实现都是错的。"""
    files: dict[str, str] = {"src/__init__.py": ""}
    per_file = max(6, int(lines) // max(1, int(count)))
    for index in range(count):
        target = TARGETS[index % len(TARGETS)]
        body: list[str] = [
            f'"""模块 {index}：TARGET={target}。"""',
            "",
            f"TARGET = {target!r}",
            "",
            f"def transform_{index}(value):",
        ]
        if kind == "fstring":
            body.append("    return f'{value}'")
        else:
            body.append("    return value")
        body.append("")
        while len(body) < per_file:
            body.append(f"CONST_{index}_{len(body)} = {len(body)}")
        files[f"src/mod{index:02d}.py"] = "\n".join(body) + "\n"
    return files


def expand(spec: dict) -> dict[str, str]:
    kind = str(spec.get("kind") or "modules")
    count = int(spec.get("count") or 20)
    lines = int(spec.get("lines") or 3000)
    convention = str(spec.get("convention") or "annotations")
    if kind not in {"modules", "fstring"}:
        raise ValueError(f"unknown generator kind: {kind}")
    files = generate_modules(count, lines, kind)
    files["tests/__init__.py"] = ""
    files["tests/test_acceptance.py"] = _ACCEPTANCE.format(
        count=count, kind=kind, convention=convention
    )
    return files
