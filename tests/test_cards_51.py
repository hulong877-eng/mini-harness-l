"""P0-2：取消必须能打断正在跑的工具，而不是等它超时。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent


class CancelInterruptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-cancel-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self):
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2, tool_timeout_s=30),
            llm=MockLLM([]),
            session_id="cancel",
        )
        self.addCleanup(agent.close)
        return agent

    def test_bash_returns_quickly_after_cancel(self):
        """一个 30 秒的命令，取消后必须 2 秒内返回。"""
        agent = self._agent()
        result: dict = {}

        def run():
            started = time.perf_counter()
            result["res"] = agent.pipeline.execute_batch(
                [
                    ToolCall(
                        "c1",
                        "bash",
                        {
                            # 跨平台：Start-Sleep 只在 Windows 有；带引号的绝对
                            # 路径在 PowerShell 里要 & 前缀。用裸 python 最稳。
                            "command": 'python -c "import time;time.sleep(30)"',
                            "timeout_ms": 30000,
                        },
                    )
                ]
            )[0]
            result["elapsed"] = time.perf_counter() - started

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.6)
        agent.cancel()  # 用户在界面点"停止"
        thread.join(timeout=10)

        self.assertFalse(thread.is_alive(), "取消后工具没有返回")
        self.assertTrue(result["res"].is_error)
        self.assertIn("cancelled", result["res"].content)
        self.assertLess(result["elapsed"], 2.5, f"取消后用了 {result['elapsed']:.1f}s")

    def test_cancelled_batch_still_pairs_every_call(self):
        """被取消时，每个 tool_call 都必须有结果，否则下一轮消息不成对。"""
        agent = self._agent()
        agent.cancel()
        results = agent.pipeline.execute_batch(
            [
                ToolCall("c1", "read", {"path": "a.txt"}),
                ToolCall("c2", "ls", {"path": "."}),
            ]
        )
        self.assertEqual([r.call_id for r in results], ["c1", "c2"])
        self.assertTrue(all(r.is_error for r in results))
        self.assertTrue(all("cancelled" in r.content for r in results))

    def test_not_cancelled_runs_normally(self):
        agent = self._agent()
        result = agent.pipeline.execute_batch([ToolCall("c1", "ls", {"path": "."})])[0]
        self.assertFalse(result.is_error, result.content)


if __name__ == "__main__":
    unittest.main()
