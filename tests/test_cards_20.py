"""卡 20（subagent）的测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent


class FlakyLLM:
    """每次调用都抛异常，用来验证子 agent 崩了父进程不崩。"""

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        raise RuntimeError("boom")


class SubagentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _parent(self, child_llm, parent_script, max_steps=3):
        config = Config(workspace=self.dir, arm="L", max_steps=max_steps)
        return build_agent(
            config,
            llm=MockLLM(parent_script),
            session_id="parent",
            subagent_llm=child_llm,
        )

    def test_child_work_collapses_into_one_tool_result(self):
        child_script = [
            LLMResponse(tool_calls=[ToolCall("c1", "read", {"path": "a.py"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "ls", {"path": "."})]),
            LLMResponse(tool_calls=[ToolCall("c3", "glob", {"pattern": "*.py"})]),
            LLMResponse(tool_calls=[ToolCall("c4", "read", {"path": "a.py"})]),
            LLMResponse(text="子 agent 的结论：a.py 只有一行"),
        ]
        parent_script = [
            LLMResponse(
                tool_calls=[ToolCall("p1", "task", {"description": "看看 a.py", "max_steps": 8})]
            ),
            LLMResponse(text="收到"),
        ]
        agent = self._parent(MockLLM(child_script), parent_script)

        result = agent.run_turn("派个子任务")
        self.assertEqual(result.reason, "completed")

        tool_results = [e for e in agent.log.read() if e.type == "tool_result"]
        self.assertEqual(len(tool_results), 1, "子 agent 的 5 步应当只留 1 条 tool_result")
        self.assertEqual(tool_results[0].payload["name"], "task")
        self.assertIn("子 agent 的结论", tool_results[0].payload["content"])
        agent.close()

    def test_child_cannot_use_dangerous_tools(self):
        child_script = [
            LLMResponse(tool_calls=[ToolCall("c1", "bash", {"command": "rm -rf /"})]),
            LLMResponse(text="bash 不可用，我改用 read"),
        ]
        parent_script = [
            LLMResponse(tool_calls=[ToolCall("p1", "task", {"description": "删库"})]),
            LLMResponse(text="好"),
        ]
        agent = self._parent(MockLLM(child_script), parent_script)
        agent.run_turn("试试")
        self.assertIn("bash 不可用", [
            e.payload["content"] for e in agent.log.read() if e.type == "tool_result"
        ][0])
        # 子日志里能查到 bash 被拒的证据
        sub_dirs = list((self.dir / ".mini-harness" / "subagents").iterdir())
        self.assertTrue(sub_dirs)
        child_log = sub_dirs[0] / "session.jsonl"
        text = child_log.read_text(encoding="utf-8")
        self.assertIn("bash", text)
        agent.close()

    def test_child_crash_is_reported_as_error(self):
        parent_script = [
            LLMResponse(tool_calls=[ToolCall("p1", "task", {"description": "会炸的任务"})]),
            LLMResponse(text="子任务失败了"),
        ]
        agent = self._parent(FlakyLLM(), parent_script)
        agent.run_turn("派活")
        tool_results = [e for e in agent.log.read() if e.type == "tool_result"]
        self.assertTrue(tool_results[0].payload["is_error"], "子 agent 崩了应当是 is_error")
        self.assertEqual(tool_results[0].payload["name"], "task")
        agent.close()

    def test_parent_trace_records_subagent(self):
        child_script = [LLMResponse(text="结论")]
        parent_script = [
            LLMResponse(tool_calls=[ToolCall("p1", "task", {"description": "随便看看"})]),
            LLMResponse(text="好"),
        ]
        agent = self._parent(MockLLM(child_script), parent_script)
        agent.run_turn("派活")

        steps = [r for r in agent.tracer.records if r.get("kind") == "step"]
        subagents = [item for step in steps for item in step.get("subagents") or []]
        self.assertTrue(subagents, "trace 里应当有 subagent 记录")
        self.assertIn("steps", subagents[0])
        self.assertIn("id", subagents[0])
        agent.close()


if __name__ == "__main__":
    unittest.main()
