"""卡 44（记忆管理）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.memory import DocStore, note_id, normalize, parse_notes, render_notes, Note


class NoteFormatTests(unittest.TestCase):
    def test_normalize_and_id(self):
        self.assertEqual(normalize("  测试命令是  make test-fast。 "), "测试命令是 make test-fast")
        self.assertEqual(note_id("测试命令是 make test-fast"), note_id("测试命令是  make test-fast。"))
        self.assertEqual(len(note_id("x")), 8)

    def test_roundtrip(self):
        notes = [Note(text="用 ruff", created="2026-12-01")]
        rendered = render_notes(["# 项目约定"], notes)
        preamble, parsed = parse_notes(rendered)
        self.assertEqual(preamble, ["# 项目约定"])
        self.assertEqual(parsed[0].text, "用 ruff")
        self.assertEqual(parsed[0].id, notes[0].id)

    def test_legacy_line_is_parsed(self):
        preamble, notes = parse_notes("- 老格式约定  <!-- 2026-11-01 10:00 -->")
        self.assertEqual(notes[0].text, "老格式约定")
        self.assertEqual(notes[0].created, "2026-11-01")


class DedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-mem-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md")

    def test_same_note_twice_updates_count(self):
        self.store.upsert_note("测试命令是 make test")
        first = self.store.load()
        self.store.upsert_note("测试命令是  make test。")  # 归一化后同一条
        text = self.store.load()
        self.assertEqual(text.count("测试命令是 make test"), 1, "同一条只该有一行")
        lines = [line for line in text.splitlines() if line.startswith("- [")]
        self.assertEqual(len(lines), 1)
        self.assertIn("count=2", lines[0])
        self.assertNotEqual(first, text, "updated 应当变化")

    def test_pin_survives_eviction(self):
        self.store.upsert_note("重要约定", pinned=True)
        for index in range(400):
            self.store.upsert_note(f"普通约定 {index} " + "填充" * 20)
        text = self.store.load()
        self.assertIn("重要约定", text, "pinned 不该被搬走")

    def test_oversized_note_raises(self):
        with self.assertRaises(ValueError):
            self.store.upsert_note("甲" * 25_000)  # 75KB，超过默认 64KB


class TtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-ttl-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md")

    def test_expired_note_moves_to_archive(self):
        """不靠 sleep：直接把 updated 改旧，判定必须确定。"""
        self.store.upsert_note("短命约定", ttl="1s")
        self.assertIn("短命约定", self.store.load(), "刚写的必须在 active")

        # 把 updated= 改成一小时前，模拟"这条早该过期了"
        doc = self.dir / "AGENTS.md"
        raw = doc.read_text(encoding="utf-8")
        from datetime import datetime, timedelta

        old_stamp = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
        import re

        patched = re.sub(r"updated=[0-9T:\-]+", f"updated={old_stamp}", raw, count=1)
        doc.write_text(patched, encoding="utf-8")

        text = self.store.load()
        self.assertNotIn("短命约定", text, "过期的不该还在 active")
        self.assertIn("短命约定", self.store.archive_doc.read_text(encoding="utf-8"))
        self.assertEqual(self.store.stats()["expired"], 1)


class EvictionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-evict-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md", max_bytes=16_000)

    def test_newest_notes_stay_active_old_ones_archived(self):
        # 300 条 × ~100B ≈ 30KB > 16KB
        lines = ["# 项目约定"]
        for index in range(300):
            note = Note(text=f"约定 {index:03d} " + "内容" * 12, created="2026-12-01")
            note.updated = f"2026-12-01T00:{index // 60:02d}:{index % 60:02d}"
            lines.append(note.line())
        (self.dir / "AGENTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

        text = self.store.load()
        stats = self.store.stats()
        self.assertLessEqual(len(text.encode("utf-8")), 16_000)
        self.assertFalse(stats["truncated"], "不再用截断")
        self.assertGreater(stats["evicted"], 0)
        # 最近写的那条必须仍在 active（旧实现会把它截掉）
        self.assertIn("约定 299", text)
        # 最早的被搬进 archive
        archive = self.store.archive_doc.read_text(encoding="utf-8")
        self.assertIn("约定 000", archive)
        self.assertNotIn("约定 000", text)

    def test_recall_finds_archived_notes(self):
        self.store.upsert_note("归档里的关键词 alpha")
        self.store.forget(note_id("归档里的关键词 alpha"))
        self.assertNotIn("alpha", self.store.load(), "active 里不该再有")
        hits = self.store.recall("alpha")
        self.assertEqual(len(hits), 1)
        self.assertIn("alpha", hits[0].text)


class MemoryToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-memtool-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self):
        agent = build_agent(
            Config(workspace=self.dir, arm="L", max_steps=2), llm=MockLLM([]), session_id="mem"
        )
        self.addCleanup(agent.close)
        return agent

    def _run(self, agent, arguments):
        return agent.pipeline.execute_batch([ToolCall("c1", "memory", arguments)])[0]

    def test_list_and_recall_and_forget(self):
        agent = self._agent()
        agent.memory.doc.upsert_note("部署脚本用 fab deploy")

        listing = self._run(agent, {"action": "list"})
        self.assertFalse(listing.is_error, listing.content)
        self.assertIn("notes=1", listing.content)

        hits = self._run(agent, {"action": "recall", "query": "fab"})
        self.assertIn("部署脚本", hits.content)

        note = note_id("部署脚本用 fab deploy")
        forgotten = self._run(agent, {"action": "forget", "id": note})
        self.assertIn("forgotten", forgotten.content)
        self.assertNotIn("部署脚本", agent.memory.doc.load(), "active 里不该再有")
        # 归档仍可被 recall 命中（forget 是搬家，不是删除）
        self.assertIn("部署脚本", self._run(agent, {"action": "recall", "query": "fab"}).content)


if __name__ == "__main__":
    unittest.main()
