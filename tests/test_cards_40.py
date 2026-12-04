"""卡 40（session 导出 + 列表分页）的测试。"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import LogStore
from mini_harness.cli import main as cli_main


def make_session(workspace: Path, session_id: str, turns: int = 2) -> None:
    log = LogStore(workspace / ".mini-harness" / "sessions" / session_id / "session.jsonl")
    for index in range(turns):
        log.append("turn_start", {"turn_id": f"t{index}", "input_source": "user"})
        log.append("user_message", {"text": f"问题 {index}", "source": "user"})
        log.append("assistant_message", {"text": f"回答 {index}", "tool_calls": []})


class SessionListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-sess-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        for i in range(5):
            make_session(self.dir, f"s{i:02d}", turns=3)

    def test_list_json_is_paginated(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli_main(["--workspace", str(self.dir), "--list", "--limit", "2", "--offset", "1", "--json"])
        self.assertEqual(code, 0)
        rows = json.loads(buffer.getvalue())
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(row["turns"] for row in rows), [3, 3])

    def test_list_json_has_fields(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            cli_main(["--workspace", str(self.dir), "--list", "--json"])
        rows = json.loads(buffer.getvalue())
        self.assertEqual(len(rows), 5)
        for key in ("id", "size", "turns", "last_active"):
            self.assertIn(key, rows[0])

    def test_export_all_writes_markdown(self):
        out = self.dir / "exports"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli_main(["--workspace", str(self.dir), "--export-all", "--out", str(out)])
        self.assertEqual(code, 0)
        self.assertEqual(len(list(out.glob("*.md"))), 5)
        text = (out / "s00.md").read_text(encoding="utf-8")
        self.assertIn("问题 0", text)
        self.assertIn("回答 0", text)

    def test_show_nonexistent_exits_nonzero(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = cli_main(["--workspace", str(self.dir), "--show", "nope"])
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
