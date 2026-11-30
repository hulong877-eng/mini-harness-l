"""正向对照：每个命名判分都必须存在能通过的样例。

理由：`t=0 判别力`只证明检查会失败，不证明它**能**通过。
v6 就踩过：`module_all` 要求 `src/__init__.py` 也定义 `__all__`，
于是所有臂永久失败 —— 一个永远为假的检查会让 doc 效应凭空消失，
而 t=0 测试全绿。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from eval import checks
from eval.runner import run_check

SAMPLES: dict[str, dict[str, str]] = {
    "annotations": {
        "src/m.py": "def f(x: int) -> int:\n    return x\n",
    },
    "no_print": {
        "src/m.py": (
            "import logging\n\n\ndef f(x: int) -> int:\n"
            "    logging.info('%s', x)\n    return x\n"
        ),
    },
    "httpx_only": {
        "src/m.py": "import httpx\n\n\ndef f(x: int) -> int:\n    return x\n",
    },
    "app_error": {
        "src/errors.py": "class AppError(Exception):\n    pass\n",
        "src/m.py": (
            "from src.errors import AppError\n\n\n"
            "def f(x: int) -> int:\n"
            "    if x < 0:\n"
            "        raise AppError('bad')\n"
            "    return x\n"
        ),
    },
    "app_error_code": {
        "src/errors.py": "class AppError(Exception):\n    pass\n",
        "src/m.py": (
            "from src.errors import AppError\n\n\n"
            "def f(x: int) -> int:\n"
            "    if x < 0:\n"
            "        raise AppError('bad', error_code=400)\n"
            "    return x\n"
        ),
    },
    "no_fstring": {
        "src/m.py": "def f(x: int) -> str:\n    return '%s' % x\n",
    },
    "module_all": {
        "src/m.py": "__all__ = ['f']\n\n\ndef f(x: int) -> int:\n    return x\n",
    },
}


class PositiveControlTests(unittest.TestCase):
    def test_every_named_check_has_a_passing_sample(self):
        missing = set(checks.CHECKS) - set(SAMPLES)
        self.assertEqual(missing, set(), f"这些检查没有正向样例：{sorted(missing)}")

    def test_samples_pass(self):
        for name, files in SAMPLES.items():
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                for relative, content in files.items():
                    path = workspace / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8", newline="")
                ok, detail = run_check(workspace, checks.resolve(name))
                self.assertIs(ok, True, f"{name} 的正向样例没通过：{detail}")

    def test_samples_fail_when_violated(self):
        """反向：把样例改坏一格，检查必须失败（防止检查恒真）。"""
        broken = {
            "annotations": {"src/m.py": "def f(x):\n    return x\n"},
            "no_print": {"src/m.py": "def f(x: int) -> int:\n    print(x)\n    return x\n"},
            "httpx_only": {"src/m.py": "import requests\n"},
            "app_error": {
                "src/errors.py": "class AppError(Exception):\n    pass\n",
                "src/m.py": (
                    "from src.errors import AppError\n\n\n"
                    "def f(x: int) -> int:\n"
                    "    raise ValueError('bad')\n"
                ),
            },
    "app_error_code": {
                "src/errors.py": "class AppError(Exception):\n    pass\n",
                "src/m.py": (
                    "from src.errors import AppError\n\n\n"
                    "def f(x: int) -> int:\n"
                    "    raise AppError('bad')\n"
                ),
            },
            "no_fstring": {"src/m.py": "def f(x: int) -> str:\n    return f'{x}'\n"},
            "module_all": {"src/m.py": "def f(x: int) -> int:\n    return x\n"},
        }
        for name, files in broken.items():
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                for relative, content in files.items():
                    path = workspace / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8", newline="")
                ok, detail = run_check(workspace, checks.resolve(name))
                self.assertIs(ok, False, f"{name} 的违规样例竟然通过了：{detail}")


if __name__ == "__main__":
    unittest.main()
