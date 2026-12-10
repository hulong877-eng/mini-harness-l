"""评审意见（mini-harness-评审意见.md）的回归测试。

每条对应一个具体编号。没有测试的修复不算修。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mini_harness import (
    AutoApprove,
    Compactor,
    Config,
    LLMResponse,
    LogStore,
    MockLLM,
    RepeatGuard,
    ToolCall,
    ToolPipeline,
    build_agent,
    default_registry,
    estimate_text_tokens,
)
from mini_harness.approval import Approval
from mini_harness.compaction import truncate_to_tokens
from mini_harness.log import MISSING_RESULT_TEXT
from mini_harness.runtime import LLMError, LLMFinalError


class ScriptedLLM:
    """把主循环调用和压缩调用分开应答。

    压缩请求带固定的压缩指令，按内容识别即可——否则一次压缩会吃掉主循环的脚本。
    """

    def __init__(self, main: list[LLMResponse], summaries: list[LLMResponse] | None = None):
        self.main = list(main)
        self.summaries = list(summaries or [LLMResponse(text="检查点：任务进行中")])
        self.max_tokens_seen: list[int | None] = []
        self.calls = 0

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.calls += 1
        self.max_tokens_seen.append(max_tokens)
        if purpose == "compaction":
            response = self.summaries.pop(0) if self.summaries else LLMResponse(text="检查点")
        else:
            response = self.main.pop(0) if self.main else LLMResponse(text="done")
        if not response.usage:
            # 真实 API 一定返回 usage；脚本也必须给，否则测不到计量链路。
            response.usage = {"prompt_tokens": 50, "completion_tokens": 10}
        return response


class RecoveryTests(unittest.TestCase):
    """死穴 2：崩溃后会话必须可恢复。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.path = self.dir / "s.jsonl"

    def _crash_mid_batch(self) -> None:
        log = LogStore(self.path)
        log.append("turn_start", {"turn_id": "t1", "input_source": "user"})
        log.append("user_message", {"text": "跑两个工具", "source": "user"})
        log.append(
            "assistant_message",
            {
                "text": "",
                "tool_calls": [
                    {"call_id": "c1", "name": "read", "arguments": {}},
                    {"call_id": "c2", "name": "bash", "arguments": {}},
                ],
            },
        )
        log.append(
            "tool_result", {"call_id": "c1", "name": "read", "content": "ok", "is_error": False}
        )
        # 进程在这里被杀：c2 的结果没落盘

    def test_reopen_repairs_missing_result(self):
        self._crash_mid_batch()
        reopened = LogStore(self.path)  # 之前这里直接 UnpairedToolCallError
        self.assertEqual(reopened.repaired_calls, 1)
        messages = reopened.derive_messages()
        self.assertTrue(messages)
        tool_messages = [m for m in messages if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 2)
        recovered = [m for m in tool_messages if m["tool_call_id"] == "c2"][0]
        self.assertEqual(recovered["content"], MISSING_RESULT_TEXT)

    def test_repair_is_idempotent(self):
        self._crash_mid_batch()
        first = LogStore(self.path)
        self.assertEqual(first.repaired_calls, 1)
        second = LogStore(self.path)
        self.assertEqual(second.repaired_calls, 0)
        self.assertEqual(len(second.read()), len(first.read()))

    def test_repair_preserves_append_only(self):
        self._crash_mid_batch()
        before = len(LogStore(self.path).read())
        LogStore(self.path)
        after = LogStore(self.path).read()
        # 修复只追加，不改写历史：原事件 seq 与内容不变
        self.assertEqual([e.seq for e in after[:before]], list(range(1, before + 1)))


