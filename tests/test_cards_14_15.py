"""卡 14（jobs 存活判定与回收）· 卡 15（超时与预算）· 卡 25（套件时长）的测试。

清理顺序固定：先 close()，再删目录。用 mkdtemp 而不是 TemporaryDirectory，
因为后者会在解释器退出时递归清理，把"没杀干净"掩盖成一次静默的 PermissionError。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.jobs import JobManager, pid_alive
from mini_harness.shell import detect_shell


def _sleep_command(seconds: int = 30, marker: Path | None = None) -> str:
    shell = detect_shell()
    code = f"import time; time.sleep({seconds})"
    if marker is not None:
        code = f"import pathlib; pathlib.Path(r'{marker}').write_text('ok', encoding='utf-8'); " + code
    if shell.name in {"powershell", "pwsh"}:
        return f'& "{sys.executable}" -c "{code}"'
    return f'"{sys.executable}" -c "{code}"'


def _wait_marker(marker: Path, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline and not marker.exists():
        time.sleep(0.05)
    return marker.exists()


class TimedCase(unittest.TestCase):
    """卡 25：整个类超 20s 直接判失败，避免"卡住但没报错"。"""

    BUDGET_S = 20.0

    def setUp(self) -> None:
        self._started = time.perf_counter()

    def tearDown(self) -> None:
        elapsed = time.perf_counter() - self._started
        if elapsed > self.BUDGET_S:
            self.fail(f"{self.id()} 耗时 {elapsed:.1f}s，超过 {self.BUDGET_S:.0f}s 预算")


class PidAliveTests(TimedCase):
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


class JobReclaimTests(TimedCase):
    def _workspace(self) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="mh-reclaim-"))
        self.addCleanup(lambda: shutil.rmtree(directory, ignore_errors=True))
        return directory

    def test_status_uses_handle_not_pid_lookup(self):
        workspace = self._workspace()
        manager = JobManager(workspace / "jobs")
        self.addCleanup(manager.close)
        job = manager.start(detect_shell(), _sleep_command(30), workspace)
        self.assertEqual(job.status(), "running")
        manager.kill(job.id)
        self.assertTrue(job.status().startswith(("exited", "killed")))

    def _wait_gone(self, path: Path, timeout: float = 15.0) -> bool:
        """等目录真的可以删掉。Windows 上句柄释放可能被扫描拖慢，给足时间。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not path.exists():
                return True
            shutil.rmtree(path, ignore_errors=True)
            if not path.exists():
                return True
            time.sleep(0.2)
        return not path.exists()

    def test_close_leaves_workspace_deletable(self):
        """卡 14/25 的验收：close() 之后 workspace 必须能被删掉。"""
        workspace = self._workspace()
        manager = JobManager(workspace / "jobs")
        marker = workspace / "ready.txt"
        job = manager.start(detect_shell(), _sleep_command(30, marker), workspace)
        self.assertEqual(job.status(), "running")
        self.assertTrue(_wait_marker(marker), "子进程没在 10s 内启动")
        manager.close()
        self.assertTrue(
            self._wait_gone(workspace),
            f"job {job.id} (pid={job.pid}) 没杀干净：close 之后 workspace 仍无法删除",
        )

    def test_close_is_idempotent_after_kill(self):
        workspace = self._workspace()
        manager = JobManager(workspace / "jobs")
        job = manager.start(detect_shell(), _sleep_command(30), workspace)
        manager.kill(job.id)
        self.assertEqual(manager.close(), 0)  # 已经结束，不算回收一只
        manager.close()


class ToolTimeoutTests(TimedCase):
    def setUp(self) -> None:
        super().setUp()
        self.dir = Path(tempfile.mkdtemp(prefix="mh-timeout-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _agent(self, **config_kwargs):
        config = Config(workspace=self.dir, arm="L", **config_kwargs)
        agent = build_agent(config, llm=MockLLM([]), session_id="timeout")
        self.addCleanup(agent.close)
        return agent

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

    def test_requested_timeout_cannot_exceed_ceiling(self):
        """模型传 timeout_ms=999000 也必须被 tool_timeout_s 压住。"""
        agent = self._agent(tool_timeout_s=1.0)
        started = time.perf_counter()
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "bash", {"command": _sleep_command(999), "timeout_ms": 999_000})]
        )[0]
        elapsed = time.perf_counter() - started
        self.assertTrue(result.is_error)
        self.assertLess(elapsed, 6.0, "参数绕过了配置上限")

    def test_returns_in_time_even_when_kill_is_disabled(self):
        """反证：_kill_tree 被禁时，硬截止仍然要在几秒内返回。

        这时子进程还活着、管道不 EOF；如果实现里还有 communicate()，
        这里就会挂死。所以它测的不是"杀得掉"，而是"等不到 EOF 也不卡"。
        """
        from unittest import mock

        killed: list = []

        def _noop_kill(proc):
            killed.append(proc)  # 什么都不做，让进程活着

        agent = self._agent(tool_timeout_s=1.0)
        started = time.perf_counter()
        with mock.patch("mini_harness.tools.providers.shell._kill_tree", _noop_kill):
            result = agent.pipeline.execute_batch(
                [ToolCall("c1", "bash", {"command": _sleep_command(30)})]
            )[0]
        elapsed = time.perf_counter() - started

        self.assertTrue(result.is_error)
        self.assertLess(elapsed, 6.0, f"kill 被禁时仍然卡了 {elapsed:.1f}s")

        # 收尾：我们自己是唯一还能杀掉它的人
        for proc in killed:
            try:
                if os.name == "posix":
                    os.killpg(os.getpgid(proc.pid), 9)
                else:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            except OSError:
                pass

    def test_background_job_has_hard_deadline(self):
        agent = self._agent(tool_timeout_s=1.0)
        manager = agent.services.jobs
        job = manager.start(detect_shell(), _sleep_command(999), self.dir, timeout_s=0.5)
        deadline = time.time() + 5
        while time.time() < deadline and job.status() == "running":
            time.sleep(0.1)
        self.assertNotEqual(job.status(), "running", "硬截止没杀掉后台任务")


class TurnBudgetTests(TimedCase):
    def setUp(self) -> None:
        super().setUp()
        self.dir = Path(tempfile.mkdtemp(prefix="mh-budget-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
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
        self.addCleanup(agent.close)
        result = agent.run_turn("一直读")
        self.assertEqual(result.reason, "timeout")

        ends = [e for e in agent.log.read() if e.type == "turn_end"]
        self.assertEqual(ends[-1].payload["reason"], "timeout")
        self.assertTrue(agent.log.derive_messages())
        self.assertEqual(agent.log.repaired_calls, 0)

    def test_step_trace_records_turn_elapsed(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([LLMResponse(text="ok")]), session_id="elapsed")
        self.addCleanup(agent.close)
        agent.run_turn("随便")
        steps = [r for r in agent.tracer.records if r.get("kind") == "step"]
        self.assertTrue(steps)
        self.assertIn("turn_elapsed_s", steps[0])
        self.assertGreaterEqual(steps[0]["turn_elapsed_s"], 0)
        # 卡 33：耗时字段不能再是 None
        self.assertIsNotNone(steps[0].get("ttft_ms"))
        self.assertIsNotNone(steps[0].get("llm_ms"))
        summaries = [r for r in agent.tracer.records if r.get("kind") == "summary"]
        self.assertTrue(summaries)
        self.assertIsNotNone(summaries[-1].get("wall_ms"))


if __name__ == "__main__":
    unittest.main()
