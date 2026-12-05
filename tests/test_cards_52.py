"""P1-7：判分隔离的攻击用例。

两条要分开：
1. 工作区放 json.py / sitecustomize.py 不能劫持判分；
2. 判分脚本自己坏了，要报"评分器故障"，而不是判学生 0 分。
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from eval.runner import run_check


class JudgeIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-judge-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "answer.py").write_text("VALUE = 42\n", encoding="utf-8")

    def test_json_py_in_workspace_cannot_hijack(self):
        """工作区放一个 json.py，判分用的还是标准库 json。"""
        (self.dir / "json.py").write_text(
            "def loads(*a, **k):\n    raise RuntimeError('hijacked')\n", encoding="utf-8"
        )
        ok, detail = run_check(
            self.dir, "import json; assert json.loads('[1]') == [1]\nassert __import__('answer').VALUE == 42"
        )
        self.assertTrue(ok, detail)

    def test_sitecustomize_is_not_loaded(self):
        """工作区放 sitecustomize.py 不能注入。"""
        (self.dir / "sitecustomize.py").write_text(
            "raise RuntimeError('should not be imported')\n", encoding="utf-8"
        )
        ok, detail = run_check(self.dir, "assert __import__('answer').VALUE == 42")
        self.assertTrue(ok, detail)

    def test_wrong_answer_still_fails(self):
        ok, _ = run_check(self.dir, "assert __import__('answer').VALUE == 999")
        self.assertFalse(ok)

    def test_missing_student_module_counts_as_failure(self):
        """学生代码缺东西导致导入失败 = 没做对，判 False 而不是"评分器故障"。"""
        state, _ = run_check(self.dir, "from src.parse import first\nassert first([]) is None")
        self.assertIs(state, False)

    def test_syntax_error_in_check_is_reported_separately(self):
        state, detail = run_check(self.dir, "def broken(:\n")
        self.assertIsNone(state)
        self.assertIn("check crashed", detail)


if __name__ == "__main__":
    unittest.main()
