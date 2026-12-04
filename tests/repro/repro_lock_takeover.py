"""证据：陈旧锁可以接管（进程被杀后任务不会永久卡死）。

跑法：python tests/repro/repro_lock_takeover.py
期望：死 pid 锁 -> 接管成功；活锁 -> ConflictError。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import os
import tempfile
import time

from mini_harness.tasks import ConflictError, TaskError, TaskStore


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="repro-lock-"))
    store = TaskStore(tmp / "tasks")
    task = store.create("任务")

    lock = tmp / "tasks" / f"{task.id}.lock"
    lock.write_text("999999 1.0", encoding="ascii")  # 已死 pid
    claimed = store.claim(task.id)
    ok1 = claimed.status == "doing"

    task2 = store.create("任务2")
    lock2 = tmp / "tasks" / f"{task2.id}.lock"
    lock2.write_text(f"{os.getpid()} {time.time():.3f}", encoding="ascii")  # 活锁
    ok2 = False
    try:
        store.claim(task2.id)
    except (ConflictError, TaskError):
        ok2 = True

    print(f"死锁接管: {ok1}; 活锁阻塞: {ok2}")
    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    raise SystemExit(main())
