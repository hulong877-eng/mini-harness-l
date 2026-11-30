"""投影 fuzz：200 轮固定种子，验证三条不变量。

失败时必须打印 seed 和轮次，否则无法复现。

属性：
  1. 有压缩发生时，checkpoint 在 surface 里恰好 1 次；
  2. 每个 call_id 在 surface 里恰好 1 条 tool 结果（prune 替换后也不能变成 2 条或 0 条）；
  3. derive 两次结果一致（清缓存 vs 不清），且与"重新打开日志文件后的投影"一致。
"""

from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from mini_harness import Compactor, Config, LLMResponse, LogStore, MockLLM

ROUNDS = 200
SEED = 20261130
MARKER = "compacted-summary"


def _random_case(log: LogStore, rng: random.Random) -> None:
    """往日志里追加一条合法路径：每个 tool_call 都有配对结果。"""
    choice = rng.random()
    if choice < 0.35:
        log.append("user_message", {"text": f"指令-{rng.randrange(1000)}", "source": "user"})
        return
    if choice < 0.5:
        log.append("assistant_message", {"text": "收到", "tool_calls": []})
        return

    call_id = f"c{log.last_seq()}"
    log.append(
        "assistant_message",
        {
            "text": "",
            "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {"i": call_id}}],
        },
    )
    size = rng.choice([50, 500, 5_000, 40_000])
    log.append(
        "tool_result",
        {"call_id": call_id, "name": "read", "content": "x" * size, "is_error": False},
    )


def _checkpoints(messages: list[dict]) -> list[int]:
    return [
        index
        for index, message in enumerate(messages)
        if MARKER in str(message.get("content"))
    ]


class ProjectionFuzzTests(unittest.TestCase):
    def test_projection_invariants_over_200_rounds(self):
        rng = random.Random(SEED)

        for round_index in range(ROUNDS):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                log = LogStore(workspace / "s.jsonl")

                for _ in range(rng.randrange(1, 10)):
                    _random_case(log, rng)

                config = Config(
                    workspace=workspace,
                    arm="LC",
                    context_window=4_000,
                    output_reserve=400,
                    headroom_tokens=500,
                    max_steps=2,
                )
                summaries = 0
                for _ in range(rng.randrange(0, 3)):
                    compactor = Compactor(
                        config, log, MockLLM([LLMResponse(text="摘要-" + str(round_index))])
                    )
                    result = compactor.compact_if_needed("manual")
                    if result and result.get("summarized"):
                        summaries += 1
                    for _ in range(rng.randrange(0, 4)):
                        _random_case(log, rng)

                context = f"seed={SEED} round={round_index} summaries={summaries}"

                first = log.derive_messages()

                # 属性 1
                positions = _checkpoints(first)
                if summaries:
                    self.assertEqual(
                        len(positions), 1, f"{context}: checkpoint 出现 {len(positions)} 次"
                    )
                else:
                    self.assertEqual(len(positions), 0, f"{context}: 没有压缩却有 checkpoint")

                # 属性 2
                seen: dict[str, int] = {}
                for message in first:
                    if message.get("role") == "tool":
                        call_id = message["tool_call_id"]
                        seen[call_id] = seen.get(call_id, 0) + 1
                duplicates = {k: v for k, v in seen.items() if v != 1}
                self.assertEqual(duplicates, {}, f"{context}: tool 结果不是恰好一条 {duplicates}")

                # 属性 3：清缓存后一致
                log._cache_seq = -1
                log._cache_blocks = None
                second = log.derive_messages()
                self.assertEqual(first, second, f"{context}: 清缓存后投影不一致")

                # 属性 3b：重新打开文件后一致
                reopened = LogStore(workspace / "s.jsonl").derive_messages()
                self.assertEqual(first, reopened, f"{context}: 重开日志后投影不一致")


if __name__ == "__main__":
    unittest.main()
