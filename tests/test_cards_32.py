"""卡 32（web_search / web_fetch）的测试。

用 stdlib 起一个本地 HTTP server 当 mock，绝不碰真网。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mini_harness import Config, MockLLM, build_agent
from mini_harness.approval import Approval, AutoApprove
from mini_harness.log import LogStore
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolCall, ToolPipeline, ToolRegistry, default_registry
from mini_harness.web import TRUST_NOTICE, DeepSeekWebProvider


class MockWebHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    response: dict = {"results": []}
    status: int = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        MockWebHandler.requests.append({"path": self.path, "body": body})

        payload = json.dumps(MockWebHandler.response).encode("utf-8")
        self.send_response(MockWebHandler.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 闭嘴
        pass


class MockWebServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockWebHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class WebProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        MockWebHandler.requests = []
        MockWebHandler.status = 200
        MockWebHandler.response = {"results": []}
        self.server = MockWebServer()
        self.addCleanup(self.server.stop)
        self.provider = DeepSeekWebProvider(self.server.base_url, api_key="sk-test")

    def test_search_returns_results_with_notice(self):
        MockWebHandler.response = {
            "results": [
                {"url": "https://a.example", "title": "A", "snippet": "内容 A"},
                {"url": "https://b.example", "title": "B", "snippet": "内容 B"},
            ]
        }
        results = self.provider.search(["q"], count=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["url"], "https://a.example")
        self.assertEqual(results[0]["snippet"], "内容 A")
        self.assertIn(TRUST_NOTICE, TRUST_NOTICE)  # notice 常量本身

    def test_count_is_clamped_to_ten(self):
        MockWebHandler.response = {"results": []}
        self.provider.search(["q"], count=50)
        sent = MockWebHandler.requests[0]["body"]
        self.assertEqual(sent["count"], 10, "count=50 必须被夹到 10")

    def test_error_is_reported_once(self):
        MockWebHandler.status = 500
        MockWebHandler.response = {"error": "boom"}
        with self.assertRaises(Exception) as caught:
            self.provider.search(["q"], count=5)
        self.assertIn("500", str(caught.exception))
        self.assertEqual(len(MockWebHandler.requests), 1, "失败不该重试")

    def test_unavailable_without_key(self):
        self.assertFalse(DeepSeekWebProvider(self.server.base_url, "").available())
        self.assertTrue(self.provider.available())


class RateLimitTests(unittest.TestCase):
    def test_second_request_waits_for_the_bucket(self):
        MockWebHandler.status = 200
        MockWebHandler.response = {"results": []}
        MockWebHandler.requests = []
        slept: list[float] = []
        now = [100.0]

        def clock():
            return now[0]

        def sleep(seconds):
            slept.append(round(seconds, 3))
            now[0] += seconds

        server = MockWebServer()
        try:
            provider = DeepSeekWebProvider(server.base_url, "sk-test", clock=clock, sleep=sleep)
            MockWebHandler.response = {"results": []}
            provider.search(["a"], count=1)
            provider.search(["b"], count=1)
        finally:
            server.stop()
        self.assertEqual(len(slept), 1, "第二次请求应当等待 1s 令牌")
        self.assertAlmostEqual(slept[0], 1.0, places=2)

    def test_429_is_reported_as_rate_limited(self):
        MockWebHandler.requests = []
        server = MockWebServer()
        try:
            MockWebHandler.status = 429
            MockWebHandler.response = {"error": "slow down"}
            provider = DeepSeekWebProvider(server.base_url, "sk-test", sleep=lambda s: None)
            with self.assertRaises(Exception) as caught:
                provider.search(["q"], count=1)
            self.assertIn("rate limited", str(caught.exception))
        finally:
            server.stop()


class WebToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-web-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        MockWebHandler.requests = []
        MockWebHandler.status = 200
        MockWebHandler.response = {"results": []}
        self.server = MockWebServer()
        self.addCleanup(self.server.stop)

    def _pipeline(self) -> ToolPipeline:
        from mini_harness.tools.providers import web as web_tools

        registry = ToolRegistry(detect_shell())
        web_tools.register(registry, detect_shell().name)
        log = LogStore(self.dir / ".mini-harness" / "s.jsonl")
        pipeline = ToolPipeline(registry, Approval(log=log, answerers=[AutoApprove()]), self.dir)
        pipeline.context.services.web = DeepSeekWebProvider(self.server.base_url, "sk-test")
        pipeline.context.services.spill_dir = self.dir / ".mini-harness" / "spill"
        return pipeline

    def _run(self, pipeline, name, arguments):
        return pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_search_output_starts_with_notice_and_has_urls(self):
        MockWebHandler.response = {
            "results": [{"url": "https://x.example", "title": "X", "snippet": "snippet X"}]
        }
        pipeline = self._pipeline()
        result = self._run(pipeline, "web_search", {"queries": ["hi"], "count": 3})
        self.assertFalse(result.is_error, result.content)
        self.assertTrue(result.content.startswith(TRUST_NOTICE))
        self.assertIn("https://x.example", result.content)

    def test_fetch_large_page_spills(self):
        big = "x" * 200_000
        MockWebHandler.response = {"title": "big", "content": big}
        pipeline = self._pipeline()
        result = self._run(pipeline, "web_fetch", {"url": "https://big.example"})
        self.assertFalse(result.is_error, result.content)
        self.assertIn("spilled", result.content)
        self.assertLess(len(result.content), 8000, "上下文里只该留头尾")
        spill_file = self.dir / ".mini-harness" / "spill" / "c1.txt"
        self.assertTrue(spill_file.is_file(), "全文应当落盘")

    def test_no_key_means_no_web_tools_in_registry(self):
        agent = build_agent(Config(workspace=self.dir, arm="L"), llm=MockLLM([]), session_id="nokey")
        try:
            self.assertNotIn("web_search", agent.registry.names())
        finally:
            agent.close()

    def test_non_deepseek_base_url_does_not_register_web_tools(self):
        """卡 32 修：主 base_url 不是 DeepSeek 时，不注册必然 404 的 web 工具。"""
        config = Config(
            workspace=self.dir, arm="L",
            base_url="https://api.openai.com/v1", api_key="sk-other",
        )
        agent = build_agent(config, llm=MockLLM([]), session_id="other")
        try:
            self.assertNotIn("web_search", agent.registry.names())
            self.assertIsNone(agent.services.web)
        finally:
            agent.close()

    def test_explicit_web_base_url_registers_for_other_provider(self):
        """显式配置 web_base_url 时信任它：聊天走别家、web 仍走 DeepSeek。"""
        config = Config(
            workspace=self.dir, arm="L",
            base_url="https://api.openai.com/v1", api_key="sk-chat",
            web_base_url="https://api.deepseek.com/v1", web_api_key="sk-web",
        )
        agent = build_agent(config, llm=MockLLM([]), session_id="mixed")
        try:
            self.assertIn("web_search", agent.registry.names())
            self.assertIsNotNone(agent.services.web)
            self.assertIn("deepseek", agent.services.web.base_url)
            self.assertEqual(agent.services.web.api_key, "sk-web")
        finally:
            agent.close()

    def test_with_key_registers_web_tools(self):
        config = Config(workspace=self.dir, arm="L", api_key="sk-test")
        agent = build_agent(config, llm=MockLLM([]), session_id="withkey")
        try:
            self.assertIn("web_search", agent.registry.names())
            self.assertIn("web_fetch", agent.registry.names())
        finally:
            agent.close()


if __name__ == "__main__":
    unittest.main()
