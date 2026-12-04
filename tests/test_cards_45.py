"""卡 45（剩余修复）的测试：审批超时、bash 绕过护栏。"""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, LogStore, MockLLM, ToolCall, build_agent
from mini_harness.approval import Approval


class ApprovalTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-appr-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.log = LogStore(self.dir / ".mini-harness" / "s.jsonl")

    def test_blocking_answerer_times_out_as_cancelled(self):
        def never_returns(request):
            time.sleep(5)
            return "allowed-once"

        approval = Approval(log=self.log, answerers=[never_returns])
        started = time.perf_counter()
        outcome = approval.request(
            "write", "c1", {"path": "a.txt"}, reason="risk=write", timeout_s=0.1
        )
        elapsed = time.perf_counter() - started

        self.assertEqual(outcome, "cancelled")
        self.assertLess(elapsed, 2.0, "超时不该真的等 5 秒")
        decided = [e for e in self.log.read() if e.type == "approval_decided"]
        self.assertEqual(decided[-1].payload["decided_by"], "timeout")

    def test_fast_answerer_is_unaffected(self):
        approval = Approval(log=self.log, answerers=[lambda request: "allowed-once"])
        self.assertEqual(approval.request("write", "c1", {}, timeout_s=5), "allowed-once")

    def test_no_timeout_keeps_sync_path(self):
        approval = Approval(log=self.log, answerers=[lambda request: "rejected"])
        self.assertEqual(approval.request("write", "c1", {}, timeout_s=None), "rejected")


class BashGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-bashguard-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "a.txt").write_text("原始内容\n", encoding="utf-8")

    def _agent(self):
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2), llm=MockLLM([]), session_id="bg"
        )
        self.addCleanup(agent.close)
        return agent

    def _run(self, agent, name, arguments):
        return agent.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_shell_modification_invalidates_receipt(self):
        agent = self._agent()
        self.assertFalse(self._run(agent, "read", {"path": "a.txt"}).is_error)

        command = (
            'python -c "import pathlib; '
            "pathlib.Path('a.txt').write_text('被 shell 改了', encoding='utf-8')\""
        )
        result = self._run(agent, "bash", {"command": command})
        self.assertFalse(result.is_error, result.content)
        self.assertIn("shell modified", result.content)
        self.assertIn("a.txt", result.content)

        edit = self._run(agent, "edit", {"path": "a.txt", "old_string": "被 shell", "new_string": "改回"})
        self.assertTrue(edit.is_error)
        self.assertIn("stale read", edit.content)

    def test_reread_clears_stale_flag(self):
        agent = self._agent()
        self._run(agent, "read", {"path": "a.txt"})
        command = (
            'python -c "import pathlib; '
            "pathlib.Path('a.txt').write_text('被 shell 改了', encoding='utf-8')\""
        )
        self._run(agent, "bash", {"command": command})
        self.assertFalse(self._run(agent, "read", {"path": "a.txt"}).is_error)
        edit = self._run(agent, "edit", {"path": "a.txt", "old_string": "被 shell", "new_string": "改回"})
        self.assertFalse(edit.is_error, edit.content)

    def test_untouched_file_keeps_receipt(self):
        agent = self._agent()
        self._run(agent, "read", {"path": "a.txt"})
        result = self._run(agent, "bash", {"command": "echo hi"})
        self.assertNotIn("shell modified", result.content)
        edit = self._run(agent, "edit", {"path": "a.txt", "old_string": "原始", "new_string": "新的"})
        self.assertFalse(edit.is_error, edit.content)


if __name__ == "__main__":
    unittest.main()
