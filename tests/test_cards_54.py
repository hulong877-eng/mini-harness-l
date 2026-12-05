"""P1-6：上下文超限要兜底——强制压缩一次再重试一次。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config, LLMFinalError, LLMResponse, MockLLM, build_agent


class OverflowLLM:
    """前 N 次抛"上下文超限"，之后正常返回。"""

    def __init__(self, failures: int = 1) -> None:
        self.failures = failures
        self.calls = 0

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise LLMFinalError('HTTP 400: {"error": "maximum context length is 32768 tokens"}', status=400)
        return LLMResponse(text="压缩后成功")


class ContextOverflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-overflow-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))

    def _config(self) -> Config:
        return Config(workspace=self.dir, arm="LC", max_steps=2)

    def test_overflow_triggers_one_forced_compaction_then_succeeds(self):
        llm = OverflowLLM(failures=1)
        agent = build_agent(self._config(), llm=llm, session_id="ovf")
        self.addCleanup(agent.close)
        result = agent.run_turn("说点什么")
        self.assertEqual(result.reason, "completed")
        self.assertGreaterEqual(llm.calls, 2, "应当重试")
        notices = [
            e for e in agent.log.read()
            if e.type == "notice" and e.payload.get("kind") == "context_overflow"
        ]
        self.assertEqual(len(notices), 1, "只该强制压缩一次")

    def test_persistent_overflow_fails_cleanly(self):
        llm = OverflowLLM(failures=99)
        agent = build_agent(self._config(), llm=llm, session_id="ovf2")
        self.addCleanup(agent.close)
        result = agent.run_turn("一直超限")
        self.assertEqual(result.reason, "error", "应干净失败而不是卡住")
        self.assertLessEqual(llm.calls, 2, "不能无限重试")

    def test_normal_error_is_not_treated_as_overflow(self):
        class Boom:
            calls = 0

            def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
                Boom.calls += 1
                raise LLMFinalError("HTTP 400: bad request, invalid tool schema", status=400)

        agent = build_agent(self._config(), llm=Boom(), session_id="ovf3")
        self.addCleanup(agent.close)
        result = agent.run_turn("语法错误不该触发压缩")
        self.assertEqual(result.reason, "error")
        self.assertEqual(Boom.calls, 1, "非超限的 400 不该重试")


if __name__ == "__main__":
    unittest.main()
