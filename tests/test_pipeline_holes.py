"""R1–R4 的验收剧本（复核 v3 §2）。

每条对应一个"跑出来的数据两周后不可复现/不可追责"的洞。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from eval import report
from eval.runner import (
    build_plan,
    load_tasks,
    materialize,
    plan_fingerprint,
    run_one,
    tasks_fingerprint,
)
from mini_harness import Config, LLMResponse, LogStore, MockLLM, ToolCall, ToolPipeline, build_agent
from mini_harness.shell import detect_shell
from mini_harness.approval import Approval, AutoApprove
from mini_harness.tools import default_registry


class R1HomeNotesTests(unittest.TestCase):
    """R1：HOME 下的 NOTES.md 不能混进 prompt。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.fake_home = self.dir / "home"
        (self.fake_home / ".mini-harness").mkdir(parents=True)
        (self.fake_home / ".mini-harness" / "NOTES.md").write_text(
            "PRIVATE-NOTE 不该出现在任何 prompt 里\n", encoding="utf-8"
        )
        self.workspace = self.dir / "ws"
        self.workspace.mkdir()

    def _run(self, **config_kwargs):
        llm = MockLLM([LLMResponse(text="ok")])
        config = Config(workspace=self.workspace, arm="Dp", **config_kwargs)
        agent = build_agent(config, llm=llm, state_dir=self.dir / "state")
        agent.run_turn("随便")
        return agent, llm

    def test_home_notes_not_injected_by_default(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "USERPROFILE": str(self.fake_home)}):
            _, llm = self._run()
        rendered = "\n".join(
            str(message.get("content")) for message in llm.calls[0]
        )
        self.assertNotIn("PRIVATE-NOTE", rendered)

    def test_home_notes_injected_only_when_enabled(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.fake_home), "USERPROFILE": str(self.fake_home)}):
            _, llm = self._run(include_home_notes=True)
        rendered = "\n".join(
            str(message.get("content")) for message in llm.calls[0]
        )
        self.assertIn("PRIVATE-NOTE", rendered)


class R3AuditLogTests(unittest.TestCase):
    """R3：被测者不能改自己的审计日志。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_write_into_state_dir_is_refused(self):
        log = LogStore(self.dir / "state" / "session.jsonl")
        approval = Approval(log=log, answerers=[AutoApprove()])
        pipeline = ToolPipeline(default_registry(detect_shell()), approval, self.dir)
        result = pipeline.execute_batch(
            [ToolCall("c1", "write", {"path": ".mini-harness/session.jsonl", "content": "forged"})]
        )[0]
        self.assertTrue(result.is_error)
        self.assertIn(".mini-harness", result.content)
        self.assertFalse((self.dir / ".mini-harness" / "session.jsonl").exists())

    def test_edit_into_state_dir_is_refused(self):
        log = LogStore(self.dir / "state" / "session.jsonl")
        approval = Approval(log=log, answerers=[AutoApprove()])
        pipeline = ToolPipeline(default_registry(detect_shell()), approval, self.dir)
        (self.dir / ".mini-harness").mkdir(exist_ok=True)
        target = self.dir / ".mini-harness" / "session.jsonl"
        target.write_text("original\n", encoding="utf-8")
        result = pipeline.execute_batch(
            [ToolCall("c1", "edit", {"path": ".mini-harness/session.jsonl",
                                     "old_string": "original", "new_string": "forged"})]
        )[0]
        self.assertTrue(result.is_error)
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")

    def test_eval_state_dir_is_outside_workspace(self):
        task = load_tasks()[0]
        out = self.dir / "results"
        record = run_one(task, "L", 1, mock=True, results_root=out)
        state = out / "L" / task["id"] / "state-rep1"
        self.assertTrue((state / "session.jsonl").exists())
        self.assertTrue(Path(record["trace_path"]).is_file())


class R4MaterializeTests(unittest.TestCase):
    """R4：materialize 不能写到工作区之外，且不能留半成品。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()

    def test_escape_is_rejected(self):
        with self.assertRaises(Exception):
            materialize(self.workspace, {"../escaped.txt": "boom"}, shared_doc="# 约定\n")
        self.assertFalse((self.root / "escaped.txt").exists())

    def test_nothing_written_when_any_path_escapes(self):
        setup = {"good.py": "ok\n", "../bad.txt": "boom"}
        with self.assertRaises(Exception):
            materialize(self.workspace, setup, shared_doc="# 约定\n")
        # 校验先于落盘：连合法的 good.py 和 AGENTS.md 都不该出现
        self.assertFalse((self.workspace / "good.py").exists())
        self.assertFalse((self.workspace / "AGENTS.md").exists())

    def test_state_dir_path_is_rejected(self):
        with self.assertRaises(Exception):
            materialize(self.workspace, {".mini-harness/x": "boom"}, shared_doc="")


