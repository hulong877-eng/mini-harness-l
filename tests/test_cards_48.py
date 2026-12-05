"""变化追踪的上限：大工作区不能让每轮 turn 卡住。"""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness.changes import MAX_FILES, MAX_SECONDS, capture


class CaptureBoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-cap-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_many_files_hit_the_cap_without_timing_out(self):
        for index in range(MAX_FILES + 200):
            (self.dir / f"f{index:05d}.txt").write_text("x", encoding="utf-8")
        started = time.perf_counter()
        snapshot = capture(self.dir)
        elapsed = time.perf_counter() - started
        self.assertTrue(snapshot.truncated, "超过上限必须标记 truncated")
        self.assertLessEqual(len(snapshot), MAX_FILES)
        self.assertLess(elapsed, MAX_SECONDS + 3.0, f"扫了 {elapsed:.1f}s，太慢")

    def test_eval_results_are_skipped(self):
        results = self.dir / "eval" / "results"
        results.mkdir(parents=True)
        for index in range(50):
            (results / f"trace{index}.jsonl").write_text("{}", encoding="utf-8")
        (self.dir / "src.py").write_text("x = 1\n", encoding="utf-8")
        snapshot = capture(self.dir)
        paths = set(snapshot.files)
        self.assertIn("src.py", paths)
        self.assertFalse(
            [p for p in paths if p.startswith("eval/results")], "评测产物不该进入变化追踪"
        )

    def test_small_tree_is_not_truncated(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        snapshot = capture(self.dir)
        self.assertFalse(snapshot.truncated)
        self.assertIn("a.py", snapshot.files)


if __name__ == "__main__":
    unittest.main()
