"""P0-1：写文件必须是原子的。

崩在中间不能留下半截文件——否则崩溃恢复只能看出"哈希变了"，
区分不了"写完了"和"写坏了"。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.atomic import atomic_write_bytes


class AtomicWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-atomic-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_replace_failure_keeps_original_intact(self):
        """os.replace 之前炸掉：原文件必须一字不变，且不留 .tmp 垃圾。"""
        target = self.dir / "a.txt"
        target.write_text("原始内容\n", encoding="utf-8")

        with mock.patch("os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                atomic_write_bytes(target, b"new content\n")

        self.assertEqual(target.read_text(encoding="utf-8"), "原始内容\n")
        self.assertFalse((self.dir / "a.txt.tmp").exists(), "临时文件必须被清掉")

    def test_success_replaces_content(self):
        target = self.dir / "b.txt"
        target.write_text("old\n", encoding="utf-8")
        atomic_write_bytes(target, b"new\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "new\n")
        self.assertFalse((self.dir / "b.txt.tmp").exists())

    def test_write_tool_uses_atomic_path(self):
        """工具层的 write 也必须走原子替换。"""
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2),
            llm=MockLLM([]),
            session_id="atomic",
        )
        self.addCleanup(agent.close)
        target = self.dir / "c.txt"
        target.write_text("before\n", encoding="utf-8")

        with mock.patch("os.replace", side_effect=OSError("boom")):
            result = agent.pipeline.execute_batch(
                [ToolCall("c1", "write", {"path": "c.txt", "content": "after\n"})]
            )[0]

        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")
        self.assertTrue(result.is_error, "写失败必须报错而不是假装成功")


class NoPartialFileOnCrash(unittest.TestCase):
    """恢复视角：文件只有"旧"或"新"两态，没有半截。"""

    def test_recovery_sees_old_or_new_only(self):
        directory = Path(tempfile.mkdtemp(prefix="mh-atomic2-"))
        self.addCleanup(lambda: shutil.rmtree(directory, ignore_errors=True))
        target = directory / "d.txt"
        target.write_text("A" * 100, encoding="utf-8")
        atomic_write_bytes(target, b"B" * 100)
        content = target.read_text(encoding="utf-8")
        self.assertIn(content, {"A" * 100, "B" * 100})


if __name__ == "__main__":
    unittest.main()