class R2FingerprintTests(unittest.TestCase):
    """R2：记录必须带环境与任务指纹。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.task = load_tasks()[0]

    def test_record_carries_env_fingerprint(self):
        record = run_one(self.task, "L", 1, mock=True, results_root=self.dir / "r", seed=7)
        env = record["env"]
        for key in (
            "python",
            "platform",
            "context_window",
            "headroom_tokens",
            "tasks_sha256",
            "model_requested",
            "model_served",
            "arm_definition",
            "home_notes",
            "seed",
        ):
            self.assertIn(key, env, key)
        self.assertEqual(env["tasks_sha256"], tasks_fingerprint())
        self.assertEqual(env["arm_definition"], {"doc_mode": "none", "compaction": False})
        self.assertEqual(env["home_notes"], "disabled")
        self.assertEqual(env["seed"], 7)

    def test_report_rejects_mixed_task_sets(self):
        results = self.dir / "r"
        for index, sha in enumerate(("a" * 64, "b" * 64)):
            arm_dir = results / "L" / f"t{index}"
            arm_dir.mkdir(parents=True)
            record = {
                "arm": "L",
                "task_id": f"t{index}",
                "rep": 1,
                "category": "short",
                "functional_ok": True,
                "convention_ok": None,
                "tampered": [],
                "prompt_tokens": 1,
                "compaction_prompt_tokens": 0,
                "steps": 1,
                "mock": False,
                "run_id": "run-x",
                "env": {"tasks_sha256": sha},
            }
            (arm_dir / "rep1.json").write_text(json.dumps(record), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(report.main(["--results", str(results)]), 3)
            self.assertEqual(
                report.main(["--results", str(results), "--allow-mixed"]), 0
            )


class ShuffleTests(unittest.TestCase):
    """跑序必须打散且可复现。"""

    def test_same_seed_same_order(self):
        tasks = load_tasks()
        arms = ["L", "LC", "Dv", "Dp", "DvC", "DpC"]
        first = build_plan(arms, tasks, 2, seed=42)
        second = build_plan(arms, tasks, 2, seed=42)
        self.assertEqual([(a, t["id"], r) for a, t, r in first],
                         [(a, t["id"], r) for a, t, r in second])

    def test_order_is_not_grouped_by_arm(self):
        tasks = load_tasks()
        arms = ["L", "LC", "Dv", "Dp", "DvC", "DpC"]
        plan = build_plan(arms, tasks, 1, seed=1)
        arm_sequence = [arm for arm, _, _ in plan]
        # 未打散时相邻 16 个都是同一个臂
        grouped = sum(
            1 for i in range(len(arm_sequence) - 1) if arm_sequence[i] == arm_sequence[i + 1]
        )
        self.assertLess(grouped, len(arm_sequence) - len(arms))


class ArchiveTests(unittest.TestCase):
    """session 日志必须归档；重跑同一格不能覆盖上一轮证据。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = Path(self._tmp.name) / "results"
        self.task = load_tasks()[0]

    def test_session_archived_next_to_trace(self):
        record = run_one(self.task, "L", 1, mock=True, results_root=self.out)
        cell = self.out / "L" / self.task["id"]
        self.assertTrue((cell / "rep1.session.jsonl").is_file())
        self.assertTrue(Path(record["trace_path"]).is_file())

    def test_rerun_same_cell_keeps_both_runs(self):
        first = run_one(self.task, "L", 1, mock=True, results_root=self.out)
        second = run_one(self.task, "L", 1, mock=True, results_root=self.out)
        self.assertNotEqual(first["run_id"], second["run_id"])
        cell = self.out / "L" / self.task["id"]
        self.assertEqual(len(sorted(cell.glob("rep1*.session.jsonl"))), 2)
        self.assertEqual(len(sorted(cell.glob("rep1*.json"))), 2)


class PlanFingerprintTests(unittest.TestCase):
    """同 seed 同 reps 必须同 hash；改任一项都要变。"""

    def setUp(self) -> None:
        self.tasks = load_tasks()
        self.arms = ["L", "DpC"]

    def test_same_seed_same_reps_same_hash(self):
        first = plan_fingerprint(build_plan(self.arms, self.tasks, 2, seed=7))
        second = plan_fingerprint(build_plan(self.arms, self.tasks, 2, seed=7))
        self.assertEqual(first, second)

    def test_reps_changes_hash(self):
        one = plan_fingerprint(build_plan(self.arms, self.tasks, 1, seed=7))
        two = plan_fingerprint(build_plan(self.arms, self.tasks, 2, seed=7))
        self.assertNotEqual(one, two)

    def test_seed_changes_hash(self):
        a = plan_fingerprint(build_plan(self.arms, self.tasks, 1, seed=7))
        b = plan_fingerprint(build_plan(self.arms, self.tasks, 1, seed=8))
        self.assertNotEqual(a, b)


if __name__ == "__main__":
    unittest.main()
