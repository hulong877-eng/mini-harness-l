"""46 前置实验：让压缩真正成功（不是 shrink_failed）。

设计要点：
- 20 个文件 × ~200 行（单条 read 结果 ~3k token < 8k spill 预算，所以不会被 spill）
- 累积历史很快超过 16k 阈值 → 触发压缩
- 被遮蔽范围远大于摘要 → 收缩校验通过 → 真正的 compaction，而不是回滚
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from mini_harness import Config, build_agent

FILES = 20
LINES = 200


def make_workspace(root: pathlib.Path) -> None:
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    for index in range(FILES):
        body = "\n".join(
            f"def func_{index}_{line}(x):  # 模块 {index} 第 {line} 行，做些计算"
            for line in range(LINES)
        )
        (src / f"mod{index:02d}.py").write_text(body + "\n", encoding="utf-8")


def main() -> int:
    if not os.environ.get("MINI_API_KEY"):
        print("MINI_API_KEY missing")
        return 2
    root = pathlib.Path(tempfile.mkdtemp(prefix="card46-probe-"))
    make_workspace(root)

    config = Config.from_env(root, arm="LC")
    config.context_window = int(os.environ.get("PROBE_WINDOW", "32000"))
    config.headroom_tokens = int(os.environ.get("PROBE_HEADROOM", "8000"))
    config.output_reserve = int(os.environ.get("PROBE_RESERVE", "8000"))
    config.max_steps = 40
    config.max_turn_seconds = 900

    agent = build_agent(config, session_id="probe")
    try:
        result = agent.run_turn(
            f"src 下有 {FILES} 个文件。请依次读取每一个文件，"
            "每读完一个就用一句话概括它做什么（不要修改任何文件）。"
        )
        summary = [r for r in agent.tracer.records if r.get("kind") == "summary"]
        record = summary[-1] if summary else {}
        payload = {
            "threshold": config.threshold_tokens,
            "reason": result.reason,
            "steps": result.steps,
            "compactions": record.get("compactions", 0),
            "compaction_attempts": record.get("compaction_attempts", 0),
            "prunes": record.get("prunes", 0),
            "tokens_saved": record.get("tokens_saved", 0),
            "prompt_tokens": record.get("prompt_tokens", 0),
            "compaction_prompt_tokens": record.get("compaction_prompt_tokens", 0),
            "surface_tokens_end": record.get("surface_tokens", 0),
            "max_step_prompt": max(
                (r.get("prompt_tokens_api") or 0 for r in agent.tracer.records if r.get("kind") == "step"),
                default=0,
            ),
            "workspace": str(root),
        }
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        return 0
    finally:
        agent.close()


if __name__ == "__main__":
    raise SystemExit(main())
