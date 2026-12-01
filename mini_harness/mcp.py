"""卡 22：MCP client（stdio JSON-RPC）。

只实现够用的一层：读 `<workspace>/.mini-harness/mcp.json`，起子进程，
`initialize` → `tools/list` → 把工具注册成 `mcp__<server>__<tool>`，
调用走 `tools/call`。

传输是 newline-delimited JSON（MCP stdio 的约定）。没有实现采样、资源、
提示词这些扩展能力——用不到就不写。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path


class McpError(RuntimeError):
    pass


@dataclass
class McpTool:
    server: str
    name: str
    description: str = ""
    schema: dict = field(default_factory=dict)

    @property
    def qualified(self) -> str:
        return f"mcp__{self.server}__{self.name}"


class StdioServer:
    def __init__(self, name: str, command: str, args: list[str], env: dict | None = None) -> None:
        self.name = name
        merged = {**os.environ, **(env or {})}
        self.proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=merged,
        )
        self._next_id = 0

    # ---------- 传输 ----------

    def _send(self, payload: dict) -> None:
        if self.proc.stdin is None:
            raise McpError(f"{self.name}: stdin 已关闭")
        # 传输层保持纯 ASCII：子进程的 stdin 编码跟随系统区域设置，
        # 直接写中文在 cp1252 的机器上会被吃掉甚至报错。
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=True) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.stdout is None:
                raise McpError(f"{self.name}: stdout 已关闭")
            line = self.proc.stdout.readline()
            if not line:
                raise McpError(f"{self.name}: server 已退出")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") != request_id:
                continue  # 通知或过期响应
            if "error" in message:
                raise McpError(f"{self.name}: {message['error'].get('message', message['error'])}")
            return message.get("result") or {}
        raise McpError(f"{self.name}: {method} 超时（{timeout}s）")

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # ---------- 协议 ----------

    def initialize(self) -> None:
        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mini-harness", "version": "0"},
            },
        )
        self.notify("notifications/initialized")

    def list_tools(self) -> list[McpTool]:
        result = self.request("tools/list")
        return [
            McpTool(
                server=self.name,
                name=item.get("name", "?"),
                description=item.get("description", ""),
                schema=item.get("inputSchema") or {"type": "object", "properties": {}},
            )
            for item in result.get("tools", [])
        ]

    def call(self, tool: str, arguments: dict, timeout: float = 60.0) -> str:
        result = self.request(
            "tools/call", {"name": tool, "arguments": arguments or {}}, timeout=timeout
        )
        parts = []
        for block in result.get("content", []):
            if block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            else:
                parts.append(f"[{block.get('type', 'unknown')}]")
        text = "\n".join(parts) if parts else "(empty result)"
        if result.get("isError"):
            raise McpError(text)
        return text

    def close(self) -> None:
        if self.proc.poll() is not None:
            return
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except OSError:
            pass
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2)
        # 管道也要关，否则 Windows 上临时目录会删不掉
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


class McpManager:
    """读配置、起服务、注册工具、收尾。"""

    def __init__(self, workspace: Path) -> None:
        self.config_path = Path(workspace) / ".mini-harness" / "mcp.json"
        self.servers: dict[str, StdioServer] = {}
        self.tools: list[McpTool] = []

    @property
    def configured(self) -> bool:
        return self.config_path.is_file()

    def start(self) -> list[McpTool]:
        if not self.configured:
            return []
        try:
            entries = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise McpError(f"mcp.json 读不了: {exc}") from exc
        for entry in entries:
            name = str(entry.get("name") or "")
            command = str(entry.get("command") or "")
            if not name or not command:
                continue
            server = StdioServer(name, command, list(entry.get("args") or []), entry.get("env"))
            try:
                server.initialize()
                self.tools.extend(server.list_tools())
            except Exception:  # noqa: BLE001 —— 一个 server 起不来不该拖垮别的
                server.close()
                continue
            self.servers[name] = server
        return self.tools

    def call(self, qualified: str, arguments: dict) -> str:
        _, _, rest = qualified.partition("__")
        server_name, _, tool_name = rest.partition("__")
        server = self.servers.get(server_name)
        if server is None:
            raise McpError(f"unknown mcp server: {server_name}")
        return server.call(tool_name, arguments)

    def close(self) -> None:
        for server in self.servers.values():
            try:
                server.close()
            except Exception:  # noqa: BLE001
                pass
        self.servers.clear()
