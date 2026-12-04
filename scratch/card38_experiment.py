"""卡 38：用 20k 级阈值跑长任务，验证压缩真的参与。

两臂对照：
- small: context_window=32000, headroom=8000, output_reserve=8000 -> 阈值 16000
- large: 默认 128000 窗口 -> 阈值 56000

任务：10 个模块各有一个 TODO，逐个改成 return x * i。
记录：steps / compactions / prunes / tokens / 修好几个。
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from mini_harness import Config, build_agent

MODULES = 10


def make_workspace(root: pathlib.Path) -> None:
    for index in range(1, MODULES + 1):
        (root / f"mod{index:02d}.py").write_text(
            f"def f{index}(x):\n    # TODO: multiply by {index}\n    return x\n",
            encoding="utf-8",
        )


def fixed_count(root: pathlib.Path) -> int:
    count = 0
    for index in range(1, MODULES + 1):
        text = (root / f"mod{index:02d}.py").read_text(encoding="utf-8")
        if f"x * {index}" in text or f"x*{index}" in text:
            count += 1
    return count


def run_arm(name: str, small_window: bool, tiny: bool = False) -> dict:
    root = pathlib.Path(tempfile.mkdtemp(prefix=f"card38-{name}-"))
    make_workspace(root)
    config = Config.from_env(root, arm="LC")
    if tiny:
        config.context_window = 3_000
        config.headroom_tokens = 500
        config.output_reserve = 500
    elif small_window:
        config.context_window = 32_000
        config.headroom_tokens = 8_000
        config.output_reserve = 8_000
    config.max_steps = 40
    config.max_turn_seconds = 900

    agent = build_agent(config, session_id=name)
    try:
        result = agent.run_turn(
            "mod01.py 到 mod10.py 每个文件里都有一个 TODO 注释，"
            "把每个 fN(x) 改成 return x * N（N 是文件名里的数字）。全部改完再收尾。"
        )
        summary = [r for r in agent.tracer.records if r.get("kind") == "summary"]
        record = summary[-1] if summary else {}
        return {
            "arm": name,
            "threshold": config.threshold_tokens,
            "reason": result.reason,
            "steps": result.steps,
            "compactions": record.get("compactions", 0),
            "compaction_attempts": record.get("compaction_attempts", 0),
            "prunes": record.get("prunes", 0),
            "tokens_saved": record.get("tokens_saved", 0),
            "prompt_tokens": record.get("prompt_tokens", 0),
            "completion_tokens": record.get("completion_tokens", 0),
            "max_step_prompt": max(
                (r.get("prompt_tokens_api") or 0 for r in agent.tracer.records if r.get("kind") == "step"),
                default=0,
            ),
            "fixed": fixed_count(root),
            "workspace": str(root),
        }
    finally:
        agent.close()


def main() -> int:
    key = os.environ.get("MINI_API_KEY", "")
    if not key:
        print(json.dumps({"error": "MINI_API_KEY missing"}))
        return 2
    out = []
    only = sys.argv[1] if len(sys.argv) > 1 else None
    arms = [("tiny", False, True), ("small", True, False), ("large", False, False)]
    if only:
        arms = [arm for arm in arms if arm[0] == only]
    for name, small, tiny in arms:
        try:
            out.append(run_arm(name, small, tiny))
        except Exception as exc:  # noqa: BLE001
            out.append({"arm": name, "error": f"{type(exc).__name__}: {exc}"})
        print(json.dumps(out[-1], ensure_ascii=False), flush=True)
    print("RESULT " + json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
