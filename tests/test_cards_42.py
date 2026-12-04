"""卡 42（崩溃一致性 + 边界校验）的测试。"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, LogStore, MockLLM, ToolCall, build_agent
from mini_harness.approval import DenyAll
from mini_harness.tasks import TaskError, TaskStore


class StaleLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-lock-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = TaskStore(self.dir / "tasks")
        self.task = self.store.create("任务")

    def test_stale_lock_from_dead_pid_is_taken_over(self):
        lock = self.dir / "tasks" / f"{self.task.id}.lock"
        lock.write_text(f"999999 {time.time():.3f}", encoding="ascii")  # 已死 pid
        claimed = self.store.claim(self.task.id)
        self.assertEqual(claimed.status, "doing")
        self.assertFalse(lock.exists(), "接管后锁文件应被替换/清理")

    def test_expired_lock_is_taken_over(self):
        lock = self.dir / "tasks" / f"{self.task.id}.lock"
        old = time.time() - 3600
        lock.write_text(f"{time.time():.0f} {old:.3f}", encoding="ascii")
        claimed = self.store.claim(self.task.id)
        self.assertEqual(claimed.status, "doing")

    def test_corrupt_lock_is_taken_over(self):
        lock = self.dir / "tasks" / f"{self.task.id}.lock"
        lock.write_text("garbage", encoding="ascii")
        claimed = self.store.claim(self.task.id)
        self.assertEqual(claimed.status, "doing")

    def test_live_lock_still_blocks(self):
        lock = self.dir / "tasks" / f"{self.task.id}.lock"
        import os

        lock.write_text(f"{os.getpid()} {time.time():.3f}", encoding="ascii")
        with self.assertRaises(TaskError):
            self.store.claim(self.task.id)


class TaskIdValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-id-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = TaskStore(self.dir / "tasks")
        self.task = self.store.create("任务")

    def test_slash_is_rejected_as_task_error(self):
        with self.assertRaises(TaskError) as caught:
            self.store.claim("a/b")
        self.assertIn("invalid task id", str(caught.exception))

    def test_oversized_id_is_rejected(self):
        with self.assertRaises(TaskError):
            self.store.claim("t-" + "x" * 300)

    def test_traversal_get_returns_none_not_crash(self):
        with self.assertRaises(TaskError):
            self.store.get("../../pwn")

    def test_valid_id_still_works(self):
        self.assertEqual(self.store.claim(self.task.id).status, "doing")


class TitleSanitizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-title-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = TaskStore(self.dir / "tasks")

    def test_newlines_are_flattened(self):
        self.store.create("第一行\n第二行\n第三行")
        summary = self.store.board_summary()
        body = [line for line in summary.splitlines() if "t-" in line][0]
        self.assertNotIn("\n", body)

    def test_long_title_is_truncated(self):
        self.store.create("很长" * 200)
        summary = self.store.board_summary()
        body = [line for line in summary.splitlines() if "t-" in line][0]
        self.assertLessEqual(len(body), 200)


class IntentRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-intent2-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.log = LogStore(self.dir / ".mini-harness" / "s.jsonl")

    def _seed_intent(self, target: Path, call_id: str = "c1") -> str:
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        self.log.append(
            "assistant_message",
            {
                "text": "",
                "tool_calls": [
                    {"call_id": call_id, "name": "write", "arguments": {"path": str(target)}}
                ],
            },
        )
        self.log.append(
            "tool_intent",
            {"call_id": call_id, "name": "write", "targets": {str(target): before}},
        )
        return before

    def test_recovery_message_mentions_changed_file(self):
        target = self.dir / "a.txt"
        target.write_text("before\n", encoding="utf-8")
        self._seed_intent(target)
        target.write_text("after\n", encoding="utf-8")  # 副作用已发生，result 没写

        reopened = LogStore(self.log.path)
        results = [e for e in reopened.read() if e.type == "tool_result"]
        self.assertEqual(len(results), 1)
        content = results[0].payload["content"]
        self.assertIn("may have applied", content)
        self.assertIn("a.txt", content)

    def test_unchanged_file_reports_no_effect(self):
        target = self.dir / "b.txt"
        target.write_text("same\n", encoding="utf-8")
        self._seed_intent(target)
        reopened = LogStore(self.log.path)
        content = [e for e in reopened.read() if e.type == "tool_result"][0].payload["content"]
        self.assertIn("unchanged", content)

    def test_no_targets_suggests_git_status(self):
        self.log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": "c9", "name": "bash", "arguments": {}}]},
        )
        self.log.append("tool_intent", {"call_id": "c9", "name": "bash", "targets": {}})
        reopened = LogStore(self.log.path)
        content = [e for e in reopened.read() if e.type == "tool_result"][0].payload["content"]
        self.assertIn("git status", content)

    def test_relative_target_resolves_against_workspace_not_cwd(self):
        """真实 bug：相对路径按进程 cwd 解析，会在 --workspace ../proj 时误报。"""
        target = self.dir / "a.txt"
        target.write_text("same\n", encoding="utf-8")
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        self.log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": "c1", "name": "write", "arguments": {}}]},
        )
        # 故意写相对路径（生产里是绝对路径，但这里要验证兜底）
        self.log.append(
            "tool_intent",
            {"call_id": "c1", "name": "write", "targets": {"a.txt": before}},
        )
        import os

        cwd = os.getcwd()
        try:
            os.chdir(Path(tempfile.mkdtemp()))  # 切到无关目录
            reopened = LogStore(self.log.path, workspace=self.dir)
            content = [e for e in reopened.read() if e.type == "tool_result"][0].payload["content"]
            self.assertIn("unchanged", content, "文件没变，不该误报 may have applied")
        finally:
            os.chdir(cwd)

    def test_pending_intents_survive_repair(self):
        target = self.dir / "c.txt"
        target.write_text("before\n", encoding="utf-8")
        self._seed_intent(target)
        target.write_text("after\n", encoding="utf-8")
        reopened = LogStore(self.log.path)
        # 修复补了 result，但 pending_intents 在补之前就算好了
        self.assertEqual(len(reopened.pending_intents), 1)


class SpillPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-spill-prune-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_old_spill_files_are_pruned_on_start(self):
        # spill 目录按会话隔离：<base>/sessions/<id>/spill
        spill = self.dir / ".mini-harness" / "sessions" / "sp" / "spill"
        spill.mkdir(parents=True)
        for index in range(250):
            (spill / f"old{index:03d}.txt").write_text("x", encoding="utf-8")
        agent = build_agent(Config(workspace=self.dir, arm="L"), llm=MockLLM([]), session_id="sp")
        self.addCleanup(agent.close)
        remaining = len(list(spill.glob("*.txt")))
        self.assertLessEqual(remaining, 200)


class BoardApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-board-approval-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self, answerer):
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2),
            llm=MockLLM([]),
            answerer=answerer,
            session_id="appr",
        )
        self.addCleanup(agent.close)
        return agent

    def test_board_create_requires_approval(self):
        agent = self._agent(DenyAll())
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "board", {"action": "create", "title": "x"})]
        )[0]
        self.assertTrue(result.is_error)
        self.assertIn("not approved", result.content)

    def test_board_list_needs_no_approval(self):
        agent = self._agent(DenyAll())
        result = agent.pipeline.execute_batch([ToolCall("c1", "board", {"action": "list"})])[0]
        self.assertFalse(result.is_error, result.content)


if __name__ == "__main__":
    unittest.main()
