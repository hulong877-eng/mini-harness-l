"""卡 48：任务板变更日志（对齐 DSH agent-team 的 journal）。

任务文件是"当前状态"，journal 是"怎么变成这个状态"——出问题能回放。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mini_harness.tasks import TaskError, TaskStore


class BoardJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.store = TaskStore(self.dir / "board")

    def test_mutations_are_journaled_in_order(self):
        first = self.store.create("读源码")
        second = self.store.create("写报告", depends_on=[first.id])
        self.store.claim(first.id)
        self.store.done(first.id, "ok")

        events = self.store.journal()
        self.assertEqual([e["event"] for e in events], ["created", "created", "claimed", "done"])
        self.assertEqual(events[0]["task_id"], first.id)
        self.assertEqual(events[1]["depends_on"], [first.id])
        self.assertEqual(events[2]["actor"], "agent")
        self.assertEqual(events[3]["status"], "done")

    def test_rejected_mutations_leave_no_trace(self):
        first = self.store.create("A")
        second = self.store.create("B", depends_on=[first.id])
        before = len(self.store.journal())
        # 真成环：A 反过来依赖 B
        with self.assertRaises(TaskError):
            self.store.update(first.id, depends_on=[second.id])
        # 依赖不存在
        with self.assertRaises(TaskError):
            self.store.create("坏依赖", depends_on=["t-deadbeef"])
        self.assertEqual(len(self.store.journal()), before, "失败的操作不该写日志")

    def test_journal_is_append_only_jsonl(self):
        self.store.create("A")
        self.store.create("B")
        rows = [json.loads(line) for line in self.store.journal_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn("ts", row)
            self.assertIn("version", row)

    def test_limit_returns_the_newest(self):
        created = [self.store.create(f"任务{index}") for index in range(5)]
        recent = self.store.journal(limit=2)
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[-1]["task_id"], created[-1].id)


if __name__ == "__main__":
    unittest.main()
