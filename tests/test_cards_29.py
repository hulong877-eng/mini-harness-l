"""卡 29（每轮变更摘要）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.changes import capture, diff


class ChangeSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-changes-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_no_changes(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        result = diff(capture(self.dir), capture(self.dir))
        self.assertEqual(result["summary"], "no changes")
        self.assertEqual(result["files"], [])

    def test_two_files_changed(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.dir / "b.py").write_text("y = 1\n", encoding="utf-8")
        before = capture(self.dir)
        (self.dir / "a.py").write_text("x = 1\nx = 2\n", encoding="utf-8")
        (self.dir / "c.py").write_text("z = 1\n", encoding="utf-8")
        result = diff(before, capture(self.dir))
        paths = sorted(item["path"] for item in result["files"])
        self.assertEqual(paths, ["a.py", "c.py"])
        self.assertIn("2 files changed", result["summary"])
        self.assertIn("+2", result["summary"])
        self.assertIn("a.py", result["patch"])

    def test_deleted_file_counts(self):
        (self.dir / "gone.py").write_text("a\nb\n", encoding="utf-8")
        before = capture(self.dir)
        (self.dir / "gone.py").unlink()
        result = diff(before, capture(self.dir))
        self.assertEqual(result["files"][0]["status"], "deleted")
        self.assertEqual(result["removed"], 2)


class TurnSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-turn-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def test_summary_records_changes_and_files(self):
        script = [
            LLMResponse(
                tool_calls=[
                    ToolCall("c1", "write", {"path": "a.py", "content": "x = 1\nx = 2\n"}),
                    ToolCall("c2", "write", {"path": "b.py", "content": "y = 1\n"}),
                ]
            ),
            LLMResponse(text="改完了"),
        ]
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=3),
            llm=MockLLM(script),
            session_id="changes",
        )
        self.addCleanup(agent.close)

        # 卡 8：写已存在的文件要先 read
        agent.pipeline.execute_batch([ToolCall("r1", "read", {"path": "a.py"})])
        agent.run_turn("改两个文件")

        summaries = [r for r in agent.tracer.records if r.get("kind") == "summary"]
        self.assertTrue(summaries)
        changes = summaries[-1]["changes"]
        self.assertEqual(len(changes["files"]), 2)
        self.assertIn("2 files changed", changes["summary"])

    def test_next_turn_system_mentions_last_changes(self):
        script = [
            LLMResponse(tool_calls=[ToolCall("c1", "write", {"path": "new.py", "content": "v = 1\n"})]),
            LLMResponse(text="建好了"),
            LLMResponse(text="继续"),
        ]
        llm = MockLLM(script)
        agent = build_agent(Config(workspace=self.dir, arm="L", max_steps=3), llm=llm, session_id="sys")
        self.addCleanup(agent.close)
        agent.run_turn("新建文件")
        agent.run_turn("再来一轮")

        second_system = "\n".join(str(m.get("content") or "") for m in llm.calls[-1])
        self.assertIn("Last turn:", second_system)
        self.assertIn("new.py", second_system)


if __name__ == "__main__":
    unittest.main()
