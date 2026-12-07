"""卡 49：压缩压力测试——压 N 次，投影不变量始终成立。

这是"压一百次还不坏"的可测版本：用一个固定摘要桩，反复 append + 压缩，
每次都对派生结果断言：配对合法（derive 内部会校验）、checkpoint 最多渲染一次、
最近一轮原样保留、投影大小有界。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, LogStore
from mini_harness.compaction import Compactor


class StubLLM:
    """永远返回一个短摘要；calls 记录被调用次数。"""

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.calls += 1
        return LLMResponse(text=f"checkpoint #{self.calls}: 之前的步骤已浓缩，继续。")


def make_step(log: LogStore, index: int) -> None:
    call_id = f"c{index}"
    log.append(
        "assistant_message",
        {"text": "", "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {}}]},
    )
    log.append(
        "tool_result",
        {"call_id": call_id, "name": "read", "content": "x" * 1200, "is_error": False},
    )


class CompactionStressTests(unittest.TestCase):
    def test_many_rounds_keep_projection_invariants(self):
        tmp = Path(tempfile.mkdtemp())
        log = LogStore(tmp / "s.jsonl")
        log.append("user_message", {"text": "长任务", "source": "user"})
        make_step(log, 0)

        cfg = Config(
            workspace=tmp,
            arm="LC",
            context_window=4000,
            output_reserve=400,
            headroom_tokens=400,
        )
        llm = StubLLM()
        comp = Compactor(cfg, log, llm)

        for round_index in range(1, 31):
            make_step(log, round_index)
            comp.compact_if_needed("pressure", overhead=500, baseline=0)
            blocks = log.derive_blocks()  # 内部会 _validate_pairing，坏配对会抛

            # 1) checkpoint 最多渲染一次
            checkpoints = [
                b for b in blocks
                if b.message.get("role") == "user" and "检查点" in b.message.get("content", "")
            ]
            self.assertLessEqual(len(checkpoints), 1, f"round {round_index}: 多个 checkpoint")

            # 2) 最近一轮原样保留（保留尾巴不被遮蔽）
            last = blocks[-1].message
            self.assertEqual(last.get("role"), "tool")
            self.assertEqual(last.get("tool_call_id"), f"c{round_index}")

            # 3) 投影大小有界：不会随轮数线性膨胀
            projected = sum(b.tokens for b in blocks)
            self.assertLessEqual(
                projected, cfg.threshold_tokens + 4000,
                f"round {round_index}: 投影 {projected} 超预算",
            )

        self.assertGreater(llm.calls, 0, "应该至少发生一次摘要压缩")
        # 原始事件已经很多（30 轮 × 2 条 + user + checkpoint），
        # 但投影 token 仍被压在阈值附近 —— 这就是"无限轮有界"的证明。
        self.assertGreater(len(log.events), 60)
        projected = sum(b.tokens for b in log.derive_blocks())
        self.assertLessEqual(projected, cfg.threshold_tokens + 4000)


if __name__ == "__main__":
    unittest.main()