class PruneTests(unittest.TestCase):
    """B3 幂等 / B4 按 token 剪。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log = LogStore(self.dir / "s.jsonl")

    def _config(self) -> Config:
        return Config(
            workspace=self.dir,
            arm="LC",
            context_window=2_000,
            output_reserve=200,
            headroom_tokens=200,
        )

    def _seed(self, pairs: int = 3, chars: int = 20_000) -> None:
        self.log.append("user_message", {"text": "任务", "source": "user"})
        for index in range(pairs):
            call_id = f"c{index}"
            self.log.append(
                "assistant_message",
                {
                    "text": "",
                    "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {}}],
                },
            )
            self.log.append(
                "tool_result",
                {
                    "call_id": call_id,
                    "name": "read",
                    "content": "x" * chars,
                    "is_error": False,
                },
            )

    def test_prune_is_idempotent(self):
        self._seed(pairs=3)
        compactor = Compactor(self._config(), self.log, MockLLM([]))
        first = compactor._prune()
        events_after_first = len(self.log.read())
        second = compactor._prune()
        third = compactor._prune()
        self.assertEqual(first, 3)
        self.assertEqual(second, 0)
        self.assertEqual(third, 0)
        # 关键：后续轮次不再追加替换事件（之前每轮 +3）
        self.assertEqual(len(self.log.read()), events_after_first)

    def test_prune_respects_token_budget_for_cjk(self):
        # B4：9000 个汉字 ≈ 6000 token；预算 2000，之前剪完还剩 5315
        content = "甲" * 9_000
        truncated, changed = truncate_to_tokens(content, 2_000)
        self.assertTrue(changed)
        self.assertLessEqual(estimate_text_tokens(truncated), 2_100)

    def test_prune_replaces_in_place(self):
        self._seed(pairs=1)
        compactor = Compactor(self._config(), self.log, MockLLM([]))
        compactor._prune()
        messages = self.log.derive_messages()
        tool = [m for m in messages if m["role"] == "tool"][0]
        self.assertLess(len(tool["content"]), 20_000)
        self.assertIn("pruned", tool["content"])


class MeteringTests(unittest.TestCase):
    """B1 compactions / B2 压缩开销 / B9 max_tokens。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "big.txt").write_text("x" * 40_000, encoding="utf-8")

    def _config(self) -> Config:
        # 阈值 3100：剪枝后 3 个工具结果各 2000 token 仍超阈值，才会真的触发摘要。
        return Config(
            workspace=self.dir,
            arm="DpC",
            context_window=4_000,
            output_reserve=400,
            headroom_tokens=500,
            max_steps=6,
        )

    def _summary_records(self, agent) -> list[dict]:
        return [
            record
            for record in agent.tracer.records
            if record.get("kind") == "summary"
        ]

    def test_compactions_are_counted(self):
        script = [LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "big.txt"})]) for i in range(3)]
        script.append(LLMResponse(text="done"))
        agent = build_agent(self._config(), llm=ScriptedLLM(script))
        result = agent.run_turn("读大文件三次")
        summary = self._summary_records(agent)[-1]
        self.assertGreaterEqual(summary["compactions"], 1)
        self.assertEqual(summary["compactions"], result.compactions)

    def test_compaction_usage_is_recorded(self):
        script = [LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "big.txt"})]) for i in range(3)]
        script.append(LLMResponse(text="done"))
        agent = build_agent(self._config(), llm=ScriptedLLM(script))
        agent.run_turn("读大文件三次")
        summaries = [e for e in agent.log.read() if e.type == "compaction_summary"]
        self.assertTrue(summaries)
        self.assertIn("usage", summaries[0].payload)
        self.assertGreater(summaries[0].payload["usage"].get("prompt_tokens", 0), 0)

    def test_compaction_cost_split_from_main_loop(self):
        script = [LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "big.txt"})]) for i in range(3)]
        script.append(LLMResponse(text="done"))
        agent = build_agent(self._config(), llm=ScriptedLLM(script))
        agent.run_turn("读大文件三次")
        summary = self._summary_records(agent)[-1]
        self.assertGreater(summary["compaction_prompt_tokens"], 0)
        self.assertGreater(summary["prompt_tokens"], 0)

    def test_max_output_tokens_is_sent(self):
        llm = ScriptedLLM([LLMResponse(text="ok")])
        config = Config(workspace=self.dir, arm="L", max_output_tokens=1234)
        agent = build_agent(config, llm=llm)
        agent.run_turn("随便")
        self.assertEqual(llm.max_tokens_seen[0], 1234)

    def test_summary_uses_summary_max_tokens(self):
        script = [LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "big.txt"})]) for i in range(3)]
        script.append(LLMResponse(text="done"))
        config = Config(
            workspace=self.dir,
            arm="LC",
            context_window=4_000,
            output_reserve=400,
            headroom_tokens=500,
            summary_max_tokens=777,
            max_steps=6,
        )
        llm = ScriptedLLM(script)
        agent = build_agent(config, llm=llm)
        agent.run_turn("读大文件三次")
        self.assertIn(777, llm.max_tokens_seen)


