"""卡 43（跨任务并发）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall
from mini_harness.task_runner import TaskRunner


class GateLLM:
    """complete() 阻塞直到 gate 打开：用来稳定复现 running / queued。"""

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.gate.wait(timeout=10)
        return LLMResponse(text="done")


class LoopingLLM:
    """每步都调用一个只读工具：提供 step 边界，便于验证取消。"""

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        time.sleep(0.03)
        return LLMResponse(tool_calls=[ToolCall("c1", "ls", {"path": "."})])


class TaskRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-runner-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _config(self, max_steps: int = 6) -> Config:
        return Config(workspace=self.dir, arm="L", max_steps=max_steps)

    def _runner(self, **kwargs):
        runner = TaskRunner(self._config(), **kwargs)
        self.addCleanup(runner.shutdown)
        return runner

    def _wait_status(self, runner, task_id, statuses, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            handle = runner.get(task_id)
            if handle is not None and handle.status in statuses:
                return handle
            time.sleep(0.02)
        return runner.get(task_id)

    def test_two_running_one_queued_and_priority_order(self):
        gate = threading.Event()
        runner = self._runner(workers=2, llm_factory=lambda: GateLLM(gate))

        low = runner.submit("低优先级", priority=5)
        high = runner.submit("高优先级", priority=0)
        later = runner.submit("排队中", priority=9)

        deadline = time.time() + 5
        while time.time() < deadline:
            statuses = [handle.status for handle in runner.list()]
            if statuses.count("running") == 2:
                break
            time.sleep(0.02)

        running = [handle for handle in runner.list() if handle.status == "running"]
        self.assertEqual(len(running), 2, [handle.as_dict() for handle in runner.list()])
        self.assertIn(high.id, [handle.id for handle in running], "priority=0 必须先跑")
        self.assertEqual(runner.get(later.id).status, "queued")

        gate.set()
        for handle in (low, high, later):
            runner.wait(handle.id, timeout=10)
        self.assertEqual({handle.status for handle in runner.list()}, {"done"})

    def test_cancel_running_task(self):
        runner = self._runner(workers=1, llm_factory=LoopingLLM)
        handle = runner.submit("一直跑")
        self.assertIsNotNone(self._wait_status(runner, handle.id, {"running"}, timeout=5))
        self.assertTrue(runner.cancel(handle.id))

        done = self._wait_status(runner, handle.id, {"cancelled"}, timeout=5)
        self.assertEqual(done.status, "cancelled")
        self.assertLessEqual(time.time() - (done.finished_at or 0), 5)
        log = handle.state_dir / "session.jsonl"
        self.assertTrue(log.is_file())
        self.assertIn('"cancelled"', log.read_text(encoding="utf-8"))

    def test_cancel_queued_task_never_starts(self):
        gate = threading.Event()
        runner = self._runner(workers=1, llm_factory=lambda: GateLLM(gate))
        first = runner.submit("占住 worker")
        self.assertIsNotNone(self._wait_status(runner, first.id, {"running"}, timeout=5))
        queued = runner.submit("排在后面")
        self.assertEqual(runner.get(queued.id).status, "queued")

        self.assertTrue(runner.cancel(queued.id))
        self.assertEqual(runner.get(queued.id).status, "cancelled")
        self.assertIsNone(runner.get(queued.id).started_at, "排队任务不该被启动")
        gate.set()
        runner.wait(first.id, timeout=10)

    def test_state_dirs_are_isolated(self):
        runner = self._runner(workers=2, llm_factory=lambda: MockLLM([LLMResponse(text="ok")]))
        a = runner.submit("任务 A")
        b = runner.submit("任务 B")
        runner.wait(a.id, timeout=10)
        runner.wait(b.id, timeout=10)
        self.assertNotEqual(a.state_dir, b.state_dir)
        self.assertTrue((a.state_dir / "session.jsonl").is_file())
        self.assertTrue((b.state_dir / "session.jsonl").is_file())

    def test_shutdown_leaves_no_worker_threads(self):
        runner = TaskRunner(self._config(), workers=2)
        runner.submit("x")
        runner.shutdown()
        names = [thread.name for thread in threading.enumerate()]
        self.assertFalse([name for name in names if name.startswith("mh-task-")])

    def test_scheduler_log_records_lifecycle(self):
        runner = self._runner(workers=1, llm_factory=lambda: MockLLM([LLMResponse(text="ok")]))
        handle = runner.submit("记日志")
        runner.wait(handle.id, timeout=10)
        text = runner.scheduler_log.read_text(encoding="utf-8")
        for event in ("submit", "start", "finish"):
            self.assertIn(event, text)
        self.assertIn(handle.id, text)


class WriteSerializationTests(unittest.TestCase):
    def test_concurrent_writes_never_interleave(self):
        from mini_harness.approval import Approval, AutoApprove
        from mini_harness.log import LogStore
        from mini_harness.shell import detect_shell
        from mini_harness.tools import ToolCall, ToolPipeline, default_registry

        directory = Path(tempfile.mkdtemp(prefix="mh-write-"))
        self.addCleanup(lambda: shutil.rmtree(directory, ignore_errors=True))
        payload_a = "A" * 50_000
        payload_b = "B" * 50_000

        def worker(payload: str) -> None:
            log = LogStore(directory / f".mini-harness/{payload[0]}.jsonl")
            pipeline = ToolPipeline(
                default_registry(detect_shell()), Approval(log=log, answerers=[AutoApprove()]), directory
            )
            for _ in range(5):
                pipeline.execute_batch(
                    [ToolCall("c1", "write", {"path": "shared.txt", "content": payload})]
                )

        threads = [
            threading.Thread(target=worker, args=(payload_a,)),
            threading.Thread(target=worker, args=(payload_b,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        content = (directory / "shared.txt").read_text(encoding="utf-8")
        self.assertIn(content, {payload_a, payload_b}, "并发写不允许出现半截内容")


if __name__ == "__main__":
    unittest.main()
