"""卡 28（spill）· 卡 30（会话格式版本化）的测试。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LogStore, MockLLM, ToolCall, build_agent
from mini_harness.approval import Approval, AutoApprove
from mini_harness.log import LogFormatError, migrate_v0_to_v1
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolPipeline, default_registry


class SessionFormatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-fmt-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_new_log_starts_with_meta(self):
        log = LogStore(self.dir / "s.jsonl")
        first = json.loads((self.dir / "s.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first["type"], "session_meta")
        self.assertEqual(first["payload"]["v"], 1)
        self.assertEqual(log.meta.get("v"), 1)
        self.assertEqual(log.read(), [], "版本头不该出现在事件列表里")

    def test_old_log_is_migrated_on_open(self):
        # 用真实写入生成日志，再把版本头去掉，模拟 v0 老文件
        path = self.dir / "old.jsonl"
        fresh = LogStore(path)
        fresh.append("turn_start", {"turn_id": "t1", "input_source": "user"})
        fresh.append("user_message", {"text": "老日志", "source": "user"})
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(lines[1:]) + "\n", encoding="utf-8")

        log = LogStore(path)
        first = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first["type"], "session_meta")
        self.assertEqual(len(log.read()), 2, "迁移不该丢事件")
        self.assertEqual(log.read()[1].payload["text"], "老日志")

    def test_migrate_helper_is_idempotent(self):
        path = self.dir / "x.jsonl"
        path.write_text("", encoding="utf-8")
        self.assertTrue(migrate_v0_to_v1(path))
        self.assertFalse(migrate_v0_to_v1(path))

    def test_unknown_version_is_rejected_clearly(self):
        path = self.dir / "bad.jsonl"
        path.write_text(
            json.dumps({"type": "session_meta", "seq": 0, "payload": {"v": 99}}) + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(LogFormatError) as caught:
            LogStore(path)
        self.assertIn("v=99", str(caught.exception))
        self.assertIn("v=1", str(caught.exception))


class SpillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-spill-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "big.txt").write_text("x" * 200_000 + "\n", encoding="utf-8")

    def _agent(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([]), session_id="spill")
        self.addCleanup(agent.close)
        return agent

    def test_large_output_goes_to_spill_file(self):
        agent = self._agent()
        command = 'python -c "print(\'x\' * 500000)"'
        result = agent.pipeline.execute_batch([ToolCall("c1", "bash", {"command": command})])[0]
        self.assertFalse(result.is_error, result.content)
        self.assertIn("output spilled", result.content)
        self.assertLess(len(result.content), 6000, "上下文里只该留头尾")

        spill = agent.pipeline.context.extra["spill_dir"] / "c1.txt"
        self.assertTrue(spill.is_file(), "全文应当落盘")
        self.assertGreater(spill.stat().st_size, 400_000)
        self.assertIn(str(spill), result.content)

    def test_small_output_is_untouched(self):
        agent = self._agent()
        result = agent.pipeline.execute_batch([ToolCall("c1", "bash", {"command": "echo hello"})])[0]
        self.assertEqual(result.content.strip(), "hello")
        self.assertNotIn("spilled", result.content)

    def test_agent_close_keeps_spill_files(self):
        agent = self._agent()
        agent.pipeline.execute_batch(
            [ToolCall("c1", "bash", {"command": 'python -c "print(\'y\' * 500000)"'})]
        )
        spill_dir = agent.pipeline.context.extra["spill_dir"]
        agent.close()
        self.assertTrue(spill_dir.is_dir(), "close 不该删 spill 目录")


if __name__ == "__main__":
    unittest.main()