class RetryTests(unittest.TestCase):
    """B6 重试分类。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_deterministic_failure_is_not_retried(self):
        class Failing:
            def __init__(self):
                self.calls = 0

            def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
                del purpose
                self.calls += 1
                raise LLMFinalError("HTTP 400: bad request", status=400)

        llm = Failing()
        config = Config(workspace=self.dir, arm="L", max_retries=3, retry_backoff_s=(0,))
        agent = build_agent(config, llm=llm)
        result = agent.run_turn("随便")
        self.assertEqual(result.reason, "error")
        self.assertEqual(llm.calls, 1)

    def test_retryable_failure_is_retried(self):
        class Flaky:
            def __init__(self):
                self.calls = 0

            def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
                del purpose
                self.calls += 1
                if self.calls < 3:
                    raise LLMError("HTTP 429: slow down", status=429)
                return LLMResponse(text="ok")

        llm = Flaky()
        config = Config(workspace=self.dir, arm="L", max_retries=3, retry_backoff_s=(0,))
        agent = build_agent(config, llm=llm)
        result = agent.run_turn("随便")
        self.assertEqual(result.reason, "completed")
        self.assertEqual(llm.calls, 3)


class ConfigTests(unittest.TestCase):
    """B7 预算校验。"""

    def test_negative_budget_always_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                Config(
                    workspace=Path(tmp),
                    context_window=500_000,
                    headroom_tokens=900_000,
                )

    def test_headroom_default_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 小窗口仍是 W//2（低于 32k 封顶时按比例）
            small = Config(workspace=Path(tmp), context_window=40_000)
            self.assertEqual(small.headroom_tokens, 20_000)
            # 大窗口封顶 32k，不再吃掉一半（1M 窗口下 W//2 会浪费半窗）
            big = Config(workspace=Path(tmp), context_window=100_000)
            self.assertEqual(big.headroom_tokens, 32_000)
            self.assertEqual(big.threshold_tokens, 60_000)  # min(80_000, 100_000-8_000-32_000)

    def test_legacy_arm_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(Config(workspace=Path(tmp), arm="DC").arm, "DpC")
            self.assertEqual(Config(workspace=Path(tmp), arm="D").arm, "Dp")


class AssemblyTests(unittest.TestCase):
    """B10：测"组装"，不只测"单元"。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "AGENTS.md").write_text("- 测试命令是 make test-fast\n", encoding="utf-8")

    def test_wiring_matches_design(self):
        config = Config(workspace=self.dir, arm="DpC")
        agent = build_agent(config, llm=MockLLM([LLMResponse(text="ok")]))
        # 只豁免轮询类工具：bash 重复必须能被熔断（实测 148 次撑到 14M token）
        self.assertEqual(set(agent.guard.restart_after), {"job_output", "job_list", "job_wait"})
        self.assertNotIn("bash", agent.guard.restart_after)
        self.assertEqual(agent.config.doc_mode, "persistent")
        self.assertIn(config.run_id, str(agent.tracer.path))
        self.assertEqual(agent.approval.policy, "ask")
        self.assertIs(agent.compactor.config, config)
        self.assertEqual(agent.memory.doc_mode, "persistent")

    def test_six_arms_resolve_to_expected_modes(self):
        expected = {
            "L": ("none", False),
            "LC": ("none", True),
            "Dv": ("volatile", False),
            "Dp": ("persistent", False),
            "DvC": ("volatile", True),
            "DpC": ("persistent", True),
        }
        for arm, (doc_mode, compaction) in expected.items():
            config = Config(workspace=self.dir, arm=arm)
            self.assertEqual(config.doc_mode, doc_mode, arm)
            self.assertEqual(config.compaction_enabled, compaction, arm)

    def test_turn_ids_unique_across_processes(self):
        first = build_agent(Config(workspace=self.dir, arm="L"), llm=MockLLM([LLMResponse(text="a")]))
        second = build_agent(Config(workspace=self.dir, arm="L"), llm=MockLLM([LLMResponse(text="b")]))
        self.assertNotEqual(
            first.run_turn("一").turn_id.split("-t")[0],
            second.run_turn("二").turn_id.split("-t")[0],
        )

    def test_request_ids_do_not_collide_after_restart(self):
        log = LogStore(self.dir / "appr.jsonl")
        first = Approval(log=log, answerers=[AutoApprove()])
        first.request("bash", "c1")
        second = Approval(log=log, answerers=[AutoApprove()])
        outcome = second.request("bash", "c2")
        self.assertEqual(outcome, "allowed-once")
        ids = [e.payload["request_id"] for e in log.read() if e.type == "approval_asked"]
        self.assertEqual(len(set(ids)), len(ids))


