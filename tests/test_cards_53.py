"""P1-5：压缩失败后要退避，不能每一步都白调一次摘要模型。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, LogStore, MockLLM
from mini_harness.compaction import Compactor


class CountingLLM:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.calls += 1
        return LLMResponse(text=self.text)


class CompactionBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-backoff-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.log = LogStore(self.dir / "s.jsonl")
        self.log.append("turn_start", {"turn_id": "t1", "input_source": "user"})
        for index in range(6):
            self.log.append("user_message", {"text": f"问题 {index} " + "细节" * 3000, "source": "user"})
            self.log.append("assistant_message", {"text": f"回答 {index}", "tool_calls": []})

    def _config(self) -> Config:
        return Config(
            workspace=self.dir,
            arm="LC",
            context_window=4000,
            output_reserve=400,
            headroom_tokens=400,
        )

    def test_shrink_failure_backs_off(self):
        """摘要比原文长 -> 打回一次后不再每步重试。"""
        # 摘要必须比被遮蔽内容更长，才会触发收缩校验失败（shrink_failed）
        llm = CountingLLM("很长的摘要" * 40000)
        compactor = Compactor(self._config(), self.log, llm)
        first = compactor.compact_if_needed("pressure")
        self.assertIsNotNone(first)
        self.assertFalse(first.get("summarized"), first)
        calls_after_first = llm.calls
        self.assertGreaterEqual(calls_after_first, 1)

        # 上下文没涨：后续调用必须直接返回 None，不再调模型
        for _ in range(3):
            self.assertIsNone(compactor.compact_if_needed("pressure"))
        self.assertEqual(llm.calls, calls_after_first, "退避期间不该再调摘要模型")

    def test_backoff_cleared_after_success(self):
        """成功压缩后解除退避。"""
        llm = CountingLLM("摘要")
        compactor = Compactor(self._config(), self.log, llm)
        result = compactor.compact_if_needed("pressure")
        self.assertTrue(result and result.get("summarized"), result)
        self.assertIsNone(compactor._blocked_until)


if __name__ == "__main__":
    unittest.main()
