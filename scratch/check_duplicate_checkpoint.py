"""P0 复现：一次压缩后 checkpoint 在 surface 里出现两次。

    python scratch/check_duplicate_checkpoint.py

修复前输出 `checkpoint 出现次数 = 2`，修复后应为 1。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mini_harness import Compactor, Config, LLMResponse, LogStore, MockLLM  # noqa: E402


def build_once() -> list[dict]:
    tmp = Path(tempfile.mkdtemp(prefix="p0-"))
    log = LogStore(tmp / "s.jsonl")
    log.append("user_message", {"text": "任务：把 a 改成 b", "source": "user"})
    for index in range(3):
        call_id = f"c{index}"
        log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {}}]},
        )
        log.append(
            "tool_result",
            {
                "call_id": call_id,
                "name": "read",
                "content": "x" * 20_000,
                "is_error": False,
            },
        )
    config = Config(
        workspace=tmp,
        arm="LC",
        context_window=4_000,
        output_reserve=400,
        headroom_tokens=500,
        max_steps=2,
    )
    compactor = Compactor(config, log, MockLLM([LLMResponse(text="摘要内容")]))
    result = compactor.compact_if_needed("manual")
    assert result and result["summarized"], f"压缩没有发生：{result}"
    return log.derive_messages()


def main() -> int:
    messages = build_once()
    hits = [
        index
        for index, message in enumerate(messages)
        if "compacted-summary" in str(message.get("content"))
    ]
    print(f"checkpoint 出现次数 = {len(hits)} 位置 = {hits}")
    for index, message in enumerate(messages):
        text = str(message.get("content")).replace("\n", " ")[:50]
        print(f"  [{index}] {message['role']:9s} {text!r}")
    return 0 if len(hits) == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())