class EolTests(unittest.TestCase):
    """死穴 3：Windows 上 edit/write 不得改写换行符。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        log = LogStore(self.dir / ".mini-harness" / "s.jsonl")
        approval = Approval(log=log, answerers=[AutoApprove()])
        self.pipeline = ToolPipeline(default_registry(), approval, self.dir)

    def _run(self, name, arguments):
        return self.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_edit_preserves_lf(self):
        path = self.dir / "a.py"
        path.write_bytes(b"x = 1\ny = 2\n")
        self._run("read", {"path": "a.py"})
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 9"})
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(path.read_bytes(), b"x = 9\ny = 2\n")

    def test_edit_preserves_crlf(self):
        path = self.dir / "b.py"
        path.write_bytes(b"x = 1\r\ny = 2\r\n")
        self._run("read", {"path": "b.py"})
        result = self._run("edit", {"path": "b.py", "old_string": "x = 1", "new_string": "x = 9"})
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(path.read_bytes(), b"x = 9\r\ny = 2\r\n")

    def test_write_does_not_translate_newlines(self):
        result = self._run("write", {"path": "c.txt", "content": "a\nb\n"})
        self.assertFalse(result.is_error, result.content)
        self.assertEqual((self.dir / "c.txt").read_bytes(), b"a\nb\n")

    def test_edit_keeps_bom(self):
        path = self.dir / "d.py"
        path.write_bytes(b"\xef\xbb\xbfx = 1\ny = 2\n")
        self._run("read", {"path": "d.py"})
        result = self._run("edit", {"path": "d.py", "old_string": "x = 1", "new_string": "x = 9"})
        self.assertFalse(result.is_error, result.content)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))


class GuardWindowTests(unittest.TestCase):
    """B11：交替循环 A→B→A→B 也要被抓到。"""

    def test_alternating_loop_is_detected(self):
        guard = RepeatGuard()
        reminders = []
        for index in range(20):
            path = {"path": "a.py" if index % 2 == 0 else "b.py"}
            reminders.append(guard.observe("agent", "read", path, False))
        fired = [r for r in reminders if r]
        self.assertTrue(fired, "交替循环一次都没提醒")

    def test_consecutive_still_works(self):
        guard = RepeatGuard()
        guard.observe("a", "read", {"p": 1}, False)
        guard.observe("a", "read", {"p": 1}, False)
        reminder = guard.observe("a", "read", {"p": 1}, False)
        self.assertIn("重复调用", reminder or "")

    def test_bash_success_resets_chain(self):
        guard = RepeatGuard(restart_after=("bash",))
        guard.observe("a", "read", {"p": 1}, False)
        guard.observe("a", "read", {"p": 1}, False)
        guard.observe("a", "bash", {"command": "ls"}, False)
        self.assertIsNone(guard.observe("a", "read", {"p": 1}, False))


class DocModeTests(unittest.TestCase):
    """§3.2：约定内容在三种模式下分别落到哪里。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "AGENTS.md").write_text("MARKER 约定内容\n", encoding="utf-8")

    def _system_for(self, arm: str, script):
        config = Config(workspace=self.dir, arm=arm)
        llm = MockLLM(script)
        agent = build_agent(config, llm=llm)
        agent.run_turn("随便")
        return agent, llm

    def test_persistent_puts_doc_in_system(self):
        _, llm = self._system_for("Dp", [LLMResponse(text="ok")])
        self.assertIn("MARKER", llm.calls[0][0]["content"])

    def test_volatile_puts_doc_in_first_user_message(self):
        agent, llm = self._system_for("Dv", [LLMResponse(text="ok")])
        self.assertNotIn("MARKER", llm.calls[0][0]["content"])
        user_messages = [m for m in llm.calls[0] if m["role"] == "user"]
        self.assertIn("MARKER", user_messages[0]["content"])
        # 它是日志里的事实，因此可被压缩遮蔽
        doc_events = [
            e for e in agent.log.read()
            if e.type == "user_message" and e.payload.get("source") == "doc"
        ]
        self.assertEqual(len(doc_events), 1)

    def test_none_has_no_doc_anywhere(self):
        _, llm = self._system_for("L", [LLMResponse(text="ok")])
        joined = " ".join(str(m.get("content")) for m in llm.calls[0])
        self.assertNotIn("MARKER", joined)


if __name__ == "__main__":
    unittest.main()
