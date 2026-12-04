"""卡 11（jobs 生命周期）· 卡 12（trace 查看器）· 卡 13（ask_user）的测试。"""

from __future__ import annotations

import contextlib
import io
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, MockLLM, ToolCall, build_agent
from mini_harness.cli import main as cli_main
from mini_harness.jobs import JobManager, pid_alive
from mini_harness.shell import detect_shell


class AskUserTests(unittest.TestCase):
    def setUp(self) -> None:
        # 子进程 cwd 指向这个目录，Windows 上会锁住它；清理失败不影响结论
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _agent(self, asker=None):
        config = Config(workspace=self.dir, arm="L", max_steps=3)
        return build_agent(config, llm=MockLLM([]), session_id="ask", asker=asker)

    def test_non_interactive_returns_unavailable(self):
        agent = self._agent(asker=None)
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "ask_user", {"question": "用哪个库？", "options": ["a", "b"]})]
        )[0]
        self.assertFalse(result.is_error)
        self.assertIn("unavailable", result.content)
        self.assertIn("best judgement", result.content)
        agent.close()

    def test_interactive_returns_answer(self):
        seen = {}

        def asker(question, options):
            seen["question"] = question
            seen["options"] = options
            return "a"

        agent = self._agent(asker=asker)
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "ask_user", {"question": "用哪个库？", "options": ["a", "b"]})]
        )[0]
        self.assertIn("user answered: a", result.content)
        self.assertEqual(seen["question"], "用哪个库？")
        self.assertEqual(seen["options"], ["a", "b"])
        agent.close()

    def test_asker_failure_degrades_to_unavailable(self):
        def asker(question, options):
            raise RuntimeError("no tty")

        agent = self._agent(asker=asker)
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "ask_user", {"question": "?"})]
        )[0]
        self.assertIn("unavailable", result.content)
        agent.close()


def _sleep_command(seconds: int = 30, marker: Path | None = None) -> str:
    shell = detect_shell()
    code = f"import time,pathlib; pathlib.Path(r'{marker}').write_text('ok', encoding='utf-8'); time.sleep({seconds})"
    if shell.name in {"powershell", "pwsh"}:
        return f'& "{sys.executable}" -c "{code}"'
    return f'"{sys.executable}" -c "{code}"'


def _wait_marker(marker: Path, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline and not marker.exists():
        time.sleep(0.05)
    return marker.exists()


def _wait_dead(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.1)
    return not pid_alive(pid)


class JobLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        # 卡 25：mkdtemp + 显式清理顺序，先 close 再删
        self.dir = Path(tempfile.mkdtemp(prefix="mh-lifecycle-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def test_close_kills_live_jobs(self):
        manager = JobManager(self.dir / "jobs")
        self.addCleanup(manager.close)
        marker = self.dir / "ready.txt"
        job = manager.start(detect_shell(), _sleep_command(30, marker), self.dir)
        self.assertTrue(pid_alive(job.pid))
        self.assertTrue(_wait_marker(marker), "子进程没在 10s 内启动")

        closed = manager.close()
        self.assertEqual(closed, 1)
        self.assertTrue(_wait_dead(job.pid), "close() 之后进程没在 10s 内消失")

    def test_agent_close_kills_jobs_and_releases_files(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([]), session_id="s-close")
        self.addCleanup(agent.close)
        manager = agent.services.jobs
        marker = self.dir / "ready.txt"
        job = manager.start(detect_shell(), _sleep_command(30, marker), self.dir)
        self.assertTrue(pid_alive(job.pid))
        self.assertTrue(_wait_marker(marker), "子进程没在 10s 内启动")

        agent.close()
        self.assertTrue(_wait_dead(job.pid), "close 之后进程没在 10s 内消失")
        deadline = time.time() + 15
        while time.time() < deadline and self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)
            time.sleep(0.2)
        self.assertFalse(self.dir.exists(), "close 之后 workspace 仍无法删除（没杀干净）")

    def test_close_is_idempotent(self):
        manager = JobManager(self.dir / "jobs")
        manager.close()
        manager.close()


class TraceViewTests(unittest.TestCase):
    def setUp(self) -> None:
        # 子进程 cwd 指向这个目录，Windows 上会锁住它；清理失败不影响结论
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _run_turn(self):
        script = [
            LLMResponse(tool_calls=[ToolCall("c1", "read", {"path": "a.py"})]),
            LLMResponse(text="done"),
        ]
        config = Config(workspace=self.dir, arm="L", max_steps=3)
        agent = build_agent(config, llm=MockLLM(script), session_id="trace-test")
        agent.run_turn("读一下")
        agent.close()

    def test_trace_last_renders_timeline(self):
        self._run_turn()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli_main(["--workspace", str(self.dir), "trace", "--last"])
        output = buffer.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn("turn", output)
        self.assertIn("step 1", output)
        self.assertIn("read", output)
        self.assertIn("llm", output)

    def test_trace_json_is_machine_readable(self):
        self._run_turn()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli_main(["--workspace", str(self.dir), "trace", "--last", "--json"])
        self.assertEqual(code, 0)
        lines = [line for line in buffer.getvalue().splitlines() if line.strip()]
        self.assertTrue(lines)
        self.assertIn('"kind": "step"', lines[0])

    def test_trace_without_files_exits_nonzero(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = cli_main(["--workspace", str(self.dir), "trace", "--last"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
