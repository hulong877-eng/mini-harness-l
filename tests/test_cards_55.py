"""P1-4：锁要有心跳，才能区分"活着在干活"和"活着但卡死"。"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from mini_harness.tasks import ConflictError, TaskError, TaskStore


class LockHeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-hb-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        # 小阈值：stale 0.3s，心跳约 0.033s
        self.store = TaskStore(self.dir / "tasks", stale_s=0.3, heartbeat_s=0.03)
        self.task = self.store.create("任务")

    def _claim_in_thread(self):
        """在另一个线程持锁，模拟"持有者还活着"。"""
        started = threading.Event()
        release = threading.Event()
        outcome: dict = {}

        def hold():
            from mini_harness.tasks import _LockHandle

            handle = self.store._lock(self.task.id)
            started.set()
            release.wait(5)
            handle.__exit__(None, None, None)

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        started.wait(5)
        return thread, release

    def test_heartbeat_keeps_lock_fresh(self):
        """持有者持续心跳：超过 stale 时间也不该被接管。"""
        thread, release = self._claim_in_thread()
        try:
            time.sleep(0.6)  # 远大于 stale_s=0.3
            with self.assertRaises(ConflictError):
                self.store.claim(self.task.id)
        finally:
            release.set()
            thread.join(timeout=2)

    def test_no_heartbeat_goes_stale(self):
        """持有者活着但不再心跳（卡死）：stale 之后可以接管。"""
        lock = self.dir / "tasks" / f"{self.task.id}.lock"
        lock.write_text(f"{os.getpid()}", encoding="ascii")
        old = time.time() - 3600
        os.utime(lock, (old, old))
        claimed = self.store.claim(self.task.id)
        self.assertEqual(claimed.status, "doing")

    def test_dead_pid_is_taken_over_immediately(self):
        lock = self.dir / "tasks" / f"{self.task.id}.lock"
        lock.write_text("999999", encoding="ascii")
        claimed = self.store.claim(self.task.id)
        self.assertEqual(claimed.status, "doing")

    def test_lock_file_records_only_pid(self):
        """时间戳靠 mtime，内容里只放 pid（心跳只需 utime，不重写文件）。"""
        thread, release = self._claim_in_thread()
        try:
            lock = self.dir / "tasks" / f"{self.task.id}.lock"
            self.assertEqual(lock.read_text(encoding="ascii").strip(), str(os.getpid()))
        finally:
            release.set()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
