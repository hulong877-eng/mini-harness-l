"""投影不变量：checkpoint 在 surface 里必须恰好出现一次。

这四条对应一个真实 P0：checkpoint 既在锚点（`min(shadowed_seqs)` 的原位置）被渲染，
又在它自己的 seq 位置被当成普通 user_message 渲染一次 —— 同一个 checkpoint 出现两次。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Compactor, Config, LLMResponse, LogStore, MockLLM

MARKER = "compacted-summary"


class ProjectionInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log = LogStore(self.dir / "s.jsonl")

    # ---------- 工具 ----------

    def _config(self) -> Config:
        return Config(
            workspace=self.dir,
            arm="LC",
            context_window=4_000,
            output_reserve=400,
            headroom_tokens=500,
            max_steps=2,
        )

    def _append_tool_round(self, index: int, chars: int = 20_000) -> str:
        call_id = f"c{index}"
        self.log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {}}]},
        )
        self.log.append(
            "tool_result",
            {"call_id": call_id, "name": "read", "content": "x" * chars, "is_error": False},
        )
        return call_id

    def _compact(self, summary: str = "摘要内容") -> dict:
        compactor = Compactor(
            self._config(), self.log, MockLLM([LLMResponse(text=summary)])
        )
        result = compactor.compact_if_needed("manual")
        self.assertIsNotNone(result, "压缩没有发生")
        return result

    def _checkpoints(self, messages: list[dict]) -> list[int]:
        return [
            index
            for index, message in enumerate(messages)
            if MARKER in str(message.get("content"))
        ]

    # ---------- a ----------

    def test_single_compaction_renders_checkpoint_once(self):
        self.log.append("user_message", {"text": "任务：改 a 为 b", "source": "user"})
        for index in range(3):
            self._append_tool_round(index)

        result = self._compact()
        self.assertTrue(result["summarized"])

        positions = self._checkpoints(self.log.derive_messages())
        self.assertEqual(len(positions), 1, f"checkpoint 出现了 {len(positions)} 次")

    # ---------- b ----------

    def test_two_compactions_keep_only_latest_once(self):
        self.log.append("user_message", {"text": "任务：改 a 为 b", "source": "user"})
        for index in range(3):
            self._append_tool_round(index)
        self._compact("第一版摘要")

        self.log.append("user_message", {"text": "继续：再改 c 为 d", "source": "user"})
        for index in range(3, 6):
            self._append_tool_round(index)
        second = self._compact("第二版摘要")
        self.assertTrue(second["summarized"])

        messages = self.log.derive_messages()
        positions = self._checkpoints(messages)
        self.assertEqual(len(positions), 1, f"二次压缩后 checkpoint 出现 {len(positions)} 次")
        self.assertIn("第二版摘要", str(messages[positions[0]].get("content")))
        # 仍在原位置：checkpoint 之后必须还有内容，不能飘到末尾
        self.assertLess(positions[0], len(messages) - 1)

    # ---------- c ----------

    def test_checkpoint_once_when_range_contains_pruned_result(self):
        self.log.append("user_message", {"text": "任务：读大文件", "source": "user"})
        for index in range(3):
            self._append_tool_round(index, chars=40_000)  # 足够大，会先被 prune

        result = self._compact()
        self.assertTrue(result["summarized"])
        self.assertGreater(result["pruned"], 0, "这一轮应当先触发 prune")

        messages = self.log.derive_messages()
        positions = self._checkpoints(messages)
        self.assertEqual(len(positions), 1, f"含 prune 的压缩出现 {len(positions)} 次")

    # ---------- d ----------

    def test_last_message_is_not_checkpoint(self):
        """checkpoint 属于锚点位置；surface 不能以它结尾（重复的那份恰好落在末尾）。"""
        self.log.append("user_message", {"text": "任务：改 a 为 b", "source": "user"})
        for index in range(3):
            self._append_tool_round(index)
        self._compact()

        messages = self.log.derive_messages()
        self.assertNotIn(MARKER, str(messages[-1].get("content")), "surface 以 checkpoint 结尾")
        positions = self._checkpoints(messages)
        self.assertEqual(len(positions), 1)
        self.assertLess(positions[0], len(messages) - 1, "checkpoint 之后应当还有工作记录")


if __name__ == "__main__":
    unittest.main()
