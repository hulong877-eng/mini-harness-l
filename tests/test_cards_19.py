"""卡 19（skill 渐进加载）的测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.skills import MAX_BODY_BYTES, SkillIndex

SKILL_MD = """---
name: review
description: 代码审查清单
keywords: review, audit
---
检查顺序：
1. 先看 diff 范围
2. 再看失败路径
BODY-MARKER
"""


class SkillIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        skill_dir = self.dir / "skills" / "review"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")

    def test_list_gives_name_and_description(self):
        index = SkillIndex(self.dir / "skills")
        self.assertEqual([item.name for item in index.list()], ["review"])
        self.assertEqual(index.list()[0].description, "代码审查清单")
        self.assertEqual(len(index.load("review").strip().splitlines()), 4)

    def test_summary_line_is_one_line(self):
        index = SkillIndex(self.dir / "skills")
        line = index.summary_line()
        self.assertNotIn("\n", line)
        self.assertIn("review: 代码审查清单", line)

    def test_unknown_skill_raises(self):
        with self.assertRaises(KeyError):
            SkillIndex(self.dir / "skills").load("nope")

    def test_oversize_body_is_rejected(self):
        big = self.dir / "skills" / "big"
        big.mkdir()
        (big / "SKILL.md").write_text("x" * (MAX_BODY_BYTES + 10), encoding="utf-8")
        with self.assertRaises(ValueError):
            SkillIndex(self.dir / "skills").load("big")


class SkillContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        skill_dir = self.dir / "skills" / "review"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")

    def test_body_absent_until_loaded(self):
        llm = MockLLM([LLMResponse(text="ok")])
        agent = build_agent(Config(workspace=self.dir, arm="L"), llm=llm, session_id="skill-a")
        agent.run_turn("看看有什么技能")
        system = llm.calls[0][0]["content"]
        self.assertIn("review: 代码审查清单", system, "system 里应当只有一行清单")
        self.assertNotIn("BODY-MARKER", system, "未加载时不该有正文")
        agent.close()

    def test_load_brings_body_this_turn_only(self):
        script = [
            LLMResponse(tool_calls=[ToolCall("c1", "skill", {"action": "load", "name": "review"})]),
            LLMResponse(text="ok"),
            LLMResponse(text="ok2"),
        ]
        llm = MockLLM(script)
        agent = build_agent(Config(workspace=self.dir, arm="L", max_steps=3), llm=llm, session_id="skill-b")
        agent.run_turn("加载 review")
        agent.run_turn("继续")

        second_step = "\n".join(str(m.get("content")) for m in llm.calls[1])
        next_turn = "\n".join(str(m.get("content")) for m in llm.calls[2])
        self.assertIn("BODY-MARKER", second_step, "加载后本轮应当看到正文")
        self.assertNotIn("BODY-MARKER", next_turn, "下一轮不该残留")
        agent.close()

    def test_list_action_output_is_assertable(self):
        llm = MockLLM([])
        agent = build_agent(Config(workspace=self.dir, arm="L"), llm=llm, session_id="skill-c")
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "skill", {"action": "list"})]
        )[0]
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(len(result.content.splitlines()), 1)
        agent.close()


if __name__ == "__main__":
    unittest.main()
