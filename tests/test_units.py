"""M3 / M6 / M7 / M5 的行为测试（对应详细设计 M3.4、M6.6、M7.3、M5.5）。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from mini_harness import (
    AutoApprove,
    Compactor,
    Config,
    DocStore,
    LLMResponse,
    LogStore,
    MemoryManager,
    MockLLM,
    RepeatGuard,
    ToolCall,
    ToolPipeline,
    default_registry,
)
from mini_harness.shell import detect_shell
from mini_harness.approval import Approval


def make_pipeline(workspace: Path, answerer=None, policy: str = "ask") -> ToolPipeline:
    log = LogStore(workspace / ".mini-harness" / "s.jsonl")
    approval = Approval(log=log, answerers=[answerer or AutoApprove()], policy=policy)
    return ToolPipeline(default_registry(detect_shell()), approval, workspace)


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.pipeline = make_pipeline(self.dir)

    def _run(self, name: str, arguments: dict):
        return self.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_read_missing_file_reports_siblings(self):
        (self.dir / "a.py").write_text("x", encoding="utf-8")
        result = self._run("read", {"path": "nope.py"})
        self.assertTrue(result.is_error)
        self.assertIn("siblings", result.content)

    def test_read_binary_refused(self):
        (self.dir / "blob.bin").write_bytes(b"\x00\x01\x02binary")
        result = self._run("read", {"path": "blob.bin"})
        self.assertTrue(result.is_error)
        self.assertIn("binary", result.content)

    def test_write_then_read_roundtrip(self):
        written = self._run("write", {"path": "sub/x.txt", "content": "hello\nworld"})
        self.assertFalse(written.is_error)
        self.assertTrue((self.dir / "sub" / "x.txt").exists())
        read = self._run("read", {"path": "sub/x.txt"})
        self.assertFalse(read.is_error)
        self.assertIn("hello", read.content)

    def test_path_escape_rejected(self):
        result = self._run("write", {"path": "../escape.txt", "content": "x"})
        self.assertTrue(result.is_error)
        self.assertIn("escapes workspace", result.content)
        self.assertFalse((self.dir.parent / "escape.txt").exists())

    def test_edit_zero_match(self):
        (self.dir / "a.py").write_text("print(1)\n", encoding="utf-8")
        self._run("read", {"path": "a.py"})
        result = self._run("edit", {"path": "a.py", "old_string": "print(9)", "new_string": "print(2)"})
        self.assertTrue(result.is_error)
        self.assertIn("not found", result.content)

    def test_edit_multiple_matches_requires_replace_all(self):
        (self.dir / "a.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
        self._run("read", {"path": "a.py"})
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"})
        self.assertTrue(result.is_error)
        self.assertIn("2 times", result.content)

    def test_edit_identical_strings_rejected(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        self._run("read", {"path": "a.py"})
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 1"})
        self.assertTrue(result.is_error)

    def test_edit_success(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        self._run("read", {"path": "a.py"})
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"})
        self.assertFalse(result.is_error)
        self.assertEqual((self.dir / "a.py").read_text(encoding="utf-8"), "x = 2\n")

    def test_grep_invalid_regex(self):
        result = self._run("grep", {"pattern": "(["})
        self.assertTrue(result.is_error)
        self.assertIn("invalid regex", result.content)

    def test_grep_no_match_is_not_an_error(self):
        # 评审 B5：没匹配是成功的信息，不是错误。
        (self.dir / "a.py").write_text("hello\n", encoding="utf-8")
        result = self._run("grep", {"pattern": "zzz"})
        self.assertFalse(result.is_error)
        self.assertIn("no matches", result.content)

    def test_grep_finds_and_formats(self):
        (self.dir / "a.py").write_text("alpha\nneedle here\n", encoding="utf-8")
        result = self._run("grep", {"pattern": "needle", "include": "*.py"})
        self.assertFalse(result.is_error)
        self.assertIn("a.py:2:", result.content)

    def test_bash_nonzero_exit_is_error(self):
        result = self._run("bash", {"command": "exit 3"})
        self.assertTrue(result.is_error)
        self.assertIn("exit code 3", result.content)

    def test_bash_stderr_merge_keeps_exit_code(self):
        """卡 33：stderr 合并进 stdout 时，退出码不能被 NativeCommandError 吞成 1。"""
        code = "import sys; print('err', file=sys.stderr); sys.exit(3)"
        shell = detect_shell()
        if shell.name in {"pwsh", "powershell"}:
            command = f'& "{sys.executable}" -c "{code}" *>&1 | Out-String'
        else:
            command = f'"{sys.executable}" -c "{code}" 2>&1'
        result = self._run("bash", {"command": command})
        self.assertTrue(result.is_error)
        self.assertIn("exit code 3", result.content)

    def test_bash_success(self):
        result = self._run("bash", {"command": "echo hello"})
        self.assertFalse(result.is_error)
        self.assertIn("hello", result.content)

    def test_large_output_truncated(self):
        (self.dir / "big.txt").write_text("z" * 100_000, encoding="utf-8")
        result = self._run("read", {"path": "big.txt", "limit": 5000})
        self.assertFalse(result.is_error)
        self.assertTrue(result.truncated)
        self.assertIn("truncated", result.content)

    def test_batch_keeps_alignment_with_denials(self):
        pipeline = make_pipeline(self.dir, answerer=None, policy="never")
        results = pipeline.execute_batch(
            [
                ToolCall("c1", "read", {"path": "none"}),
                ToolCall("c2", "write", {"path": "x.txt", "content": "x"}),
            ]
        )
        self.assertEqual([r.call_id for r in results], ["c1", "c2"])
        self.assertTrue(all(r.is_error for r in results))


class CompactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log = LogStore(self.dir / "s.jsonl")

    def _config(self, threshold_window: int, arm: str = "LC") -> Config:
        return Config(
            workspace=self.dir,
            arm=arm,
            context_window=threshold_window,
            output_reserve=threshold_window // 10,
            headroom_tokens=threshold_window // 10,
            max_steps=2,
        )

    def _seed(self, pairs: int, chars: int = 20_000) -> None:
        self.log.append("user_message", {"text": "任务", "source": "user"})
        for index in range(pairs):
            call_id = f"c{index}"
            self.log.append(
                "assistant_message",
                {
                    "text": "",
                    "tool_calls": [{"call_id": call_id, "name": "read", "arguments": {"i": index}}],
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

    def test_under_threshold_writes_nothing(self):
        self.log.append("user_message", {"text": "hi", "source": "user"})
        compactor = Compactor(self._config(5000), self.log, MockLLM([]))
        self.assertIsNone(compactor.compact_if_needed())
        kinds = [event.type for event in self.log.read()]
        self.assertNotIn("compaction_start", kinds)
        self.assertNotIn("compaction_summary", kinds)

    def test_prune_alone_is_enough(self):
        self._seed(pairs=2)
        compactor = Compactor(self._config(6250), self.log, MockLLM([]))
        result = compactor.compact_if_needed()
        self.assertIsNotNone(result)
        self.assertEqual(result["pruned"], 2)
        self.assertFalse(result["summarized"])
        self.assertLessEqual(result["tokens_after"], result["tokens_before"])
        kinds = [event.type for event in self.log.read()]
        self.assertNotIn("compaction_summary", kinds)

    def test_summarize_creates_checkpoint_at_anchor(self):
        self._seed(pairs=5)
        llm = MockLLM([LLMResponse(text="摘要内容")])
        compactor = Compactor(self._config(5000), self.log, llm)
        result = compactor.compact_if_needed()
        self.assertIsNotNone(result)
        self.assertTrue(result["summarized"])
        # M10 变异（摘要调用伪装成主调用）必须被杀：摘要请求要能单独识别
        self.assertIn("compaction", llm.purposes)

        events = self.log.read()
        kinds = [event.type for event in events]
        self.assertIn("compaction_start", kinds)
        self.assertIn("compaction_summary", kinds)
        self.assertIn("compaction_end", kinds)
        end = [event for event in events if event.type == "compaction_end"][-1]
        self.assertIsNone(end.payload["error"])

        messages = self.log.derive_messages()
        joined = "\n".join(str(message.get("content")) for message in messages)
        self.assertIn("<compacted-summary>", joined)
        self.assertIn("摘要内容", joined)
        # 被遮蔽的历史不再出现在模型可见面
        self.assertNotIn("任务", joined.split("<compacted-summary>")[0])
        self.assertEqual(compactor.orphan_starts(), [])

    def test_no_second_compaction_without_fresh_baseline(self):
        """压缩改写 surface 后，旧 baseline 必须失效（两次 API 之间最多压一次）。"""
        self._seed(pairs=5)
        compactor = Compactor(
            self._config(5000), self.log, MockLLM([LLMResponse(text="摘要内容")])
        )
        first = compactor.compact_if_needed("pressure", baseline=9000)
        self.assertTrue(first and first.get("summarized"), first)
        second = compactor.compact_if_needed("pressure", baseline=0)
        self.assertIsNone(second, "baseline 归零后不应再压一次")

    def test_baseline_triggers_even_when_estimate_is_low(self):
        """卡 38：surface 估算远低于真实请求时，用上次 API prompt_tokens 作为基线。"""
        self._seed(pairs=1, chars=200)
        compactor = Compactor(
            self._config(5000), self.log, MockLLM([LLMResponse(text="摘要")])
        )
        # surface 很小，但上一次真实请求 9000 > 阈值 5000 -> 必须进入压缩路径
        result = compactor.compact_if_needed("pressure", baseline=9000)
        self.assertIsNotNone(result, "baseline 超过阈值时应当触发")

    def test_shrink_failure_rolls_back(self):
        self._seed(pairs=5)
        huge = "长" * 400_000  # 摘要比被替换范围还大
        compactor = Compactor(self._config(5000), self.log, MockLLM([LLMResponse(text=huge)]))
        result = compactor.compact_if_needed()
        self.assertIsNotNone(result)
        self.assertFalse(result["summarized"])
        self.assertTrue(result.get("shrink_failed", False))

        events = self.log.read()
        self.assertNotIn("compaction_summary", [event.type for event in events])
        end = [event for event in events if event.type == "compaction_end"][-1]
        self.assertEqual(end.payload["error"], "shrink_failed")
        joined = "\n".join(str(m.get("content")) for m in self.log.derive_messages())
        self.assertNotIn("<compacted-summary>", joined)
        self.assertEqual(compactor.orphan_starts(), [])

    def test_llm_error_releases_lock(self):
        self._seed(pairs=5)

        class Boom:
            def complete(self, messages, tools=None):
                raise RuntimeError("network down")

        compactor = Compactor(self._config(5000), self.log, Boom())
        result = compactor.compact_if_needed()
        self.assertIsNotNone(result)
        self.assertFalse(result["summarized"])
        self.assertEqual(compactor.orphan_starts(), [])

    def test_orphan_start_detected(self):
        self.log.append("compaction_start", {"turn_id": None})
        compactor = Compactor(self._config(5000), self.log, MockLLM([]))
        self.assertEqual(len(compactor.orphan_starts()), 1)

    def test_disabled_arm_never_compacts(self):
        self._seed(pairs=5)
        compactor = Compactor(self._config(5000, arm="D"), self.log, MockLLM([]))
        self.assertIsNone(compactor.compact_if_needed())


class GuardTests(unittest.TestCase):
    def test_third_repeat_triggers_gentle(self):
        guard = RepeatGuard()
        self.assertIsNone(guard.observe("a", "read", {"p": 1}, False))
        self.assertIsNone(guard.observe("a", "read", {"p": 1}, False))
        reminder = guard.observe("a", "read", {"p": 1}, False)
        self.assertIsNotNone(reminder)
        self.assertIn("重复调用", reminder)

    def test_key_order_normalised(self):
        guard = RepeatGuard()
        guard.observe("a", "read", {"x": 1, "y": 2}, False)
        guard.observe("a", "read", {"y": 2, "x": 1}, False)
        reminder = guard.observe("a", "read", {"x": 1, "y": 2}, False)
        self.assertIsNotNone(reminder)

    def test_different_args_reset_chain(self):
        guard = RepeatGuard()
        for value in (1, 2, 3):
            self.assertIsNone(guard.observe("a", "read", {"p": value}, False))

    def test_user_reset(self):
        guard = RepeatGuard()
        guard.observe("a", "read", {"p": 1}, False)
        guard.observe("a", "read", {"p": 1}, False)
        guard.reset("a")
        self.assertIsNone(guard.observe("a", "read", {"p": 1}, False))

    def test_eighth_repeat_is_detailed(self):
        guard = RepeatGuard()
        reminders = []
        for _ in range(8):
            reminders.append(guard.observe("a", "read", {"path": "a.py"}, False))
        detailed = [r for r in reminders if r and "consecutive_calls: 8" in r]
        self.assertEqual(len(detailed), 1)

    def test_restart_after_success_resets(self):
        guard = RepeatGuard(restart_after=("wait",))
        guard.observe("a", "read", {"p": 1}, False)
        guard.observe("a", "read", {"p": 1}, False)
        guard.observe("a", "wait", {"s": 1}, False)
        self.assertIsNone(guard.observe("a", "read", {"p": 1}, False))

    def test_preview_truncated_but_key_full(self):
        guard = RepeatGuard(preview_chars=10)
        big = {"payload": "z" * 500}
        for _ in range(8):
            reminder = guard.observe("a", "read", big, False)
        self.assertIsNotNone(reminder)
        self.assertIn("more chars", reminder)


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_missing_doc_returns_empty(self):
        store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md")
        self.assertEqual(store.load(), "")

    def test_note_appended_and_loaded(self):
        store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md")
        store.append_note("测试命令是 make test-fast")
        text = store.load()
        self.assertIn("make test-fast", text)

    def test_oversized_single_block_raises_instead_of_truncating(self):
        """卡 44：超限不再截断字符串（旧实现会丢掉最近写的约定）。"""
        (self.dir / "AGENTS.md").write_text("甲" * 20_000, encoding="utf-8")
        store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md", max_bytes=1000)
        with self.assertRaises(ValueError) as caught:
            store.load()
        self.assertIn("max_bytes", str(caught.exception))

    def test_bom_is_stripped(self):
        (self.dir / "AGENTS.md").write_bytes("\ufeff# 约定\n".encode("utf-8"))
        store = DocStore(workspace=self.dir, home_notes=self.dir / "none.md")
        self.assertNotIn("\ufeff", store.load())

    def test_none_mode_does_not_inject_and_does_not_load(self):
        """doc_mode=none：不进 system，也不产生"读过盘"的副作用。"""
        (self.dir / "AGENTS.md").write_text("约定内容", encoding="utf-8")
        doc = DocStore(workspace=self.dir, home_notes=self.dir / "none.md")
        memory = MemoryManager(doc=doc, doc_mode="none")
        self.assertEqual(memory.doc_text_for_system(), "")
        self.assertEqual(memory.doc.stats()["tokens"], 0)
        # 成本计量走显式的 doc_text()，不再靠 doc_text_for_system 的副作用
        self.assertGreater(memory.doc_text(), "")
        self.assertGreater(memory.doc.stats()["tokens"], 0)


if __name__ == "__main__":
    unittest.main()
