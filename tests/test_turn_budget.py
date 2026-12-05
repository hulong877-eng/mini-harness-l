"""单轮累计 token 预算：参数每次不同的长命令循环，重复守卫抓不到，靠这条兜底。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent


class TurnTokenBudgetTests(unittest.TestCase):
    def _agent(self, *, budget: int, script_len: int = 10):
        workspace = Path(tempfile.mkdtemp())
        (workspace / "a.txt").write_text("x\n", encoding="utf-8")
        script = [
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "ls", {"path": "."})])
            for i in range(script_len)
        ]
        # MockLLM 每次 100 prompt + 20 completion = 120 token/步
        cfg = Config(
            workspace=workspace,
            arm="L",
            max_steps=10,
            max_turn_tokens=budget,
        )
        return build_agent(cfg, llm=MockLLM(script), session_id="budget")

    def test_budget_stops_the_turn(self):
        agent = self._agent(budget=300)  # 300 / 120 = 2.5 → 第 4 步开始前停
        self.addCleanup(agent.close)
        result = agent.run_turn("跑很多步")
        self.assertEqual(result.reason, "budget")
        self.assertEqual(result.steps, 3)
        kinds = [e.payload["kind"] for e in agent.log.read() if e.type == "notice"]
        self.assertIn("budget", kinds)

    def test_zero_budget_disables_the_guard(self):
        agent = self._agent(budget=0, script_len=3)
        self.addCleanup(agent.close)
        result = agent.run_turn("跑三步")
        self.assertNotEqual(result.reason, "budget")


if __name__ == "__main__":
    unittest.main()
