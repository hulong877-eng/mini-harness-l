"""记忆改进：atomic 写入 + remember 动作（agent 能写长期约定，但走审批）。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.approval import AutoApprove, DenyAll
from mini_harness.memory import DocStore
from mini_harness.plan import tool_is_write


class MemoryWriteGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-mem-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    # ---- atomic 写入（评审短板 #3）----

    def test_upsert_note_leaves_no_tmp_file(self):
        store = DocStore(self.dir, include_home_notes=False)
        store.upsert_note("要记住的约定")
        store.upsert_note("要记住的约定")  # 再次 upsert 也走 atomic
        self.assertTrue((self.dir / "AGENTS.md").is_file())
        self.assertEqual(list(self.dir.glob("*.tmp")), [], "atomic 写完后不应留下 .tmp")

    def test_forget_leaves_no_tmp_file(self):
        store = DocStore(self.dir, include_home_notes=False)
        store.upsert_note("待删")
        from mini_harness.memory import note_id
        store.forget(note_id("待删"))
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    # ---- remember 是写操作（评审短板 #1，但走审批防自注入）----

    def test_tool_is_write_classifies_memory_actions(self):
        self.assertTrue(tool_is_write("memory", {"action": "remember"}))
        self.assertTrue(tool_is_write("memory", {"action": "forget"}))
        self.assertFalse(tool_is_write("memory", {"action": "list"}))
        self.assertFalse(tool_is_write("memory", {"action": "recall"}))

    def test_remember_requires_approval(self):
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2),
            llm=MockLLM([]),
            answerer=DenyAll(),
            session_id="g",
        )
        self.addCleanup(agent.close)
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "memory", {"action": "remember", "note": "不该写进去"})]
        )[0]
        self.assertTrue(result.is_error, result.content)
        self.assertIn("not approved", result.content)
        doc = self.dir / "AGENTS.md"
        self.assertFalse(doc.exists() and "不该写进去" in doc.read_text(encoding="utf-8"))

    def test_remember_writes_when_approved(self):
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2),
            llm=MockLLM([]),
            answerer=AutoApprove(),
            session_id="g2",
        )
        self.addCleanup(agent.close)
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "memory", {"action": "remember", "note": "统一用 httpx", "pinned": True})]
        )[0]
        self.assertFalse(result.is_error, result.content)
        doc = self.dir / "AGENTS.md"
        self.assertIn("统一用 httpx", doc.read_text(encoding="utf-8"))
        self.assertEqual(list(self.dir.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
