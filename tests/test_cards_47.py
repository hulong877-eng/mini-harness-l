"""无进展熔断：同一调用重复到上限就中止本轮。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent


class NoProgressBreakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-noprog-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self, calls: int, max_steps: int = 40):
        script = [
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "bash", {"command": "echo same"})])
            for i in range(calls)
        ]
        script.append(LLMResponse(text="done"))
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=max_steps),
            llm=MockLLM(script),
            session_id="noprog",
        )
        self.addCleanup(agent.close)
        return agent

    def test_repeated_identical_call_aborts_before_max_steps(self):
        agent = self._agent(calls=30, max_steps=40)
        result = agent.run_turn("重复同一个命令")
        self.assertEqual(result.reason, "no_progress")
        self.assertLess(result.steps, 40, "应当在步数上限之前中止")
        self.assertGreaterEqual(result.steps, 8, "要跑到 hard_limit 才停")

    def test_notice_explains_why(self):
        agent = self._agent(calls=30, max_steps=40)
        agent.run_turn("重复同一个命令")
        notices = [
            event for event in agent.log.read()
            if event.type == "notice" and event.payload.get("kind") == "no_progress"
        ]
        self.assertEqual(len(notices), 1)
        self.assertIn("无进展", notices[0].payload["text"])

    def test_turn_end_is_still_derivable(self):
        agent = self._agent(calls=30, max_steps=40)
        agent.run_turn("重复同一个命令")
        ends = [e for e in agent.log.read() if e.type == "turn_end"]
        self.assertEqual(ends[-1].payload["reason"], "no_progress")
        self.assertEqual(agent.log.dangling_calls(), [], "中止后不该留下悬挂调用")

    def test_different_arguments_do_not_trip_it(self):
        script = [
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "bash", {"command": f"echo {i}"})])
            for i in range(12)
        ]
        script.append(LLMResponse(text="done"))
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=40),
            llm=MockLLM(script),
            session_id="varied",
        )
        self.addCleanup(agent.close)
        result = agent.run_turn("每次参数都不同")
        self.assertNotEqual(result.reason, "no_progress", "参数不同不算无进展")


if __name__ == "__main__":
    unittest.main()
