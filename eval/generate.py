"""卡 46：生成式任务工作区。

6 个真实 long 任务需要 18-24 个文件、3000+ 行。把它们直接写进 tasks.json 会让
文件膨胀到 700KB+，所以用确定性生成器 + `setup_from` 描述符。

生成规则固定（同参数同输出），因此 tasks_sha256 仍然稳定可复现。
"""

from __future__ import annotations


def generate_modules(count: int, lines: int, kind: str = "plain") -> dict[str, str]:
    """生成 count 个模块，总行数约 lines。"""
    files: dict[str, str] = {"src/__init__.py": ""}
    per_file = max(4, int(lines) // max(1, int(count)))
    for index in range(count):
        body: list[str] = [f'"""模块 {index}：一个函数 + 一堆常量。"""', ""]
        if kind == "fstring":
            body.append(f"def transform_{index}(value):")
            body.append(f"    return f'{{value}}'")
        else:
            body.append(f"def transform_{index}(value):")
            body.append(f"    return value + {index + 1}")
        body.append("")
        while len(body) < per_file:
            body.append(f"CONST_{index}_{len(body)} = {len(body)}")
        files[f"src/mod{index:02d}.py"] = "\n".join(body) + "\n"
    return files


def expand(spec: dict) -> dict[str, str]:
    kind = str(spec.get("kind") or "modules")
    count = int(spec.get("count") or 20)
    lines = int(spec.get("lines") or 3000)
    if kind not in {"modules", "fstring"}:
        raise ValueError(f"unknown generator kind: {kind}")
    return generate_modules(count, lines, kind)
