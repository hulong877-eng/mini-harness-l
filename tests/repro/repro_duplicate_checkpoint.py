"""证据：P0 —— 压缩检查点在投影里只出现一次（锚点法，不按 seq 排序）。

跑法：python tests/repro/repro_duplicate_checkpoint.py
期望：PASS。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mini_harness import Config, LLMResponse, LogStore, MockLLM
from mini_harness.compaction import Compactor


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="repro-dup-"))
    log = LogStore(tmp / "s.jsonl")
    log.append("turn_start", {"turn_id": "t1", "input_source": "user"})
    for index in range(5):
        log.append("user_message", {"text": f"任务 {index} " + "细节" * 2000, "source": "user"})
        log.append("assistant_message", {"text": f"回答 {index}", "tool_calls": []})

    config = Config(
        workspace=tmp,
        arm="LC",
        context_window=5000,
        output_reserve=500,
        headroom_tokens=500,
    )
    compactor = Compactor(config, log, MockLLM([LLMResponse(text="摘要内容")]))
    result = compactor.compact_if_needed()
    if not result or not result.get("summarized"):
        print("压缩没有发生：", result)
        return 1

    derived = log.derive_messages()
    checkpoints = [
        index
        for index, message in enumerate(derived)
        if str(message.get("content", "")).startswith("<compacted-summary>")
    ]
    ok = len(checkpoints) == 1
    print(f"checkpoint 出现次数 = {len(checkpoints)}（期望 1），位置 = {checkpoints}")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
