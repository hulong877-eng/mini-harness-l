"""卡 5（todo）· 卡 6（装载层级 + @引用）· 卡 7（trace 补全）的测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMResponse, LogStore, MockLLM, ToolCall, build_agent
from mini_harness.approval import Approval, AutoApprove
from mini_harness.context import resolve_mentions
from mini_harness.memory import DocStore
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolPipeline, default_registry, render_todos


def make_pipeline(workspace: Path, extra: dict | None = None) -> ToolPipeline:
    log = LogStore(workspace / ".mini-harness" / "s.jsonl")
    approval = Approval(log=log, answerers=[AutoApprove()], policy="ask")
    pipeline = ToolPipeline(default_registry(detect_shell()), approval, workspace)
    if extra:
        for key, value in extra.items():
            setattr(pipeline.context.services, key, value)
    return pipeline


class TodoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log = LogStore(self.dir / ".mini-harness" / "s.jsonl")
        self.pipeline = make_pipeline(
            self.dir, {"todo_sink": lambda items: self.log.append("todo_update", {"items": items})}
        )

    def _run(self, items):
        return self.pipeline.execute_batch([ToolCall("c1", "todo", {"items": items})])[0]

    def test_todo_writes_event_and_renders(self):
        result = self._run(
            [
                {"text": "读代码", "status": "done"},
                {"text": "改代码", "status": "doing"},
                {"text": "跑测试", "status": "pending"},
            ]
        )
        self.assertFalse(result.is_error, result.content)
        self.assertIn("[x] 读代码", result.content)
        self.assertIn("[~] 改代码", result.content)
        self.assertIn("1/3 done", result.content)
        self.assertEqual([e.type for e in self.log.read()].count("todo_update"), 1)

    def test_todo_rejects_bad_status(self):
        result = self._run([{"text": "x", "status": "blocked"}])
        self.assertTrue(result.is_error)
        # 45-args：校验改由 pydantic 在管线层做，错误文本包含字段名与合法值。
        self.assertIn("status", result.content)

    def test_todo_survives_reopen(self):
        self._run([{"text": "写文档", "status": "doing"}])
        reopened = LogStore(self.log.path)
        self.assertEqual(reopened.todos(), [{"text": "写文档", "status": "doing"}])

    def test_todo_visible_to_model_after_tool_result(self):
        """模型在工具结果之后能看到当前清单。"""
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        script = [
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        "c1",
                        "todo",
                        {"items": [{"text": "改 a.py", "status": "doing"}]},
                    )
                ]
            ),
            LLMResponse(text="done"),
        ]
        llm = MockLLM(script)
        config = Config(workspace=self.dir, arm="L", max_steps=4)
        agent = build_agent(config, llm=llm, session_id="s-todo")
        agent.run_turn("先列计划")

        second_prompt = llm.calls[1]
        joined = "\n".join(str(m.get("content")) for m in second_prompt)
        self.assertIn("当前任务清单", joined)
        self.assertIn("[~] 改 a.py", joined)


class DocHierarchyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.sub = self.root / "sub"
        self.sub.mkdir()
        (self.root / "AGENTS.md").write_text("- 父级约定：用 black\n", encoding="utf-8")
        (self.sub / "AGENTS.md").write_text("- 子级约定：用 ruff\n", encoding="utf-8")

    def test_chain_is_far_to_near(self):
        store = DocStore(workspace=self.sub, home_notes=self.root / "none.md", include_home_notes=False)
        chain = store.agents_chain()
        self.assertEqual(chain[-1].resolve(), (self.sub / "AGENTS.md").resolve(), "最近的应当在最后")
        self.assertIn((self.root / "AGENTS.md").resolve(), [path.resolve() for path in chain])

    def test_load_contains_both_with_child_last(self):
        store = DocStore(workspace=self.sub, home_notes=self.root / "none.md", include_home_notes=False)
        text = store.load()
        parent_at = text.index("父级约定")
        child_at = text.index("子级约定")
        self.assertLess(parent_at, child_at, "子目录的约定应当在后（覆盖前者）")
        self.assertIn(str((self.root / "AGENTS.md").resolve()), text, "应当标注来源路径")
        self.assertIn(str((self.sub / "AGENTS.md").resolve()), text)

    def test_single_doc_has_no_merge_banner(self):
        store = DocStore(workspace=self.root, home_notes=self.root / "none.md", include_home_notes=False)
        self.assertNotIn("越靠后的来源越近", store.load())


class RefExpansionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "src").mkdir()
        (self.dir / "src" / "a.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

    def test_resolve_returns_attachment_text(self):
        attachments = resolve_mentions("看一下 @src/a.py 这个文件", self.dir)
        self.assertEqual([item.path for item in attachments], ["src/a.py"])
        self.assertIn("def hello", attachments[0].text)
        self.assertEqual(len(attachments[0].sha256), 64)

    def test_escape_is_ignored(self):
        self.assertEqual(resolve_mentions("看 @../../etc/passwd", self.dir), [])

    def test_no_mentions_returns_empty(self):
        self.assertEqual(resolve_mentions("普通问题", self.dir), [])

    def test_content_enters_this_turn_but_not_next(self):
        """卡 16：@内容只进本轮 messages，下一轮的历史里不该有。"""
        llm = MockLLM([LLMResponse(text="ok"), LLMResponse(text="ok2")])
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=llm, session_id="s-ref")
        agent.run_turn("读 @src/a.py")
        agent.run_turn("继续")

        first_prompt = "\n".join(str(m.get("content")) for m in llm.calls[0])
        second_prompt = "\n".join(str(m.get("content")) for m in llm.calls[1])
        self.assertIn("def hello", first_prompt, "本轮应当看到引用内容")
        self.assertNotIn("def hello", second_prompt, "下一轮不该重复注入")

        # 但日志里有附件快照，能重建
        user_events = [
            e for e in agent.log.read()
            if e.type == "user_message" and e.payload.get("attachments")
        ]
        self.assertTrue(user_events)
        self.assertEqual(user_events[0].payload["attachments"][0]["path"], "src/a.py")
        snapshot = Path(user_events[0].payload["attachment_snapshot"])
        self.assertTrue(snapshot.is_file())
        self.assertIn("def hello", snapshot.read_text(encoding="utf-8"))
        agent.close()


class TraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")

    def test_step_record_has_all_card7_fields(self):
        script = [
            LLMResponse(tool_calls=[ToolCall("c1", "read", {"path": "a.py"})]),
            LLMResponse(text="done"),
        ]
        config = Config(workspace=self.dir, arm="L", max_steps=3)
        agent = build_agent(config, llm=MockLLM(script), session_id="s-trace")
        agent.run_turn("读一下")

        steps = [r for r in agent.tracer.records if r.get("kind") == "step"]
        self.assertTrue(steps)
        first = steps[0]
        for key in ("tools", "approvals", "tokens", "cache", "llm_ms"):
            self.assertIn(key, first)

        self.assertEqual(first["tools"][0]["name"], "read")
        self.assertIn("ms", first["tools"][0])
        self.assertIn("ok", first["tools"][0])
        self.assertIn("truncated", first["tools"][0])

        for key in ("system_estimated", "doc_estimated", "history_estimated", "tools_estimated"):
            self.assertIn(key, first["tokens"])
        self.assertIn("hit", first["cache"])
        self.assertIn("miss", first["cache"])
        self.assertGreaterEqual(first["llm_ms"], 0)


if __name__ == "__main__":
    unittest.main()
