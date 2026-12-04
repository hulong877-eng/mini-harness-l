"""卡 39（goal loop）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.goal import GoalState


class GoalLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-goal-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    def _agent(self, script):
        config = Config(workspace=self.dir, arm="L", max_steps=3)
        agent = build_agent(config, llm=MockLLM(script), session_id="goal")
        self.addCleanup(agent.close)
        return agent

    def test_goal_met_via_board(self):
        agent = self._agent(
            [
                LLMResponse(
                    tool_calls=[
                        ToolCall("c1", "board", {"action": "claim", "task_id": "TASK"}),
                        ToolCall("c2", "board", {"action": "done", "task_id": "TASK", "result": "修好了"}),
                    ]
                ),
                LLMResponse(text="完成"),
            ]
        )
        task = agent.services.board.create("修 bug")
        # 把脚本里的占位 TASK 换成真实 id
        agent.llm.script[0].tool_calls[0].arguments["task_id"] = task.id
        agent.llm.script[0].tool_calls[1].arguments["task_id"] = task.id

        result = agent.run_goal(GoalState(objective="修好 a.py", max_rounds=3))
        self.assertEqual(result.reason, "goal_met")
        self.assertLessEqual(result.goal.rounds, 3)
        self.assertTrue(agent.services.board.all_done())

    def test_impossible_goal_stalls_after_four_rounds(self):
        agent = self._agent([LLMResponse(text="做不到") for _ in range(6)])
        result = agent.run_goal(GoalState(objective="不可能完成", max_rounds=10))
        self.assertEqual(result.reason, "stalled")
        self.assertEqual(result.goal.rounds, 4, "连续 4 轮无变化才终止")
        hints = [e for e in agent.log.read() if e.type == "notice" and e.payload.get("kind") == "goal_stalled_hint"]
        self.assertEqual(len(hints), 1, "第 2 轮应当有一次提醒，且只提醒一次")

    def test_goal_complete_tool_ends_loop_without_board(self):
        agent = self._agent(
            [
                LLMResponse(
                    tool_calls=[ToolCall("c1", "goal_complete", {"summary": "分析完成"})]
                ),
                LLMResponse(text="结论：仓库结构清晰"),
            ]
        )
        result = agent.run_goal(GoalState(objective="分析这个仓库", max_rounds=5))
        self.assertEqual(result.reason, "goal_met")
        self.assertEqual(result.goal.rounds, 1)

    def test_token_budget_stops(self):
        agent = self._agent([LLMResponse(text="继续"), LLMResponse(text="继续")])
        state = GoalState(objective="烧钱", max_rounds=10, token_budget=1)
        result = agent.run_goal(state)
        self.assertEqual(result.reason, "budget")
        self.assertGreaterEqual(result.goal.used_tokens, 1)
        self.assertLessEqual(result.goal.rounds, 2)

    def test_rounds_budget_stops(self):
        agent = self._agent([LLMResponse(text="一轮"), LLMResponse(text="两轮")])
        state = GoalState(objective="跑几轮", max_rounds=1, token_budget=10_000_000)
        result = agent.run_goal(state)
        self.assertEqual(result.reason, "budget")
        self.assertEqual(result.goal.rounds, 1)

    def test_custom_evaluator_marks_met(self):
        agent = self._agent([LLMResponse(text="ok")])
        result = agent.run_goal(
            GoalState(objective="x", max_rounds=3),
            evaluator=lambda turn: True,
        )
        self.assertEqual(result.reason, "goal_met")
        self.assertEqual(result.goal.rounds, 1)


if __name__ == "__main__":
    unittest.main()
