"""卡 46-retain：压缩按 token 预算保留最近尾巴（对齐 DSH retainRatio=0.16）。

解决的问题：阈值小、文件大时，一次压缩会把"上一轮对话"也摘要掉，
模型被迫重读，表现为"压掉→重读→再压"的抖动。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, LogStore, MockLLM
from mini_harness.compaction import Compactor


def build_log(cycles: int = 8) -> LogStore:
    log = LogStore(Path(tempfile.mkdtemp()) / "session.jsonl")
    log.append("user_message", {"text": "跑一个长任务", "source": "user"})
    for i in range(cycles):
        log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": f"c{i}", "name": "read", "arguments": {}}]},
        )
        log.append(
            "tool_result",
            {"call_id": f"c{i}", "name": "read", "content": "x" * 2000, "is_error": False},
        )
    return log


class RetainTailTests(unittest.TestCase):
    def _compactor(self, ratio: float) -> Compactor:
        cfg = Config(
            workspace=Path(tempfile.mkdtemp()),
            arm="LC",
            context_window=4000,
            output_reserve=400,
            headroom_tokens=500,
            compaction_retain_ratio=ratio,
        )
        return Compactor(cfg, build_log(), MockLLM([LLMResponse(text="s")]))

    def test_recent_tail_is_never_shadowed(self):
        comp = self._compactor(ratio=0.16)
        blocks = comp.log.derive_blocks()
        estimate = sum(b.tokens for b in blocks)
        selection = comp._select_range(blocks, estimate)
        self.assertIsNotNone(selection, "历史够长时应该能选出压缩区间")
        shadowed, _ = selection
        shadowed_set = set(shadowed)
        # 最近的 2 个 block 一定在保留尾巴里
        recent = {seq for block in blocks[-2:] for seq in block.seqs}
        self.assertTrue(recent.isdisjoint(shadowed_set), "最近两条对话不应被摘要掉")

    def test_retain_covering_everything_means_no_compaction(self):
        comp = self._compactor(ratio=1.0)  # 尾巴预算 = 整个阈值
        blocks = comp.log.derive_blocks()
        estimate = sum(b.tokens for b in blocks)
        self.assertIsNone(comp._select_range(blocks, estimate))

    def test_cut_point_is_not_a_tool_message(self):
        comp = self._compactor(ratio=0.16)
        blocks = comp.log.derive_blocks()
        estimate = sum(b.tokens for b in blocks)
        selection = comp._select_range(blocks, estimate)
        self.assertIsNotNone(selection)
        shadowed, _ = selection
        index_by_seq = {seq: i for i, block in enumerate(blocks) for seq in block.seqs}
        indices = [index_by_seq[seq] for seq in shadowed]
        # 遮蔽区必须是一段连续前缀（从第 0 个 block 开始）
        self.assertEqual(min(indices), 0)
        self.assertEqual(sorted(indices), list(range(max(indices) + 1)))
        # 切点之后的第一条不能是 tool（否则会把一组 call/result 拆开）
        self.assertNotEqual(blocks[max(indices) + 1].message.get("role"), "tool")


if __name__ == "__main__":
    unittest.main()
