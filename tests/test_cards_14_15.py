"""卡 14（jobs 存活判定与回收）· 卡 15（超时与预算）的测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.jobs import JobManager, pid_alive
from mini_harness.shell import detect_shell


def _sleep_command(seconds: int = 30) -> str:
    shell = detect_shell()
    code = f"import time; time.sleep({seconds})"
    if shell.name in {"powershell", "pwsh"}:
        return f'& "{sys.executable}" -c "{code}"'
    return f'"{sys.executable}" -c "{code}"'


class PidAliveTests(unittest.TestCase):
    """卡 14 的正控：存活判定必须既能判活也能判死。

    之前用 tasklist 反查，在受限机器上恒失败 → 所有 job 被判"已退出" →
    close() 跳过回收 → 子进程活着、cwd 钉住工作区、临时目录删不掉。
    """

    def test_own_pid_is_alive(self):
        self.assertTrue(pid_alive(os.getpid()))

    def test_waited_child_is_dead(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        pid = proc.pid
        proc.wait()
        self.assertFalse(pid_alive(pid))

    def test_invalid_pids_are_dead(self):
        self.assertFalse(pid_alive(0))
        self.assertFalse(pid_alive(-1))


class JobReclaimTests(unittest.TestCase):
    def test_status_uses_handle_not_pid_lookup(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            manager = JobManager(Path(tmp) / "jobs")
            job = manager.start(detect_shell(), _sleep_command(30), Path(tmp))
            self.assertEqual(job.status(), "running")
            manager.kill(job.id)
            self.assertTrue(job.status().startswith(("exited", "killed")))
            manager.close()

    def test_close_unblocks_tempdir_cleanup(self):
        """卡 14 的验收：close() 之后临时目录必须能被删掉（cwd 不再被钉住）。"""
        tmp = tempfile.TemporaryDirectory()
        workspace = Path(tmp.name)
        try:
            manager = JobManager(workspace / "jobs")
            job = manager.start(detect_shell(), _sleep_command(30), workspace)
            self.assertEqual(job.status(), "running")
            manager.close()
        finally:
            tmp.cleanup()  # 不抛 PermissionError 才算过

    def test_close_is_idempotent_after_kill(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            manager = JobManager(Path(tmp) / "jobs")
            job = manager.start(detect_shell(), _sleep_command(30), Path(tmp))
            manager.kill(job.id)
            self.assertEqual(manager.close(), 0)  # 已经结束，不算回收一只
            manager.close()


class ToolTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _agent(self, **config_kwargs):
        config = Config(workspace=self.dir, arm="L", **config_kwargs)
        return build_agent(config, llm=MockLLM([]), session_id="timeout")

    def test_bash_is_killed_at_tool_timeout(self):
        agent = self._agent(tool_timeout_s=1.0)
        started = time.perf_counter()
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "bash", {"command": _sleep_command(999)})]
        )[0]
        elapsed = time.perf_counter() - started
        self.assertTrue(result.is_error)
        self.assertIn("timed out", result.content)
        self.assertLess(elapsed, 6.0, "硬截止没生效")
        agent.close()

    def test_background_job_has_hard_deadline(self):
        agent = self._agent(tool_timeout_s=1.0)
        manager = agent.pipeline.context.extra["jobs"]
        job = manager.start(detect_shell(), _sleep_command(999), self.dir, timeout_s=0.5)
        deadline = time.time() + 5
        while time.time() < deadline and job.status() == "running":
            time.sleep(0.1)
        self.assertNotEqual(job.status(), "running", "硬截止没杀掉后台任务")
        agent.close()


class TurnBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def test_turn_timeout_closes_and_stays_derivable(self):
        class SlowLLM:
            def __init__(self):
                self.calls = 0

            def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
                self.calls += 1
                time.sleep(0.3)
                return LLMResponse(
                    tool_calls=[ToolCall(f"c{self.calls}", "read", {"path": "a.py"})],
                    usage={"prompt_tokens": 10, "completion_tokens": 2},
                )

        config = Config(workspace=self.dir, arm="L", max_steps=10, max_turn_seconds=0.5)
        agent = build_agent(config, llm=SlowLLM(), session_id="budget")
        result = agent.run_turn("一直读")
        self.assertEqual(result.reason, "timeout")

        ends = [e for e in agent.log.read() if e.type == "turn_end"]
        self.assertEqual(ends[-1].payload["reason"], "timeout")
        # 收尾之后历史仍然可派生（没有半截 tool_call）
        self.assertTrue(agent.log.derive_messages())
        self.assertEqual(agent.log.repaired_calls, 0)
        agent.close()

    def test_step_trace_records_turn_elapsed(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(
            config, llm=MockLLM([LLMResponse(text="ok")]), session_id="elapsed"
        )
        agent.run_turn("随便")
        steps = [r for r in agent.tracer.records if r.get("kind") == "step"]
        self.assertTrue(steps)
        self.assertIn("turn_elapsed_s", steps[0])
        self.assertGreaterEqual(steps[0]["turn_elapsed_s"], 0)
        agent.close()


if __name__ == "__main__":
    unittest.main()
