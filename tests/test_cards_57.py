"""P2-10：归档命令——活跃日志只追加，归档是显式动作。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import mini_harness.webui as webui
from mini_harness.archive import archive_session, archived_meta, read_archived
from mini_harness.log import LogStore

REPO = Path(__file__).resolve().parents[1]


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-archive-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.sessions = self.dir / ".mini-harness" / "sessions"
        self.sessions.mkdir(parents=True)
        self.sid = "s20260101-000000-abcd"
        log = LogStore(self.sessions / self.sid / "session.jsonl")
        log.append("turn_start", {"turn_id": "t1", "input_source": "user"})
        log.append("user_message", {"text": "要归档的会话", "source": "user"})
        log.append("assistant_message", {"text": "好的", "tool_calls": []})
        log.append("turn_end", {"turn_id": "t1", "reason": "completed", "steps": 1})

    def test_archive_shrinks_log_and_keeps_metadata(self):
        source = self.sessions / self.sid / "session.jsonl"
        raw_size = source.stat().st_size
        target = archive_session(self.dir, self.sid)

        self.assertTrue(target.is_file())
        self.assertFalse(source.exists(), "归档后原日志应删除")
        self.assertLess(target.stat().st_size, raw_size)

        meta = archived_meta(self.dir, self.sid)
        self.assertEqual(meta["session"], self.sid)
        self.assertIn("要归档的会话", read_archived(self.dir, self.sid))

    def test_list_and_replay_still_work_after_archive(self):
        archive_session(self.dir, self.sid)

        rows = webui.list_sessions(self.dir)
        row = next(r for r in rows if r["id"] == self.sid)
        self.assertEqual(row["title"], "要归档的会话")

        events = webui.read_session(self.dir, self.sid)
        kinds = [e["kind"] for e in events]
        self.assertIn("user", kinds)
        self.assertIn("delta", kinds)

    def test_cli_archive_by_session(self):
        result = subprocess.run(
            [sys.executable, "-m", "mini_harness", "--workspace", str(self.dir),
             "archive", "--session", self.sid],
            cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        self.assertIn("已归档", result.stdout)
        self.assertTrue((self.dir / ".mini-harness" / "archive" / f"{self.sid}.jsonl.gz").is_file())

    def test_unknown_session_is_skipped_not_crash(self):
        result = subprocess.run(
            [sys.executable, "-m", "mini_harness", "--workspace", str(self.dir),
             "archive", "--session", "no-such-session"],
            cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("跳过", result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
