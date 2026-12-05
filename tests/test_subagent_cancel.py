"""父取消传导到子 agent（对齐 DSH manager.interrupt）。

改造前：`task`/`team` 是阻塞调用，父 cancel 只在工具边界检查——子 agent 会继续跑完。
改造后：父的 cancel Event 被 watcher 监听，置位即 `agent.cancel()`，子 agent 在下一个
step 边界收尾。
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, ToolCall
from mini_harness.subagent import run_subagent


class SlowLoopLLM:
    """每一步都慢一点、且总是要调一次 ls，让取消有机会落在中途。"""

    def __init__(self) -> None:
        self.last_model = "slow"
        self.calls = 0

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.calls += 1
        time.sleep(0.05)
        return LLMResponse(
            text="",
            tool_calls=[ToolCall(f"c{self.calls}", "ls", {"path": "."})],
        )


class SubagentCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp())
        (self.ws / "a.txt").write_text("x\n", encoding="utf-8")
        self.base = Path(tempfile.mkdtemp())
        self.config = Config(workspace=self.ws, arm="L")

    def test_precancelled_parent_skips_child_turn(self):
        cancel = threading.Event()
        cancel.set()
        result = run_subagent(
            config=self.config,
            llm=SlowLoopLLM(),
            base_dir=self.base,
            workspace=self.ws,
            task="子任务",
            max_steps=10,
            cancel=cancel,
        )
        self.assertEqual(result.reason, "cancelled")
        self.assertEqual(result.steps, 0)

    def test_cancel_during_run_stops_child_early(self):
        cancel = threading.Event()
        llm = SlowLoopLLM()
        box: dict = {}

        def run() -> None:
            box["result"] = run_subagent(
                config=self.config,
                llm=llm,
                base_dir=self.base,
                workspace=self.ws,
                task="子任务",
                max_steps=100,
                cancel=cancel,
            )

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.3)
        cancel.set()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "子 agent 应在父取消后收尾")
        result = box["result"]
        self.assertEqual(result.reason, "cancelled")
        self.assertLess(result.steps, 100, "取消应让它提前停，而不是跑满 100 步")


if __name__ == "__main__":
    unittest.main()
