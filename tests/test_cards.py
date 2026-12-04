"""四张卡（shell/ls/glob · 流式与中断 · 审批持久化与 diff · 会话与成本）的测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, DenyAll, LLMResponse, LogStore, MockLLM, ToolCall, build_agent
from mini_harness.approval import (
    Approval,
    AutoApprove,
    CLIAnswerer,
    SettingsAnswerer,
    render_diff_preview,
)
from mini_harness.settings import Settings
from mini_harness.shell import Shell, detect_shell, shell_hint
from mini_harness.tools import ToolPipeline, default_registry


def make_pipeline(workspace: Path, answerer=None) -> ToolPipeline:
    log = LogStore(workspace / ".mini-harness" / "s.jsonl")
    approval = Approval(log=log, answerers=[answerer or AutoApprove()], policy="ask")
    return ToolPipeline(default_registry(detect_shell()), approval, workspace)


class ShellTests(unittest.TestCase):
    def test_detect_shell_returns_wrapped_argv(self):
        shell = detect_shell()
        self.assertIsInstance(shell, Shell)
        self.assertTrue(shell.argv)
        wrapped = shell.wrap("echo hi")
        if shell.name in {"pwsh", "powershell"}:
            # 卡 33：pwsh 追加退出码，别被 NativeCommandError 吞掉
            self.assertTrue(wrapped[-1].startswith("echo hi\n"))
            self.assertIn("exit $LASTEXITCODE", wrapped[-1])
        else:
            self.assertEqual(wrapped[-1], "echo hi")

    def test_cmd_hint_for_posix_command(self):
        hint = shell_hint(Shell("cmd", ["cmd.exe", "/c"]), "ls -la")
        self.assertIsNotNone(hint)
        self.assertIn("cmd.exe", hint)

    def test_powershell_hint_for_short_flags(self):
        hint = shell_hint(Shell("powershell", ["powershell", "-Command"]), "ls -la")
        self.assertIsNotNone(hint)
        self.assertIn("not valid", hint)

    def test_powershell_allows_plain_ls(self):
        self.assertIsNone(shell_hint(Shell("powershell", ["powershell", "-Command"]), "ls"))


class LsGlobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "src").mkdir()
        (self.dir / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        (self.dir / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
        (self.dir / "notes.txt").write_text("hi\n", encoding="utf-8")
        (self.dir / ".git").mkdir()
        (self.dir / ".git" / "HEAD").write_text("ref\n", encoding="utf-8")
        self.pipeline = make_pipeline(self.dir)

    def _run(self, name, arguments):
        return self.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_ls_tree_marks_dirs_and_sizes(self):
        result = self._run("ls", {})
        self.assertFalse(result.is_error, result.content)
        self.assertIn("src/", result.content)
        self.assertRegex(result.content, r"notes\.txt  \d+ B")

    def test_ls_ignores_git(self):
        result = self._run("ls", {})
        self.assertNotIn(".git", result.content)

    def test_ls_custom_ignore(self):
        result = self._run("ls", {"ignore": ["src"]})
        self.assertNotIn("src/", result.content)

    def test_glob_finds_python_files(self):
        result = self._run("glob", {"pattern": "**/*.py"})
        self.assertFalse(result.is_error, result.content)
        self.assertIn("src/a.py", result.content)
        self.assertIn("src/b.py", result.content)

    def test_glob_no_match_is_not_error(self):
        result = self._run("glob", {"pattern": "**/*.rs"})
        self.assertFalse(result.is_error)
        self.assertIn("no files match", result.content)

    def test_glob_rejects_escape(self):
        result = self._run("glob", {"pattern": "*", "path": "../"})
        self.assertTrue(result.is_error)
        self.assertIn("escapes workspace", result.content)


class SensitiveReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        for name in (".env", "id_rsa", "server.pem", "app.key", "normal.txt"):
            (self.dir / name).write_text("secret\n", encoding="utf-8")

    def _run(self, answerer, path):
        pipeline = make_pipeline(self.dir, answerer)
        return pipeline.execute_batch([ToolCall("c1", "read", {"path": path})])[0]

    def test_sensitive_paths_require_approval(self):
        for name in (".env", "id_rsa", "server.pem", "app.key"):
            result = self._run(DenyAll(), name)
            self.assertTrue(result.is_error, name)
            self.assertIn("not approved", result.content, name)

    def test_normal_file_needs_no_approval(self):
        result = self._run(DenyAll(), "normal.txt")
        self.assertFalse(result.is_error, result.content)

    def test_approved_sensitive_read_works(self):
        result = self._run(AutoApprove(), ".env")
        self.assertFalse(result.is_error, result.content)


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "settings.json"
        self.path.write_text(
            json.dumps(
                {
                    "allow": [{"tool": "bash", "match": "^python --version$"}],
                    "deny": [{"tool": "bash", "match": "^rm "}],
                }
            ),
            encoding="utf-8",
        )

    def test_deny_wins_over_allow(self):
        self.path.write_text(
            json.dumps(
                {
                    "allow": [{"tool": "bash", "match": "^rm"}],
                    "deny": [{"tool": "bash", "match": "^rm -rf"}],
                }
            ),
            encoding="utf-8",
        )
        settings = Settings.load(self.path)
        self.assertEqual(settings.decide("bash", "rm -rf /"), "deny")
        self.assertEqual(settings.decide("bash", "rm file"), "allow")

    def test_allow_skips_the_asker(self):
        def bomb(_request):
            raise AssertionError("命中 allow 后不该再问人")

        settings = Settings.load(self.path)
        approval = Approval(
            log=LogStore(Path(self._tmp.name) / "s.jsonl"),
            answerers=[SettingsAnswerer(settings), bomb],
        )
        self.assertEqual(approval.request("bash", "c1", {"command": "python --version"}), "allowed-once")

    def test_deny_is_logged_with_settings_origin(self):
        log = LogStore(Path(self._tmp.name) / "s2.jsonl")
        settings = Settings.load(self.path)
        approval = Approval(log=log, answerers=[SettingsAnswerer(settings), AutoApprove()])
        self.assertEqual(approval.request("bash", "c1", {"command": "rm -rf build"}), "rejected")
        decided = [e for e in log.read() if e.type == "approval_decided"]
        self.assertEqual(decided[-1].payload["decided_by"], "settings")

    def test_allow_exact_persists_across_reload(self):
        settings = Settings.load(self.path)
        settings.allow_exact("bash", "python -m unittest")
        reloaded = Settings.load(self.path)
        self.assertEqual(reloaded.decide("bash", "python -m unittest"), "allow")


class DiffPreviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_write_preview_is_truncated_at_40_lines(self):
        from mini_harness.approval import ApprovalRequest

        content = "\n".join(f"line {i}" for i in range(200)) + "\n"
        request = ApprovalRequest(
            request_id="a1", tool_name="write", call_id="c1", reason=None,
            arguments={"path": "big.txt", "content": content},
        )
        preview = render_diff_preview(self.dir, request)
        self.assertIsNotNone(preview)
        self.assertLessEqual(len(preview.splitlines()), 45)
        self.assertIn("more of", preview)

    def test_edit_preview_shows_both_sides(self):
        from mini_harness.approval import ApprovalRequest

        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        request = ApprovalRequest(
            request_id="a2", tool_name="edit", call_id="c1", reason=None,
            arguments={"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"},
        )
        preview = render_diff_preview(self.dir, request)
        self.assertIn("-x = 1", preview)
        self.assertIn("+x = 2", preview)

    def test_read_has_no_preview(self):
        from mini_harness.approval import ApprovalRequest

        request = ApprovalRequest(
            request_id="a3", tool_name="read", call_id="c1", reason=None,
            arguments={"path": "a.py"},
        )
        self.assertIsNone(render_diff_preview(self.dir, request))


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _agent(self, session_id):
        config = Config(workspace=self.dir, arm="L")
        return build_agent(config, llm=MockLLM([LLMResponse(text="ok")]), session_id=session_id)

    def test_sessions_are_isolated(self):
        first = self._agent("s-a")
        second = self._agent("s-b")
        first.run_turn("一")
        second.run_turn("二")
        first.run_turn("三")
        # 两个会话各自独立，不应出现 duplicate seq
        self.assertEqual(first.log.last_seq() > 0, True)
        self.assertEqual(second.log.last_seq() > 0, True)
        self.assertNotEqual(first.log.path, second.log.path)
        self.assertIn("sessions", str(first.log.path))

    def test_turn_result_carries_cost(self):
        agent = self._agent("s-cost")
        result = agent.run_turn("随便")
        self.assertGreater(result.prompt_tokens, 0)
        self.assertGreaterEqual(result.completion_tokens, 0)
        self.assertGreaterEqual(result.wall_ms, 0)


class InterruptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_interrupt_closes_turn_and_leaves_no_dangling(self):
        class Interrupting:
            def __init__(self):
                self.calls = 0

            def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
                self.calls += 1
                if self.calls == 1:
                    return LLMResponse(
                        tool_calls=[ToolCall("c1", "read", {"path": "AGENTS.md"})],
                        usage={"prompt_tokens": 10, "completion_tokens": 2},
                    )
                raise KeyboardInterrupt

        (self.dir / "AGENTS.md").write_text("x\n", encoding="utf-8")
        config = Config(workspace=self.dir, arm="L", max_steps=5)
        agent = build_agent(config, llm=Interrupting(), session_id="s-int")

        # 第二次调用抛 KeyboardInterrupt，模拟 Ctrl+C
        result = agent.run_turn("跑一个工具然后中断")
        self.assertEqual(result.reason, "aborted")

        events = [e.type for e in agent.log.read()]
        self.assertIn("turn_end", events)
        ends = [e for e in agent.log.read() if e.type == "turn_end"]
        self.assertEqual(ends[-1].payload["reason"], "aborted")

        # 重启后不应再触发修复
        reopened = LogStore(agent.log.path)
        self.assertEqual(reopened.repaired_calls, 0)


if __name__ == "__main__":
    unittest.main()
