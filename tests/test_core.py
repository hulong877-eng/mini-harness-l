"""M1 / M4 / M2 的行为测试（对应详细设计 M1.6、M4.6、M2.5）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mini_harness import (
    Config,
    DenyAll,
    LLMResponse,
    LogStore,
    MockLLM,
    ToolCall,
    UnpairedToolCallError,
    build_agent,
    estimate_text_tokens,
)
from mini_harness.approval import Approval
from mini_harness.events import EventSchemaError


class LogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.log = LogStore(self.dir / "s.jsonl")

    def test_missing_field_rejected_and_log_unchanged(self):
        before = (self.dir / "s.jsonl").read_text(encoding="utf-8")
        with self.assertRaises(EventSchemaError):
            self.log.append("notice", {"text": "x"})  # 缺 kind
        self.assertEqual((self.dir / "s.jsonl").read_text(encoding="utf-8"), before)

    def test_unknown_type_rejected(self):
        with self.assertRaises(EventSchemaError):
            self.log.append("tool_call", {"call_id": "c1"})

    def test_seq_is_dense(self):
        for index in range(100):
            self.log.append("notice", {"text": str(index), "kind": "t"})
        self.assertEqual([event.seq for event in self.log.read()], list(range(1, 101)))

    def test_truncated_tail_is_skipped(self):
        path = self.dir / "trunc.jsonl"
        temp_log = LogStore(path)
        temp_log.append("notice", {"text": "ok", "kind": "t"})
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"seq": 2, "ts": 0, "type": "notice", "payl')
        reloaded = LogStore(path)
        self.assertEqual(len(reloaded.read()), 1)

    def test_estimate_cjk(self):
        tokens = estimate_text_tokens("测试" * 500)  # 1000 个汉字
        self.assertTrue(600 <= tokens <= 750, tokens)

    def test_unpaired_tool_call_raises(self):
        self.log.append("user_message", {"text": "u", "source": "user"})
        self.log.append(
            "assistant_message",
            {
                "text": "",
                "tool_calls": [
                    {"call_id": "c1", "name": "read", "arguments": {}},
                    {"call_id": "c2", "name": "read", "arguments": {}},
                ],
            },
        )
        self.log.append(
            "tool_result", {"call_id": "c1", "name": "read", "content": "a", "is_error": False}
        )
        with self.assertRaises(UnpairedToolCallError):
            self.log.derive_messages()

    def test_tool_result_replacement_keeps_position(self):
        self.log.append("user_message", {"text": "u", "source": "user"})
        self.log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": "c1", "name": "read", "arguments": {}}]},
        )
        self.log.append(
            "tool_result", {"call_id": "c1", "name": "read", "content": "OLD", "is_error": False}
        )
        origin = self.log.last_seq()
        self.log.append(
            "tool_result",
            {
                "call_id": "c1",
                "name": "read",
                "content": "NEW",
                "is_error": False,
                "replaces_seq": origin,
            },
        )
        messages = self.log.derive_messages()
        contents = [str(message.get("content")) for message in messages]
        self.assertNotIn("OLD", contents)
        self.assertEqual(messages[-1]["content"], "NEW")
        # 位置不变：仍然是 user, assistant, tool 三条
        self.assertEqual([message["role"] for message in messages], ["user", "assistant", "tool"])


class ApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.log = LogStore(Path(self._tmp.name) / "s.jsonl")

    def _events(self, event_type: str) -> list[dict]:
        return [event.payload for event in self.log.read() if event.type == event_type]

    def test_no_answerer_is_unavailable(self):
        approval = Approval(log=self.log, answerers=[], policy="ask")
        self.assertEqual(approval.request("bash", "c1"), "unavailable")
        asked = self._events("approval_asked")
        decided = self._events("approval_decided")
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(decided), 1)
        self.assertEqual(asked[0]["request_id"], decided[0]["request_id"])

    def test_answerer_exception_fails_closed(self):
        def boom(_request):
            raise RuntimeError("kaboom")

        approval = Approval(log=self.log, answerers=[boom], policy="ask")
        self.assertEqual(approval.request("write", "c1"), "unavailable")

    def test_illegal_return_value_fails_closed(self):
        approval = Approval(log=self.log, answerers=[lambda _r: "ok"], policy="ask")
        self.assertEqual(approval.request("write", "c1"), "unavailable")

    def test_never_policy_skips_answerers(self):
        called: list[bool] = []

        def answerer(_request):
            called.append(True)
            return "allowed-once"

        approval = Approval(log=self.log, answerers=[answerer], policy="never")
        self.assertEqual(approval.request("bash", "c1"), "rejected")
        self.assertEqual(called, [])

    def test_audit_events_are_not_model_visible(self):
        approval = Approval(log=self.log, answerers=[lambda _r: "allowed-once"], policy="ask")
        approval.request("bash", "c1")
        rendered = json.dumps(self.log.derive_messages(), ensure_ascii=False)
        self.assertNotIn("approval_asked", rendered)
        self.assertNotIn("appr-1", rendered)


class LoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "AGENTS.md").write_text("UNIQUE_MARKER_约定\n", encoding="utf-8")

    def _agent(self, script, arm="DC", max_steps=5, answerer=None, **cfg_kw):
        config = Config(workspace=self.dir, arm=arm, max_steps=max_steps, **cfg_kw)
        llm = MockLLM(script)
        agent = build_agent(config, llm=llm, answerer=answerer)
        return agent, llm

    def test_denied_tool_keeps_history_consistent(self):
        agent, _ = self._agent(
            [
                LLMResponse(
                    tool_calls=[
                        ToolCall("c1", "write", {"path": "x.txt", "content": "hi"})
                    ]
                ),
                LLMResponse(text="放弃了"),
            ],
            answerer=DenyAll(),
        )
        result = agent.run_turn("写个文件")
        self.assertEqual(result.reason, "completed")
        # 关键：被拒绝也必须留下 is_error 的 tool_result，否则 history 断裂
        results = [e for e in agent.log.read() if e.type == "tool_result"]
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].payload["is_error"])
        self.assertIn("not approved", results[0].payload["content"])
        self.assertFalse((self.dir / "x.txt").exists())
        agent.log.derive_messages()  # 不抛异常

    def test_arm_l_excludes_doc_from_system(self):
        agent, llm = self._agent([LLMResponse(text="ok")], arm="L")
        agent.run_turn("随便")
        system = llm.calls[0][0]["content"]
        self.assertNotIn("UNIQUE_MARKER", system)
        # 但 doc 的 token 成本仍要被记录（M5.5 第 3 条）
        self.assertGreater(agent.memory.doc.stats()["tokens"], 0)

    def test_arm_dc_includes_doc_in_system(self):
        agent, llm = self._agent([LLMResponse(text="ok")], arm="DC")
        agent.run_turn("随便")
        self.assertIn("UNIQUE_MARKER", llm.calls[0][0]["content"])

    def test_max_steps_stops_the_loop(self):
        script = [
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "AGENTS.md"})])
            for i in range(10)
        ]
        agent, _ = self._agent(script, max_steps=3)
        result = agent.run_turn("一直读")
        self.assertEqual(result.reason, "max_steps")
        self.assertEqual(result.steps, 3)
        notices = [e for e in agent.log.read() if e.type == "notice"]
        self.assertTrue(any(n.payload["kind"] == "max_steps" for n in notices))

    def test_repeat_reminder_is_injected(self):
        script = [
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "AGENTS.md"})])
            for i in range(3)
        ] + [LLMResponse(text="done")]
        agent, _ = self._agent(script)
        agent.run_turn("重复读三次")
        reminders = [
            e
            for e in agent.log.read()
            if e.type == "notice" and e.payload["kind"] == "repeat_reminder"
        ]
        self.assertEqual(len(reminders), 1)

    def test_unknown_tool_still_gets_a_result(self):
        script = [
            LLMResponse(
                tool_calls=[
                    ToolCall("c1", "read", {"path": "AGENTS.md"}),
                    ToolCall("c2", "nope", {}),
                ]
            ),
            LLMResponse(text="done"),
        ]
        agent, _ = self._agent(script)
        agent.run_turn("一个有效一个无效")
        results = [e for e in agent.log.read() if e.type == "tool_result"]
        self.assertEqual(len(results), 2)
        self.assertFalse(results[0].payload["is_error"])
        self.assertTrue(results[1].payload["is_error"])
        self.assertIn("unknown tool", results[1].payload["content"])

    def test_empty_input_rejected(self):
        agent, _ = self._agent([])
        with self.assertRaises(ValueError):
            agent.run_turn("   ")


if __name__ == "__main__":
    unittest.main()
