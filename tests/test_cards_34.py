"""卡 34（任务板 board / TaskStore）的测试。"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.tasks import ConflictError, TaskError, TaskStore


class TaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-board-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = TaskStore(self.dir / "tasks")

    def test_create_and_dependencies(self):
        t1 = self.store.create("任务 1")
        t3 = self.store.create("任务 3", depends_on=[t1.id])
        self.assertEqual(self.store.get(t1.id).status, "pending")
        self.assertEqual(self.store.get(t3.id).depends_on, [t1.id])

    def test_claim_requires_deps_done(self):
        t1 = self.store.create("任务 1")
        t3 = self.store.create("任务 3", depends_on=[t1.id])
        with self.assertRaises(TaskError) as caught:
            self.store.claim(t3.id)
        self.assertIn(t1.id, str(caught.exception))

    def test_persists_across_reopen(self):
        self.store.create("持久任务")
        reopened = TaskStore(self.dir / "tasks")
        self.assertEqual(len(reopened.list()), 1)
        self.assertEqual(reopened.list()[0].title, "持久任务")

    def test_cycle_is_rejected(self):
        t1 = self.store.create("任务 1")
        t2 = self.store.create("任务 2", depends_on=[t1.id])
        # 让 t1 反过来依赖 t2 → 成环，必须拒绝
        with self.assertRaises(TaskError) as caught:
            self.store.update(t1.id, depends_on=[t2.id])
        self.assertIn("cycle", str(caught.exception))
        # 磁盘上 t1 的依赖没被改
        self.assertEqual(self.store.get(t1.id).depends_on, [])

    def test_create_with_missing_dep_rejected(self):
        with self.assertRaises(TaskError):
            self.store.create("任务", depends_on=["t-nonexistent"])
        self.assertEqual(self.store.list(), [])

    def test_claim_blocked_task_rejected(self):
        t1 = self.store.create("任务 1")
        self.store.update(t1.id, status="blocked")
        with self.assertRaises(TaskError) as caught:
            self.store.claim(t1.id)
        self.assertIn("blocked", str(caught.exception))

    def test_done_then_done_is_idempotent(self):
        t1 = self.store.create("任务 1")
        self.store.claim(t1.id)
        first = self.store.done(t1.id, "完成")
        second = self.store.done(t1.id, "again")
        self.assertEqual(first.status, "done")
        self.assertEqual(second.status, "done")
        self.assertEqual(second.version, first.version, "终态重复 done 不该 bump version")

    def test_corrupt_json_is_skipped_with_warning(self):
        t1 = self.store.create("好任务")
        bad = self.dir / "tasks" / "t-bad.json"
        bad.write_text("{ not valid json", encoding="utf-8")
        tasks = self.store.list()
        self.assertEqual([task.id for task in tasks], [t1.id])

    def test_concurrent_claim_exactly_one_wins(self):
        t1 = self.store.create("任务 1")
        results = []

        def do_claim():
            try:
                self.store.claim(t1.id, owner=threading.current_thread().name)
                results.append("ok")
            except (ConflictError, TaskError):
                results.append("conflict")

        threads = [threading.Thread(target=do_claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(results.count("ok"), 1, f"恰好一个成功，实际 {results}")

    def test_board_summary_only_unfinished(self):
        t1 = self.store.create("任务 1")
        self.store.create("任务 2")
        self.store.claim(t1.id)
        self.store.done(t1.id, "done")
        summary = self.store.board_summary()
        self.assertNotIn(t1.id, summary)
        self.assertIn(t2.id if False else "任务 2", summary)

    def test_all_done_and_progress(self):
        self.assertFalse(self.store.all_done())  # 空板不算完成
        t1 = self.store.create("任务 1")
        self.store.claim(t1.id)
        self.store.done(t1.id)
        self.assertTrue(self.store.all_done())
        done, total, blocked = self.store.progress()
        self.assertEqual((done, total, blocked), (1, 1, 0))


class BoardToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-board-tool-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self):
        agent = build_agent(Config(workspace=self.dir, arm="L", max_steps=2), llm=MockLLM([]), session_id="b")
        self.addCleanup(agent.close)
        return agent

    def _run(self, agent, arguments):
        return agent.pipeline.execute_batch([ToolCall("c1", "board", arguments)])[0]

    def test_board_tool_registered_and_create(self):
        agent = self._agent()
        self.assertIn("board", agent.registry.names())
        result = self._run(agent, {"action": "create", "title": "写测试"})
        self.assertFalse(result.is_error, result.content)
        self.assertIn("created t-", result.content)

    def test_board_tool_claim_without_deps(self):
        agent = self._agent()
        self._run(agent, {"action": "create", "title": "任务 1"})
        self._run(agent, {"action": "create", "title": "任务 2"})
        # 用任务板对象直接造依赖
        store = agent.services.board
        task2 = [t for t in store.list() if t.title == "任务 2"][0]
        task1 = [t for t in store.list() if t.title == "任务 1"][0]
        store.update(task2.id, depends_on=[task1.id])
        result = self._run(agent, {"action": "claim", "task_id": task2.id})
        self.assertTrue(result.is_error)
        self.assertIn(task1.id, result.content)


if __name__ == "__main__":
    unittest.main()
