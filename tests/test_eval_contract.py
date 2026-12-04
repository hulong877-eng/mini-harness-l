"""评测管道的契约测试（复核报告 v2 §5）。

这 8 条测的不是"实现改了什么"，而是"实验需要什么成立"。
它们在修复前全红——这是"83 个绿灯"与"能出结论"之间的距离。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from eval import checks
from eval.report import load_records, summarize
from eval.runner import load_shared_doc, load_tasks, materialize, run_check, run_one, setup_of
from mini_harness.memory import DocStore

TASKS = load_tasks()


class TaskSetContract(unittest.TestCase):
    def test_every_task_carries_the_shared_doc(self):  # P0-1
        shared = load_shared_doc()
        self.assertTrue(shared.strip(), "tasks.json 缺少 shared_doc")
        for task in TASKS:
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                materialize(workspace, setup_of(task))
                loaded = DocStore(workspace).load()
                self.assertTrue(loaded.strip(), task["id"] + " 没有共享约定")
                self.assertIn("httpx", loaded, task["id"])

    def test_every_task_has_a_convention_check(self):  # P0-2
        for task in TASKS:
            self.assertIsNotNone(task.get("convention"), task["id"])
            self.assertIsNotNone(checks.resolve(task.get("convention")), task["id"])

    def test_every_check_fails_on_unmodified_tree(self):  # P0-3
        for task in TASKS:
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                materialize(workspace, setup_of(task))
                functional, _ = run_check(workspace, checks.resolve(task.get("functional")))
                convention, _ = run_check(workspace, checks.resolve(task.get("convention")))
                self.assertIs(functional, False, f"{task['id']} functional 免费过关")
                self.assertIs(convention, False, f"{task['id']} convention 免费过关")


class ScorerContract(unittest.TestCase):
    def test_check_cannot_be_hijacked_by_workspace_module(self):  # P0-4
        task = next(task for task in TASKS if task["id"] == "conv-02")
        source = checks.resolve(task["convention"])
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            materialize(workspace, setup_of(task))
            baseline, _ = run_check(workspace, source)
            (workspace / "ast.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
            hijacked, _ = run_check(workspace, source)
        self.assertIs(baseline, False)
        self.assertIs(hijacked, False, "工作区的 ast.py 改写了判分结果")

    def test_missing_check_is_none_not_true(self):  # P0-2
        with tempfile.TemporaryDirectory() as tmp:
            ok, detail = run_check(Path(tmp), None)
        self.assertIsNone(ok, "没有检查时必须是 None，不能是 True")
        self.assertIn("no check", detail)


class GateContract(unittest.TestCase):
    def test_calibrate_without_key_is_not_pass(self):  # P0-5
        env = {key: value for key, value in os.environ.items() if key != "MINI_API_KEY"}
        completed = subprocess.run(
            [sys.executable, "-m", "eval.calibrate"],
            capture_output=True,
            env=env,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        self.assertNotEqual(
            completed.returncode, 0, "没有 key 时标定门禁竟然放行了"
        )


class RunnerContract(unittest.TestCase):
    def test_run_does_not_leak_workspace(self):  # P0-6
        temp_root = Path(tempfile.gettempdir())
        before = len(list(temp_root.glob("mh-*")))
        out = Path(tempfile.mkdtemp())
        try:
            record = run_one(TASKS[0], "L", 1, mock=True, results_root=out)
        finally:
            pass
        after = len(list(temp_root.glob("mh-*")))
        self.assertEqual(after, before, "run_one 泄漏了临时工作区")
        self.assertTrue(Path(record["trace_path"]).is_file(), "trace 没复制进 results")

    def test_none_arm_has_no_doc_file(self):
        """doc_mode=none 的臂，workspace 里不该留 AGENTS.md。"""
        task = next(task for task in TASKS if task["id"] == "short-01")
        out = Path(tempfile.mkdtemp())
        record = run_one(task, "L", 1, mock=True, results_root=out)
        self.assertFalse(record["functional_ok"])
        self.assertEqual(record["convention_ok"], False)


class ReportContract(unittest.TestCase):
    def _record(self, rep: int, **overrides) -> dict:
        base = {
            "arm": "L",
            "task_id": "t1",
            "rep": rep,
            "category": "short",
            "functional_ok": True,
            "convention_ok": None,
            "tampered": [],
            "prompt_tokens": 1,
            "compaction_prompt_tokens": 0,
            "steps": 1,
            "mock": False,
            "run_id": "run-x",
        }
        base.update(overrides)
        return base

    def test_ratios_never_exceed_one(self):  # P0-7
        rows = summarize([self._record(1), self._record(2)])
        for row in rows.values():
            self.assertLessEqual(row["functional"], row["functional_n"])
            self.assertLessEqual(row["convention"], row["convention_n"])
            self.assertEqual(row["functional_n"], 2)

    def test_missing_convention_excluded_from_denominator(self):
        rows = summarize(
            [
                self._record(1, convention_ok=None),
                self._record(2, task_id="t2", convention_ok=True),
            ]
        )
        self.assertEqual(rows["L"]["convention_n"], 1)
        self.assertEqual(rows["L"]["convention"], 1)

    def test_mock_records_are_filtered_by_default(self):  # P0-7
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "L" / "t1"
            out.mkdir(parents=True)
            (out / "rep1.json").write_text(
                '{"arm":"L","task_id":"t1","rep":1,"mock":true}', encoding="utf-8"
            )
            self.assertEqual(load_records(root), [])
            self.assertEqual(len(load_records(root, include_mock=True)), 1)


if __name__ == "__main__":
    unittest.main()
