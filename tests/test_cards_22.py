"""卡 22（MCP client）的测试。

测试用的 server 就 20 行：一个 echo 工具 + 一个故意报错的工具。
"""

from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.mcp import McpManager, StdioServer

ECHO_SERVER = textwrap.dedent(
    """
    import json, sys

    def reply(payload):
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            reply({"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}})
        elif method == "tools/list":
            reply({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [
                {"name": "echo", "description": "回显输入", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
                {"name": "boom", "description": "总是失败", "inputSchema": {"type": "object", "properties": {}}}
            ]}})
        elif method == "tools/call":
            name = message["params"]["name"]
            if name == "boom":
                reply({"jsonrpc": "2.0", "id": request_id, "result": {"isError": True, "content": [{"type": "text", "text": "boom!"}]}})
            else:
                text = message["params"]["arguments"].get("text", "")
                reply({"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": "echo: " + text}]}})
        elif request_id is not None:
            reply({"jsonrpc": "2.0", "id": request_id, "error": {"message": "unknown method"}})
    """
)


class McpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        server = self.dir / "echo_server.py"
        server.write_text(ECHO_SERVER, encoding="utf-8")
        state = self.dir / ".mini-harness"
        state.mkdir(parents=True, exist_ok=True)
        (state / "mcp.json").write_text(
            json.dumps(
                [{"name": "echo", "command": sys.executable, "args": [str(server)]}]
            ),
            encoding="utf-8",
        )

    def test_tools_are_registered_with_prefix(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([]), session_id="mcp")
        names = agent.pipeline.registry.names()
        self.assertIn("mcp__echo__echo", names)
        self.assertIn("mcp__echo__boom", names)
        agent.close()

    def test_call_returns_text(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([]), session_id="mcp2")
        result = agent.pipeline.execute_batch(
            [ToolCall("c1", "mcp__echo__echo", {"text": "你好"})]
        )[0]
        self.assertFalse(result.is_error, result.content)
        self.assertIn("echo: 你好", result.content)
        agent.close()

    def test_remote_error_maps_to_tool_error(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([]), session_id="mcp3")
        result = agent.pipeline.execute_batch([ToolCall("c1", "mcp__echo__boom", {})])[0]
        self.assertTrue(result.is_error)
        self.assertIn("boom!", result.content)
        agent.close()

    def test_close_stops_the_server_process(self):
        config = Config(workspace=self.dir, arm="L", max_steps=2)
        agent = build_agent(config, llm=MockLLM([]), session_id="mcp4")
        manager = agent.pipeline.context.extra["mcp"]
        proc = manager.servers["echo"].proc
        self.assertIsNone(proc.poll())
        agent.close()
        self.assertIsNotNone(proc.poll(), "close() 之后 MCP 进程应当退出")

    def test_no_config_means_no_processes(self):
        empty = self.dir / "empty"
        empty.mkdir()
        manager = McpManager(empty)
        self.assertFalse(manager.configured)
        self.assertEqual(manager.start(), [])


if __name__ == "__main__":
    unittest.main()
