"""P1：补三个测试缺口（对应三个"存活变异"）。

1. 压缩事件必须记录当轮 turn_id —— 否则按 turn 聚合的指标会把压缩算到别的轮上。
2. 防劫持检查必须在 tests/ 里也有一份 —— 只在 calibrate 里等于 CI 不跑。
3. `MemoryManager.doc_text_for_system` 必须真的被 loop 使用，并测"实际发出的 system"。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from eval import checks
from eval.runner import run_check
from mini_harness import (
    Config,
    LLMResponse,
    LogStore,
    MockLLM,
    ToolCall,
    build_agent,
)

DOC_MARKER = "约定文件来源"


class _ScriptedLLM:
    """按 purpose 分流；并记录每次请求，便于断言"实际发出的 system"。"""

    def __init__(self, main: list[LLMResponse], summaries: list[LLMResponse] | None = None):
        self.main = list(main)
        self.summaries = list(summaries or [LLMResponse(text="检查点：进行中")])
        self.requests: list[list[dict]] = []

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.requests.append(list(messages))
        if purpose == "compaction":
            response = self.summaries.pop(0) if self.summaries else LLMResponse(text="检查点")
        else:
            response = self.main.pop(0) if self.main else LLMResponse(text="done")
        if not response.usage:
            response.usage = {"prompt_tokens": 50, "completion_tokens": 10}
        return response


class CompactionTurnIdTests(unittest.TestCase):
    def test_compaction_records_current_turn_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "big.txt").write_text("x" * 40_000, encoding="utf-8")
            config = Config(
                workspace=workspace,
                arm="LC",
                context_window=4_000,
                output_reserve=400,
                headroom_tokens=500,
                max_steps=6,
            )
            script = [
                LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "big.txt"})])
                for i in range(3)
            ]
            script.append(LLMResponse(text="done"))
            agent = build_agent(config, llm=_ScriptedLLM(script))
            result = agent.run_turn("读大文件三次")

            starts = [e for e in agent.log.read() if e.type == "compaction_start"]
            self.assertTrue(starts, "这一轮没有触发压缩，测试前提不成立")
            for event in starts:
                self.assertEqual(event.payload["turn_id"], result.turn_id)


class HijackTests(unittest.TestCase):
    """与 eval.calibrate 的 [4] 同源，但放进 tests/ 保证 CI 跑得到。"""

    def test_workspace_ast_module_cannot_flip_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / "src").mkdir()
            (workspace / "src" / "m.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
            source = checks.resolve("annotations")
            baseline, _ = run_check(workspace, source)
            self.assertIs(baseline, False)

            (workspace / "ast.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
            hijacked, detail = run_check(workspace, source)
            self.assertIs(hijacked, False, f"判分被工作区的 ast.py 改写了：{detail}")


class SystemInjectionTests(unittest.TestCase):
    """测"实际发出的 system"，而不是内部方法返回值。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "AGENTS.md").write_text("- 测试命令是 make test-fast\n", encoding="utf-8")

    def _system_for(self, arm: str) -> str:
        llm = _ScriptedLLM([LLMResponse(text="ok")])
        config = Config(workspace=self.dir, arm=arm)
        agent = build_agent(config, llm=llm, state_dir=self.dir / f"state-{arm}")
        agent.run_turn("随便")
        return llm.requests[0][0]["content"]

    def test_persistent_arm_sends_doc_in_system(self):
        self.assertIn(DOC_MARKER, self._system_for("Dp"))

    def test_none_arm_sends_no_doc(self):
        self.assertNotIn(DOC_MARKER, self._system_for("L"))

    def test_volatile_arm_sends_doc_as_user_message_not_system(self):
        llm = _ScriptedLLM([LLMResponse(text="ok")])
        config = Config(workspace=self.dir, arm="Dv")
        agent = build_agent(config, llm=llm, state_dir=self.dir / "state-dv")
        agent.run_turn("随便")
        system = llm.requests[0][0]["content"]
        self.assertNotIn(DOC_MARKER, system)
        user_messages = [m for m in llm.requests[0] if m["role"] == "user"]
        self.assertIn(DOC_MARKER, str(user_messages[0]["content"]))


if __name__ == "__main__":
    unittest.main()
