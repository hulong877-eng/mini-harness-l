"""卡 17（prompt 分区 + 时间）· 卡 23（缓存与成本入账）的测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eval.report import cache_stats, estimate_cost
from mini_harness import Config, LLMResponse, MockLLM, build_agent
from mini_harness.prompt import SECTION_ORDER, SystemPrompt


class PromptSectionTests(unittest.TestCase):
    def test_section_order_is_stable(self):
        prompt = SystemPrompt()
        text = prompt.render(rules="- 项目约定", elapsed_s=1.5)
        positions = [text.index(f"<!-- section: {name} -->") for name in SECTION_ORDER if name in text]
        self.assertEqual(positions, sorted(positions), "分区顺序被打乱")
        self.assertEqual(prompt.sections(), ["identity", "workspace_rules", "time", "tool_notes"])

    def test_time_section_has_date_zone_and_elapsed(self):
        prompt = SystemPrompt()
        now = datetime(2026, 12, 1, 19, 30, tzinfo=timezone(timedelta(hours=8)))
        text = prompt.render(rules="", now=now, elapsed_s=12.3)
        self.assertIn("2026-12-01 19:30", text)
        self.assertIn("UTC+08:00", text)
        self.assertIn("12.3s", text)

    def test_disabling_time_removes_the_section(self):
        prompt = SystemPrompt(disabled=("time",))
        text = prompt.render(rules="", elapsed_s=1.0)
        self.assertNotIn("section: time", text)
        self.assertNotIn("Current time", text)
        self.assertIn("section: identity", text)

    def test_empty_rules_section_is_skipped(self):
        prompt = SystemPrompt()
        text = prompt.render(rules="   ", elapsed_s=0.0)
        self.assertNotIn("section: workspace_rules", text)


class LoopSystemTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "AGENTS.md").write_text("- 测试命令是 make test\n", encoding="utf-8")

    def _system(self, **config_kwargs) -> str:
        llm = MockLLM([LLMResponse(text="ok")])
        config = Config(workspace=self.dir, arm="Dp", **config_kwargs)
        agent = build_agent(config, llm=llm, session_id="prompt")
        agent.run_turn("随便")
        agent.close()
        # 缓存优化后，会变的分区（time/changes/board/plan）挪到了历史末尾的 state 消息；
        # 这里返回整条请求的文本，"模型能看到"的契约不变。
        return "\n".join(str(m.get("content") or "") for m in llm.calls[0])

    def test_system_contains_sections_and_rules(self):
        system = self._system()
        self.assertIn("<!-- section: identity -->", system)
        self.assertIn("<!-- section: workspace_rules -->", system)
        self.assertIn("make test", system)
        self.assertIn("Current time:", system)

    def test_disabled_time_section_absent(self):
        system = self._system(disabled_prompt_sections=("time",))
        self.assertNotIn("Current time:", system)
        self.assertIn("<!-- section: identity -->", system)


class CacheCostTests(unittest.TestCase):
    def _record(self, arm="DpC", hit=100, miss=900, completion=50, prompt=1000):
        return {
            "arm": arm,
            "cache_hit": hit,
            "cache_miss": miss,
            "completion_tokens": completion,
            "prompt_tokens": prompt,
            "mock": False,
        }

    def test_hit_plus_miss_equals_prompt(self):
        stats = cache_stats([self._record()])["DpC"]
        self.assertEqual(stats["hit"] + stats["miss"], 1000)
        self.assertEqual(stats["prompt"], 1000)

    def test_cost_formula(self):
        pricing = {"input_per_mtok": 1.0, "cached_per_mtok": 0.1, "output_per_mtok": 2.0}
        stats = cache_stats([self._record()])["DpC"]
        # (100*0.1 + 900*1.0 + 50*2.0) / 1e6 = 0.00101
        self.assertAlmostEqual(estimate_cost(stats, pricing), 0.00101, places=8)

    def test_missing_pricing_returns_none(self):
        stats = cache_stats([self._record()])["DpC"]
        self.assertIsNone(estimate_cost(stats, {"input_per_mtok": 1.0}))
        self.assertIsNone(estimate_cost(stats, {}))

    def test_tokens_by_section_present_in_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            llm = MockLLM([LLMResponse(text="ok")])
            config = Config(workspace=directory, arm="L", max_steps=2)
            agent = build_agent(config, llm=llm, session_id="sections")
            agent.run_turn("随便")
            summary = [r for r in agent.tracer.records if r.get("kind") == "summary"][-1]
            self.assertIn("tokens_by_section", summary)
            self.assertIn("cache_hit", summary)
            self.assertIn("cache_miss", summary)
            agent.close()


if __name__ == "__main__":
    unittest.main()
