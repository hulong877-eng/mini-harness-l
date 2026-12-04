"""卡 18（SQLite FTS5 会话搜索）的测试。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness.session_index import SessionIndex, export_markdown


def write_session(root: Path, session_id: str, turns: list[tuple[str, str]]) -> Path:
    """turns: [(role, text)]，每条一个 turn，方便断言 turn_id。"""
    directory = root / session_id
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "session.jsonl"
    lines = []
    for index, (role, text) in enumerate(turns, start=1):
        turn_id = f"t{index}"
        lines.append({"type": "turn_start", "payload": {"turn_id": turn_id}, "ts": f"2026-12-01T00:0{index}:00"})
        kind = "user_message" if role == "user" else "assistant_message"
        lines.append({"type": kind, "payload": {"text": text, "source": "user"}, "ts": f"2026-12-01T00:0{index}:01"})
    log.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in lines) + "\n", encoding="utf-8")
    return log


class SessionSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.sessions = self.root / "sessions"
        self.db = self.root / "index.db"
        write_session(self.sessions, "s1", [("user", "帮我修一下部署脚本"), ("assistant", "好的，先看脚本")])
        write_session(self.sessions, "s2", [("user", "解释一下压缩算法"), ("assistant", "压缩分剪枝和摘要")])
        write_session(self.sessions, "s3", [("user", "写个测试"), ("assistant", "测试已经补上")])

    def test_unique_keyword_hits_only_one_session(self):
        index = SessionIndex(self.db, self.sessions)
        index.rebuild()
        hits = index.search("部署")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].session_id, "s1")
        self.assertEqual(hits[0].role, "user")
        self.assertIn("部署", hits[0].snippet)  # 短查询走 LIKE 回退，无高亮括号

    def test_incremental_skips_unchanged(self):
        index = SessionIndex(self.db, self.sessions)
        first = index.rebuild()
        self.assertEqual(first["indexed"], 3)
        second = index.rebuild()
        self.assertEqual(second["indexed"], 0)
        self.assertEqual(second["skipped"], 3)

    def test_deleted_session_is_removed_without_error(self):
        index = SessionIndex(self.db, self.sessions)
        index.rebuild()
        import shutil

        shutil.rmtree(self.sessions / "s2")
        stats = index.rebuild()
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(index.search("压缩"), [])

    def test_turn_id_is_recorded(self):
        index = SessionIndex(self.db, self.sessions)
        index.rebuild()
        hit = index.search("部署")[0]
        self.assertEqual(hit.turn_id, "t1")

    def test_v0_session_without_meta_can_be_indexed(self):
        """卡 30 加了 session_meta；老日志（没有 meta 行）必须仍能建索引。"""
        directory = self.sessions / "s-v0"
        directory.mkdir()
        lines = [
            json.dumps({"type": "turn_start", "payload": {"turn_id": "t1"}}),
            json.dumps({"type": "user_message", "payload": {"text": "迁移前的会话记录", "source": "user"}}),
        ]
        (directory / "session.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        index = SessionIndex(self.db, self.sessions)
        stats = index.rebuild()
        self.assertGreaterEqual(stats["indexed"], 4)
        hits = index.search("迁移前")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].session_id, "s-v0")

    def test_search_1000_messages_under_200ms(self):
        big = self.sessions / "s4"
        big.mkdir()
        lines = []
        for index in range(1000):
            lines.append(json.dumps({"type": "turn_start", "payload": {"turn_id": f"t{index}"}}))
            lines.append(
                json.dumps(
                    {"type": "user_message", "payload": {"text": f"第 {index} 条普通消息 filler", "source": "user"}}
                )
            )
        lines.append(json.dumps({"type": "user_message", "payload": {"text": "稀有关键词 needle", "source": "user"}}))
        (big / "session.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        index = SessionIndex(self.db, self.sessions)
        index.rebuild()
        started = time.perf_counter()
        hits = index.search("needle")
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(len(hits), 1)
        self.assertLess(elapsed_ms, 200, f"搜索太慢：{elapsed_ms:.1f}ms")


class ExportErrorTests(unittest.TestCase):
    def test_error_output_is_rendered_with_err_marker(self):
        from mini_harness.session_index import export_markdown

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "s1" / "session.jsonl"
            log.parent.mkdir(parents=True)
            events = [
                {"type": "user_message", "payload": {"text": "跑测试", "source": "user"}},
                {
                    "type": "assistant_message",
                    "payload": {"text": "", "tool_calls": [{"name": "bash", "arguments": {}}]},
                },
                {
                    "type": "tool_result",
                    "payload": {"name": "bash", "content": "line1\nline2\nline3\nline4", "is_error": True},
                },
            ]
            log.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
            text = export_markdown(log)
            self.assertIn("bash (ERR):", text)
            self.assertIn("line1", text)
            self.assertNotIn("line4", text, "只保留前 3 行")


class ExportTests(unittest.TestCase):
    def test_export_markdown_has_roles_and_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "s1" / "session.jsonl"
            log.parent.mkdir(parents=True)
            events = [
                {"type": "user_message", "payload": {"text": "改一下 README", "source": "user"}},
                {"type": "assistant_message", "payload": {"text": "好的", "tool_calls": [{"name": "read", "arguments": {}}]}},
                {"type": "tool_result", "payload": {"name": "read", "content": "第一行\n第二行", "is_error": False}},
            ]
            log.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
            text = export_markdown(log)
            self.assertIn("# 会话 s1", text)
            self.assertIn("## 用户", text)
            self.assertIn("## 助手", text)
            self.assertIn("- read:", text)
            self.assertIn("第一行", text)


if __name__ == "__main__":
    unittest.main()
