"""卡 37（spill token 预算 + present）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent


class SpillTokenBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-spill-tok-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self):
        agent = build_agent(Config(workspace=self.dir, arm="L", max_steps=2), llm=MockLLM([]), session_id="sp")
        self.addCleanup(agent.close)
        return agent

    def test_cjk_output_spills_on_token_budget_not_char(self):
        """20000 个汉字 ≈ 13k token：字符阈值(30k)下不会 spill，token 阈值(8k)下会。"""
        agent = self._agent()
        # -X utf8 让子进程 stdout 走 UTF-8：Windows CI 的 cp1252 会拒绝直接 print 汉字
        command = "python -X utf8 -c \"print('\u5b57' * 20000)\""
        result = agent.pipeline.execute_batch([ToolCall("c1", "bash", {"command": command})])[0]
        self.assertFalse(result.is_error, result.content)
        self.assertIn("spilled", result.content, "CJK 高密度输出必须按 token 触发 spill")
        spill = agent.services.spill_dir / "c1.txt"
        self.assertTrue(spill.is_file())

    def test_small_output_not_spilled(self):
        agent = self._agent()
        result = agent.pipeline.execute_batch([ToolCall("c1", "bash", {"command": "echo hello"})])[0]
        self.assertEqual(result.content.strip(), "hello")
        self.assertNotIn("spilled", result.content)


class PresentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-present-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _agent(self):
        agent = build_agent(Config(workspace=self.dir, arm="L", max_steps=2), llm=MockLLM([]), session_id="p")
        self.addCleanup(agent.close)
        return agent

    def test_present_writes_deliverable_event(self):
        agent = self._agent()
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "present", {"files": ["a.py"], "note": "完成"})]
        )[0]
        self.assertFalse(result.is_error, result.content)
        self.assertIn("a.py", result.content)
        events = [e for e in agent.log.read() if e.type == "deliverable"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["files"], ["a.py"])

    def test_present_missing_file_is_error(self):
        agent = self._agent()
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "present", {"files": ["nope.py"]})]
        )[0]
        self.assertTrue(result.is_error)
        self.assertIn("file not found", result.content)


if __name__ == "__main__":
    unittest.main()
