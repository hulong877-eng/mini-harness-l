"""证据：崩溃后"哪些文件可能已被修改"。

跑法：python tests/repro/repro_crash_recovery.py
期望：文案含 may have applied 与文件名。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import hashlib
import json
import tempfile

from mini_harness import LogStore


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="repro-crash-"))
    target = tmp / "a.txt"
    target.write_text("before\n", encoding="utf-8")
    before = hashlib.sha256(target.read_bytes()).hexdigest()

    log = LogStore(tmp / ".mini-harness" / "s.jsonl", workspace=tmp)
    log.append(
        "assistant_message",
        {"text": "", "tool_calls": [{"call_id": "c1", "name": "write", "arguments": {}}]},
    )
    log.append("tool_intent", {"call_id": "c1", "name": "write", "targets": {str(target): before}})
    target.write_text("after\n", encoding="utf-8")  # 副作用已发生

    reopened = LogStore(log.path, workspace=tmp)
    content = [e for e in reopened.read() if e.type == "tool_result"][0].payload["content"]
    ok = "may have applied" in content and "a.txt" in content
    print("恢复文案:", content)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
