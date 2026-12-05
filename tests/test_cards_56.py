"""P2-9：坏日志要报出位置，而且能修。"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mini_harness.log import LogStore

REPO = Path(__file__).resolve().parents[1]


class CorruptLogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-corrupt-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        # repair 只扫 .mini-harness/sessions/<id>/session.jsonl
        self.path = self.dir / ".mini-harness" / "sessions" / "s1" / "session.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _write_log(self, extra_lines: list[str] | None = None) -> None:
        log = LogStore(self.path)
        log.append("turn_start", {"turn_id": "t1", "input_source": "user"})
        log.append("user_message", {"text": "你好", "source": "user"})
        if extra_lines:
            with self.path.open("a", encoding="utf-8") as handle:
                for line in extra_lines:
                    handle.write(line + "\n")
        log.append("assistant_message", {"text": "在", "tool_calls": []})

    def test_corrupt_line_is_reported_with_line_number(self):
        truncated = '{"seq": 99, "ts": 1.0, "type": '
        self._write_log([truncated])  # 故意截断
        store = LogStore(self.path)
        self.assertEqual(len(store.corrupt_lines), 1)
        item = store.corrupt_lines[0]
        self.assertIsInstance(item["line"], int)
        self.assertIn("error", item)
        # 坏行之后的正常事件仍然读得到
        self.assertTrue(any(e.type == "assistant_message" for e in store.read()))

    def test_dangling_call_is_reported_with_call_id(self):
        log = LogStore(self.path)
        log.append("turn_start", {"turn_id": "t1", "input_source": "user"})
        log.append(
            "assistant_message",
            {
                "text": "",
                "tool_calls": [{"call_id": "call_abc", "name": "write", "arguments": {}}],
            },
        )
        store = LogStore(self.path, repair_on_open=False)
        dangling = store.dangling_calls()
        self.assertEqual(len(dangling), 1)
        self.assertEqual(dangling[0]["call_id"], "call_abc")
        self.assertEqual(dangling[0]["name"], "write")
        # 补完之后不再悬挂
        store.repair_dangling_calls()
        self.assertEqual(LogStore(self.path, repair_on_open=False).dangling_calls(), [])

    def test_repair_command_reports_and_rewrites(self):
        self._write_log(['{"broken": true}'])  # 缺 seq/ts/type -> 坏行
        result = subprocess.run(
            [sys.executable, "-m", "mini_harness", "--workspace", str(self.dir), "repair", "--rewrite"],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        output = result.stdout + result.stderr
        self.assertIn("坏行", output, output[-500:])
        # 备份存在，且重写后坏行消失
        backups = list(self.dir.rglob("session.jsonl.bak"))
        self.assertTrue(backups, "重写前必须备份")
        store = LogStore(self.path)
        self.assertEqual(store.corrupt_lines, [])

    def test_clean_log_reports_no_problem(self):
        self._write_log()
        result = subprocess.run(
            [sys.executable, "-m", "mini_harness", "--workspace", str(self.dir), "repair"],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("没有发现问题", result.stdout)


if __name__ == "__main__":
    unittest.main()
