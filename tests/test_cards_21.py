"""卡 21（执行边界 / sandbox-lite）的测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.approval import Approval, AutoApprove
from mini_harness.boundary import check_command, clean_env
from mini_harness.log import LogStore
from mini_harness.settings import Settings
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolPipeline, default_registry


def make_settings(**kwargs) -> Settings:
    return Settings(deny=[], allow=[], **kwargs)


class PolicyDecisionTests(unittest.TestCase):
    def test_readonly_denies_mutating_commands(self):
        settings = make_settings(bash_policy="readonly")
        for command in ("rm -rf build", "git push origin main", "touch x"):
            self.assertEqual(settings.decide("bash", command), "deny", command)

    def test_readonly_allows_listing(self):
        settings = make_settings(bash_policy="readonly")
        for command in ("ls -la", "cat README.md", "git status"):
            self.assertEqual(settings.decide("bash", command), "allow", command)

    def test_workspace_denies_network(self):
        settings = make_settings(bash_policy="workspace")
        for command in ("curl http://example.com", "wget http://x", "ssh host"):
            self.assertEqual(settings.decide("bash", command), "deny", command)

    def test_workspace_denies_absolute_write(self):
        reason, why = check_command("echo x > /etc/passwd")
        self.assertIsNotNone(reason)
        self.assertEqual(why, "abs-write")

    def test_full_skips_builtin_lists(self):
        settings = make_settings(bash_policy="full")
        self.assertIsNone(settings.decide("bash", "git push origin main"))

    def test_explicit_deny_wins_even_in_full(self):
        settings = Settings(deny=[], allow=[], bash_policy="full", bash_deny=["git push*"])
        self.assertEqual(settings.decide("bash", "git push origin main"), "deny")

    def test_explicit_allow_pattern(self):
        settings = Settings(deny=[], allow=[], bash_policy="readonly", bash_allow=["make *"])
        self.assertEqual(settings.decide("bash", "make test"), "allow")


class EnvCleaningTests(unittest.TestCase):
    def test_secret_keys_are_stripped(self):
        cleaned = clean_env(
            {
                "PATH": "/usr/bin",
                "MINI_API_KEY": "sk-secret",
                "GITHUB_TOKEN": "ghp_x",
                "DB_PASSWORD": "pw",
                "HOME": "/root",
            }
        )
        self.assertEqual(set(cleaned), {"PATH", "HOME"})

    def test_bash_cannot_see_the_api_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            log = LogStore(directory / ".mini-harness" / "s.jsonl")
            pipeline = ToolPipeline(
                default_registry(detect_shell()), Approval(log=log, answerers=[AutoApprove()]), directory
            )
            os.environ["MINI_API_KEY"] = "sk-should-not-leak"
            try:
                result = pipeline.execute_batch(
                    [
                        ToolCall(
                            "c1",
                            "bash",
                            {
                                "command": 'python -c "import os; print(os.environ.get(\'MINI_API_KEY\', \'ABSENT\'))"'
                            },
                        )
                    ]
                )[0]
            finally:
                os.environ.pop("MINI_API_KEY", None)
            self.assertIn("ABSENT", result.content, result.content)
            self.assertNotIn("sk-should-not-leak", result.content)


class ApprovalIntegrationTests(unittest.TestCase):
    def test_denied_command_is_logged_as_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            settings_path = directory / "settings.json"
            settings_path.write_text(
                json.dumps({"bash_policy": "readonly", "allow": [], "deny": []}), encoding="utf-8"
            )
            config = Config(workspace=directory, arm="L", settings_path=settings_path, max_steps=2)
            agent = build_agent(config, llm=MockLLM([]), session_id="boundary")
            result = agent.pipeline.execute_batch(
                [ToolCall("c1", "bash", {"command": "rm -rf build"})]
            )[0]
            self.assertTrue(result.is_error)
            decided = [e for e in agent.log.read() if e.type == "approval_decided"]
            self.assertTrue(decided)
            self.assertEqual(decided[-1].payload["outcome"], "rejected")
            self.assertEqual(decided[-1].payload["decided_by"], "settings")
            agent.close()


if __name__ == "__main__":
    unittest.main()
