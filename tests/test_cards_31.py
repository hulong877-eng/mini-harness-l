"""卡 31（hooks）的测试。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-hooks-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _agent(self, hooks=None, mark: str | None = None):
        settings = self.dir / "settings.json"
        payload: dict = {"allow": [], "deny": []}
        if hooks:
            payload["hooks"] = hooks
        settings.write_text(json.dumps(payload), encoding="utf-8")
        config = Config(workspace=self.dir, arm="L", max_steps=2, settings_path=settings)
        llm = MockLLM([])
        agent = build_agent(config, llm=llm, session_id="hooks")
        self.addCleanup(agent.close)
        return agent

    def _py(self, code: str) -> str:
        return f'"{sys.executable}" -c "{code}"'

    def test_no_hooks_means_unchanged_behaviour(self):
        agent = self._agent()
        result = agent.pipeline.execute_batch([ToolCall("c1", "read", {"path": "a.py"})])[0]
        self.assertFalse(result.is_error)

    def test_pre_tool_nonzero_rejects(self):
        command = self._py("import sys; sys.exit(3)")
        agent = self._agent({"pre_tool": [command]})
        result = agent.pipeline.execute_batch([ToolCall("c1", "read", {"path": "a.py"})])[0]
        self.assertTrue(result.is_error)
        self.assertIn("rejected by hook", result.content)
        self.assertIn("exited 3", result.content)

    def test_pre_tool_zero_allows(self):
        command = self._py("import sys; sys.stdin.read(); sys.exit(0)")
        agent = self._agent({"pre_tool": [command]})
        result = agent.pipeline.execute_batch([ToolCall("c1", "read", {"path": "a.py"})])[0]
        self.assertFalse(result.is_error, result.content)

    def test_hook_receives_json_event(self):
        out = self.dir / "seen.json"
        command = self._py(
            f"import sys,json,pathlib; data=sys.stdin.read(); "
            f"pathlib.Path(r'{out}').write_text(data, encoding='utf-8'); sys.exit(0)"
        )
        agent = self._agent({"pre_tool": [command]})
        agent.pipeline.execute_batch([ToolCall("c1", "read", {"path": "a.py"})])
        event = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(event["event"], "pre_tool")
        self.assertEqual(event["tool"], "read")

    def test_hook_timeout_does_not_block(self):
        command = self._py("import time; time.sleep(30)")
        agent = self._agent({"pre_tool": [command]})
        started = time.perf_counter()
        result = agent.pipeline.execute_batch([ToolCall("c1", "read", {"path": "a.py"})])[0]
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 8.0, f"hook 超时把主流程拖住了：{elapsed:.1f}s")
        self.assertFalse(result.is_error, "超时应当放行并记 notice")

        notices = [e for e in agent.log.read() if e.type == "notice" and e.payload.get("kind") == "hook"]
        self.assertTrue(notices)
        self.assertIn("timed out", notices[-1].payload["text"])

    def test_session_end_runs_on_close(self):
        marker = self.dir / "ended.txt"
        command = self._py(
            f"import pathlib; pathlib.Path(r'{marker}').write_text('bye', encoding='utf-8')"
        )
        agent = self._agent({"session_end": [command]})
        agent.close()
        self.assertTrue(marker.is_file(), "session_end 没有执行")


if __name__ == "__main__":
    unittest.main()
