"""并发（team / 并行只读 / map_parallel）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.approval import Approval, AutoApprove
from mini_harness.concurrency import map_parallel, rmtree_retry
from mini_harness.log import LogStore
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolPipeline, default_registry


class MapParallelTests(unittest.TestCase):
    def test_runs_concurrently(self):
        def slow(value: int) -> int:
            time.sleep(0.2)
            return value * 2

        started = time.perf_counter()
        results = map_parallel(slow, [1, 2, 3, 4], max_workers=4)
        elapsed = time.perf_counter() - started

        self.assertEqual(results, [2, 4, 6, 8])
        self.assertLess(elapsed, 0.55, f"没有并行：{elapsed:.2f}s（串行应约 0.8s）")

    def test_order_is_input_order(self):
        def delay(value: int) -> int:
            time.sleep(0.05 * (5 - value))
            return value

        self.assertEqual(map_parallel(delay, [1, 2, 3, 4], max_workers=4), [1, 2, 3, 4])

    def test_exception_isolated(self):
        def sometimes(value: int) -> int:
            if value == 2:
                raise RuntimeError("boom")
            return value

        results = map_parallel(sometimes, [1, 2, 3], max_workers=3)
        self.assertEqual(results[0], 1)
        self.assertIsInstance(results[1], RuntimeError)
        self.assertEqual(results[2], 3)

    def test_empty(self):
        self.assertEqual(map_parallel(lambda x: x, [], max_workers=4), [])


class TeamToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-team-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        log = LogStore(self.dir / ".mini-harness" / "s.jsonl")
        self.pipeline = ToolPipeline(
            default_registry(detect_shell()), Approval(log=log, answerers=[AutoApprove()]), self.dir
        )

    def _run(self, arguments):
        return self.pipeline.execute_batch([ToolCall("c1", "team", arguments)])[0]

    def test_team_returns_all_results_in_order(self):
        class FakeResult:
            def __init__(self, index: int) -> None:
                self.id = f"sub-{index}"
                self.text = f"结果 {index}"
                self.steps = index
                self.truncated = False
                self.error = None

            def as_trace(self) -> dict:
                return {"id": self.id, "steps": self.steps}

        captured = {}

        def factory(descriptions, max_steps, cancel=None):
            captured["descriptions"] = descriptions
            captured["max_steps"] = max_steps
            captured["cancel"] = cancel
            return [FakeResult(i + 1) for i in range(len(descriptions))]

        self.pipeline.context.services.team = factory
        result = self._run({"tasks": ["任务一", "任务二", "任务三"], "max_steps": 5})

        self.assertFalse(result.is_error, result.content)
        self.assertEqual(captured["descriptions"], ["任务一", "任务二", "任务三"])
        self.assertEqual(captured["max_steps"], 5)
        self.assertIn("ran 3 subagents", result.content)
        self.assertLess(result.content.index("结果 1"), result.content.index("结果 3"))

    def test_team_rejects_empty_list(self):
        result = self._run({"tasks": []})
        self.assertTrue(result.is_error)
        self.assertIn("non-empty list", result.content)

    def test_team_rejects_too_many(self):
        result = self._run({"tasks": [f"t{i}" for i in range(9)]})
        self.assertTrue(result.is_error)
        self.assertIn("at most 8", result.content)


class ParallelReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-par-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        for index in range(4):
            (self.dir / f"f{index}.py").write_text(f"x = {index}\n", encoding="utf-8")
        log = LogStore(self.dir / ".mini-harness" / "s.jsonl")
        self.pipeline = ToolPipeline(
            default_registry(detect_shell()), Approval(log=log, answerers=[AutoApprove()]), self.dir
        )

    def test_reads_run_in_parallel_and_keep_order(self):
        calls = [ToolCall(f"c{i}", "read", {"path": f"f{i}.py"}) for i in range(4)]
        started = time.perf_counter()
        results = self.pipeline.execute_batch(calls)
        elapsed = time.perf_counter() - started

        self.assertEqual([r.call_id for r in results], ["c0", "c1", "c2", "c3"])
        self.assertTrue(all(not r.is_error for r in results))
        self.assertIn("x = 3", results[3].content)
        self.assertLess(elapsed, 2.0)

    def test_writes_stay_sequential(self):
        calls = [
            ToolCall("c1", "write", {"path": "new.txt", "content": "hi\n"}),
            ToolCall("c2", "read", {"path": "new.txt"}),
        ]
        results = self.pipeline.execute_batch(calls)
        self.assertFalse(results[0].is_error)
        self.assertIn("hi", results[1].content)  # read 会带行号


class RmtreeRetryTests(unittest.TestCase):
    def test_removes_directory(self):
        directory = Path(tempfile.mkdtemp(prefix="mh-rm-"))
        (directory / "a.txt").write_text("x", encoding="utf-8")
        self.assertTrue(rmtree_retry(directory))
        self.assertFalse(directory.exists())


if __name__ == "__main__":
    unittest.main()
