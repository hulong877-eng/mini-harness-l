"""卡 35（plan mode）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent


class PlanModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-plan-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _agent(self, script=None):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM(script or []), session_id="plan")
        self.addCleanup(agent.close)
        return agent

    def _run(self, agent, name, arguments):
        return agent.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_write_tools_blocked_in_plan_mode(self):
        agent = self._agent()
        agent.services.plan.enter("重构 X", agent.log)
        for name, args in [
            ("write", {"path": "b.py", "content": "y = 2\n"}),
            ("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}),
            ("bash", {"command": "echo hi"}),
        ]:
            result = self._run(agent, name, args)
            self.assertTrue(result.is_error, f"{name} 应当被 plan mode 拒绝")
            self.assertIn("plan mode", result.content)

    def test_read_tools_allowed_in_plan_mode(self):
        agent = self._agent()
        agent.services.plan.enter("看看代码", agent.log)
        result = self._run(agent, "read", {"path": "a.py"})
        self.assertFalse(result.is_error, result.content)

    def test_board_list_allowed_but_create_blocked(self):
        agent = self._agent()
        agent.services.plan.enter("规划", agent.log)
        self.assertFalse(self._run(agent, "board", {"action": "list"}).is_error)
        blocked = self._run(agent, "board", {"action": "create", "title": "x"})
        self.assertTrue(blocked.is_error)
        self.assertIn("plan mode", blocked.content)

    def test_approve_lifts_restriction(self):
        agent = self._agent()
        agent.services.plan.enter("重构", agent.log)
        agent.services.plan.approve(agent.log)
        result = self._run(agent, "write", {"path": "b.py", "content": "y = 2\n"})
        self.assertFalse(result.is_error, result.content)
        self.assertTrue((self.dir / "b.py").is_file())

    def test_plan_state_recovers_after_restart(self):
        agent = self._agent()
        agent.services.plan.enter("重构 X", agent.log)
        agent.close()

        # 同一 session 重新打开：draft 没有 approved -> 回到 awaiting
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        reopened = build_agent(config, llm=MockLLM([]), session_id="plan")
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.services.plan.mode, "awaiting")
        self.assertEqual(reopened.services.plan.goal, "重构 X")
        blocked = self._run(reopened, "write", {"path": "c.py", "content": "z\n"})
        self.assertTrue(blocked.is_error)

    def test_approved_survives_restart(self):
        agent = self._agent()
        agent.services.plan.enter("重构", agent.log)
        agent.services.plan.approve(agent.log)
        agent.close()

        config = Config(workspace=self.dir, arm="L", max_steps=2)
        reopened = build_agent(config, llm=MockLLM([]), session_id="plan")
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.services.plan.active)

    def test_system_prompt_reminds_plan_stage(self):
        llm = MockLLM([LLMResponse(text="我的计划：1) 读 a.py 2) 改它")])
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=llm, session_id="plansys")
        self.addCleanup(agent.close)
        agent.services.plan.enter("重构 a.py", agent.log)

        agent.run_turn("先说说你的计划")
        system = "\n".join(str(m.get("content") or "") for m in llm.calls[0])
        self.assertIn("Plan mode", system)
        self.assertIn("重构 a.py", system)
        # 轮末模型输出被当作计划落盘
        plan_file = self.dir / ".mini-harness" / "sessions" / "plansys" / "plan.md"
        self.assertTrue(plan_file.is_file())
        self.assertIn("我的计划", plan_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
