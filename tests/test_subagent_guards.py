"""卡 47：子 agent 的三条纪律——只读工具、深度上限、token 计入父预算。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, build_agent
from mini_harness.subagent import run_subagent

READ_ONLY = {"read", "grep", "glob", "ls"}


class SubagentGuardTests(unittest.TestCase):
    def _agent(self, depth: int = 1, *, budget: int = 0):
        workspace = Path(tempfile.mkdtemp())
        cfg = Config(
            workspace=workspace,
            arm="L",
            max_steps=3,
            subagent_depth=depth,
            max_turn_tokens=budget,
        )
        return build_agent(cfg, llm=MockLLM([LLMResponse(text="ok")]), session_id="s")

    def test_child_only_gets_read_only_tools(self):
        agent = self._agent(depth=1)
        self.addCleanup(agent.close)
        names = set(agent.registry.names())
        self.assertEqual(names, READ_ONLY, f"子 agent 工具集不对: {sorted(names)}")

    def test_top_level_keeps_full_toolset(self):
        agent = self._agent(depth=0)
        self.addCleanup(agent.close)
        names = set(agent.registry.names())
        self.assertTrue({"write", "bash", "task", "team"} & names, "顶层应保留写/委派工具")

    def test_depth_cap_rejects_grandchild(self):
        workspace = Path(tempfile.mkdtemp())
        cfg = Config(
            workspace=workspace,
            arm="L",
            subagent_depth=1,       # 已经是子 agent
            subagent_max_depth=1,
        )
        result = run_subagent(
            config=cfg,
            llm=MockLLM([]),
            base_dir=workspace / ".mini-harness",
            workspace=workspace,
            task="再派一个",
        )
        self.assertIsNotNone(result.error)
        self.assertIn("delegation depth", result.error)

    def test_subagent_tokens_count_toward_budget(self):
        from mini_harness import ToolCall
        from mini_harness.subagent import SubagentResult

        workspace = Path(tempfile.mkdtemp())
        cfg = Config(workspace=workspace, arm="L", max_steps=5, max_turn_tokens=300)
        script = [
            LLMResponse(tool_calls=[ToolCall("c1", "task", {"description": "读一堆文件"})]),
            LLMResponse(text="ok"),
        ]
        agent = build_agent(cfg, llm=MockLLM(script), session_id="s")
        self.addCleanup(agent.close)

        def fake_subagent(description, max_steps, cancel=None):
            return SubagentResult(
                id="fake", text="done", steps=1, reason="completed",
                prompt_tokens=900, completion_tokens=100, truncated=False,
            )

        agent.services.subagent = fake_subagent
        result = agent.run_turn("继续")
        self.assertEqual(result.reason, "budget")
        self.assertEqual(result.steps, 1)


if __name__ == "__main__":
    unittest.main()
