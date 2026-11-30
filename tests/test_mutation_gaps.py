"""变异测试台暴露出的六个测试缺口。

每个用例都对应 `scratch/mutation_and_fuzz.py` 里一个曾经存活的变异体：
没有被覆盖的行为 = 可以被随意改掉而不被发现的代码。
"""

from __future__ import annotations

import io
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from mini_harness import (
    Compactor,
    Config,
    LLMResponse,
    LogStore,
    MockLLM,
    RepeatGuard,
    build_agent,
)
from mini_harness.compaction import CHECKPOINT_PREAMBLE
from mini_harness.runtime import LLMFinalError, OpenAICompatLLM
from mini_harness.tools import truncate


class DuplicateSeqTests(unittest.TestCase):
    """M04：关闭重复 seq 检测后，两个写者会静默把日志写坏。"""

    def test_duplicate_seq_is_rejected_on_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            line = (
                '{"seq": 1, "ts": 0, "type": "notice", '
                '"payload": {"text": "x", "kind": "t"}}\n'
            )
            path.write_text(line + line, encoding="utf-8", newline="")
            with self.assertRaises(ValueError):
                LogStore(path)


class TruncateShapeTests(unittest.TestCase):
    """M16：截断改头尾比例后，测试必须发现尾部内容丢了。"""

    def test_truncation_head_ratio_is_about_60_percent(self):
        """头部预算约为 60%：把比例改成 20% 时必须被发现。"""
        content = "H" * 900 + "MID-MARKER" + "x" * 10_000 + "-TAIL-MARKER"
        result, truncated = truncate(content, 2_000)
        self.assertTrue(truncated)
        self.assertIn("MID-MARKER", result, "头部只保留了不到 900 字符")

    def test_truncation_keeps_head_and_tail(self):
        head = "HEAD-MARKER-" + "a" * 5_000
        tail = "b" * 5_000 + "-TAIL-MARKER"
        content = head + "m" * 5_000 + tail
        result, truncated = truncate(content, 2_000)
        self.assertTrue(truncated)
        self.assertIn("HEAD-MARKER", result)
        self.assertIn("TAIL-MARKER", result, "尾部内容被截掉了")
        self.assertLessEqual(len(result), 2_100)


class GuardThresholdTests(unittest.TestCase):
    """M13：阈值判断从"命中"改成">="后，第 4 次也会误报。"""

    def test_fourth_repeat_is_silent(self):
        guard = RepeatGuard()
        for count in range(1, 5):
            reminder = guard.observe("a", "read", {"p": 1}, False)
            if count == 3:
                self.assertIsNotNone(reminder, "第 3 次应当提醒")
            if count == 4:
                self.assertIsNone(reminder, "第 4 次不该提醒（阈值是 3/5/8）")

    def test_fifth_repeat_reminds_again(self):
        guard = RepeatGuard()
        reminders = [guard.observe("a", "read", {"p": 1}, False) for _ in range(5)]
        self.assertIsNone(reminders[3])
        self.assertIsNotNone(reminders[4])


class CheckpointPreambleTests(unittest.TestCase):
    """M11：checkpoint 丢掉 preamble 后，模型不知道这是什么。"""

    def test_checkpoint_contains_preamble(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            log = LogStore(workspace / "s.jsonl")
            log.append("user_message", {"text": "任务", "source": "user"})
            for index in range(3):
                call_id = f"c{index}"
                log.append(
                    "assistant_message",
                    {"text": "", "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {}}]},
                )
                log.append(
                    "tool_result",
                    {"call_id": call_id, "name": "read", "content": "x" * 20_000, "is_error": False},
                )
            config = Config(
                workspace=workspace,
                arm="LC",
                context_window=4_000,
                output_reserve=400,
                headroom_tokens=500,
                max_steps=2,
            )
            compactor = Compactor(config, log, MockLLM([LLMResponse(text="摘要")]))
            result = compactor.compact_if_needed("manual")
            self.assertTrue(result["summarized"])
            joined = "\n".join(str(m.get("content")) for m in log.derive_messages())
            self.assertIn(CHECKPOINT_PREAMBLE, joined)


class RetryClassificationTests(unittest.TestCase):
    """M19：把 400 加进可重试集合后，测试必须发现——要测工厂，不能只测 LLMFinalError。"""

    def _client(self) -> OpenAICompatLLM:
        return OpenAICompatLLM("https://example.invalid/v1", "k", "m")

    def test_http_400_raises_final_error(self):
        error = urllib.error.HTTPError(
            "https://example.invalid/v1", 400, "bad request", {}, io.BytesIO(b"bad")
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(LLMFinalError):
                self._client().complete([{"role": "user", "content": "hi"}])

    def test_http_429_raises_retryable_error(self):
        error = urllib.error.HTTPError(
            "https://example.invalid/v1", 429, "slow down", {}, io.BytesIO(b"slow")
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(Exception) as caught:
                self._client().complete([{"role": "user", "content": "hi"}])
        self.assertTrue(getattr(caught.exception, "retryable", False))


class CompactionCountTests(unittest.TestCase):
    """M20：把"尝试次数"当成"成功次数"后，报告里的 compactions 会虚高。"""

    def test_prune_only_attempt_is_not_counted_as_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            config = Config(workspace=workspace, arm="LC")
            agent = build_agent(config, llm=MockLLM([]))
            result = agent._close(
                "turn-x",
                1,
                "completed",
                "done",
                [{"pruned": 3, "summarized": False, "tokens_before": 10, "tokens_after": 10}],
                0,
                0,
            )
            self.assertEqual(result.compactions, 0, "只有 prune 时不该算一次压缩")
            self.assertEqual(result.prunes, 3)


if __name__ == "__main__":
    unittest.main()
