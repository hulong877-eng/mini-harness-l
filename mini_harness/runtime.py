"""基础层：配置、LLM 客户端、trace。

评审修正（v2）：
- B6  LLMError 带 HTTP 状态并区分是否可重试；4xx（除 408/409/425/429）抛 LLMFinalError
- B7  预算校验不再写反；headroom 默认与窗口成比例（W//2）
- B9  max_tokens 真正进入请求；output_reserve 不再只是算术字段
- B8  trace 带 run_id，turn_id 由 loop 用 run_id 生成，跨进程唯一
- §3.2 臂从 4 个改为 6 个：doc 放在哪（none / volatile / persistent）× 是否压缩
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from typing import Any, Protocol

import httpx

from .log import Message


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #

DOC_MODES = ("none", "volatile", "persistent")

# 6 臂：文档在 (不进上下文 / 首条 user 消息 / system) × 压缩开不开
ARMS: dict[str, tuple[str, bool]] = {
    "L": ("none", False),
    "LC": ("none", True),
    "Dv": ("volatile", False),
    "Dp": ("persistent", False),
    "DvC": ("volatile", True),
    "DpC": ("persistent", True),
}

# 旧名字兼容
_ARM_ALIASES = {"D": "Dp", "DC": "DpC"}

# 已知模型的上下文窗口（官方 Models & Pricing，2026-12）。
# DeepSeek V4 系列（deepseek-flash / deepseek-v4-pro）已是 1M，输入输出共享，
# 单次最大输出 384K；R1 时代的 deepseek-reasoner 官方是 64K（保守按 64K）。
# 未知模型默认按 1M。
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "deepseek-flash": 1_048_576,
    "deepseek-v4-pro": 1_048_576,
    "deepseek-v4-flash": 1_048_576,  # 兼容名，实际由 V4.1-Flash 服务
    "deepseek-chat": 1_048_576,      # 兼容名，实际由 V4.1-Flash 服务
    "deepseek-reasoner": 65_536,     # R1 时代，官方 64K
}
DEFAULT_CONTEXT_WINDOW = 1_000_000
DEFAULT_HEADROOM_CAP = 32_000


@dataclass
class Config:
    workspace: Path
    model: str = "deepseek-chat"
    # 运行期覆盖 bash 策略（Web 前端的权限档位用）；None = 用 settings.json
    bash_policy_override: str | None = None
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = field(default="", repr=False)
    # 卡 32 修：web 工具与主模型解耦。None 表示跟随 base_url/api_key
    web_base_url: str | None = None
    web_api_key: str = field(default="", repr=False)
    arm: str = "DpC"

    max_steps: int = 25
    # 卡 15：进程内的一轮必须能被打断——预算在每步边界检查
    max_turn_seconds: float = 600.0
    # 卡 17：system prompt 里哪些分区要关掉
    disabled_prompt_sections: tuple[str, ...] = ()
    # 卡 15：子进程类工具的硬截止（bash / bash_bg）
    tool_timeout_s: float = 120.0
    max_retries: int = 2
    retry_backoff_s: tuple[float, ...] = (1.0, 3.0)
    # 单轮累计 token 上限（prompt + completion）；0 = 不限制。
    # 重复守卫按"工具+参数"去重，抓不到"参数每次不同的长命令循环"
    # （实测一次 80 步 bash 烧了 1500 万 token），这里兜底。
    max_turn_tokens: int = 2_000_000
    # 对称抖动比例（0~1）：每次退避乘 1±ratio 的均匀随机数，避免重试风暴。
    # 参照 DSH retry-policy 的 jitterRatio=0.1。
    retry_jitter: float = 0.1

    # 压缩阈值参数：threshold = min(W*0.8, W - O - B)
    # 现代大模型 1M 上下文很常见；具体模型按 MODEL_CONTEXT_WINDOWS 覆盖（DeepSeek 是 128k）
    context_window: int = DEFAULT_CONTEXT_WINDOW
    output_reserve: int = 8_000  # 只参与阈值算术
    max_output_tokens: int | None = None  # 主请求的 max_tokens，None = 不指定
    headroom_tokens: int | None = None  # None → min(context_window // 2, DEFAULT_HEADROOM_CAP)
    summary_max_tokens: int = 4_096
    # 卡 46-retain：压缩时按 token 预算原样保留最近的尾巴（对齐 DSH 的 retainRatio=0.16）。
    # 0 = 不保留（老行为）；阈值很小时它保证"上一轮对话"不会被摘要掉。
    compaction_retain_ratio: float = 0.16
    # 卡 47：委派深度。0 = 顶层；子 agent 用父深度 + 1，且只拿只读工具。
    subagent_depth: int = 0
    subagent_max_depth: int = 1
    # 卡 50：bash 网络隔离（第一层沙箱）。Linux 用 unshare -n；其他平台显式报错。
    sandbox_network: bool = False

    doc_max_bytes: int = 64_000
    # R1：默认关闭 HOME 笔记，评测与 CLI 都不会把本机私人文件带进 prompt
    include_home_notes: bool = False
    # 卡 3：None 表示用 ~/.mini-harness/settings.json
    settings_path: Path | None = None
    # 卡 2：交互模式下开流式；评测保持关（SSE 会拖慢且干扰 token 统计）
    stream: bool = False
    trace_dir: Path = field(default_factory=lambda: Path(".mini-harness/traces"))
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4().hex[:8]}")

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).resolve()
        self.arm = _ARM_ALIASES.get(self.arm, self.arm)
        if self.arm not in ARMS:
            raise ValueError(f"arm must be one of {sorted(ARMS)}, got {self.arm!r}")
        if self.headroom_tokens is None:
            # 1M 窗口下 W//2 = 50 万，会把阈值压到半窗；用绝对上限封顶
            self.headroom_tokens = min(self.context_window // 2, DEFAULT_HEADROOM_CAP)
        if self.headroom_tokens < 0:
            raise ValueError("headroom_tokens must be >= 0")
        if self.output_reserve < 0:
            raise ValueError("output_reserve must be >= 0")
        if self.summary_max_tokens <= 0:
            raise ValueError("summary_max_tokens must be > 0")
        # B7：任何窗口下预算为负都必须大声失败。之前额外加的 `W <= 128k` 条件
        # 恰好放过了数字更大、更容易出错的配置。
        budget = self.context_window - self.output_reserve - self.headroom_tokens
        if budget <= 0:
            raise ValueError(
                "context_window - output_reserve - headroom_tokens <= 0 "
                f"({self.context_window} - {self.output_reserve} - {self.headroom_tokens}); "
                "lower headroom_tokens or raise context_window"
            )
        if not 0 <= self.doc_max_bytes:
            raise ValueError("doc_max_bytes must be >= 0")

    @property
    def doc_mode(self) -> str:
        return ARMS[self.arm][0]

    @property
    def compaction_enabled(self) -> bool:
        return ARMS[self.arm][1]

    @property
    def threshold_tokens(self) -> int:
        return max(
            1,
            min(
                int(self.context_window * 0.8),
                self.context_window - self.output_reserve - int(self.headroom_tokens or 0),
            ),
        )

    @classmethod
    def from_env(cls, workspace: Path, arm: str | None = None) -> "Config":
        model = os.environ.get("MINI_MODEL", "deepseek-chat")
        if "MINI_CONTEXT_WINDOW" in os.environ:
            context_window = int(os.environ["MINI_CONTEXT_WINDOW"])
        else:
            context_window = MODEL_CONTEXT_WINDOWS.get(model, DEFAULT_CONTEXT_WINDOW)
        return cls(
            workspace=Path(workspace),
            model=model,
            base_url=os.environ.get("MINI_API_BASE", "https://api.deepseek.com/v1"),
            api_key=os.environ.get("MINI_API_KEY", ""),
            web_base_url=os.environ.get("MINI_WEB_BASE") or None,
            web_api_key=os.environ.get("MINI_WEB_KEY", ""),
            arm=arm or os.environ.get("MINI_ARM", "DpC"),
            context_window=context_window,
            headroom_tokens=(
                int(os.environ["MINI_HEADROOM"]) if "MINI_HEADROOM" in os.environ else None
            ),
            # 压测压缩机制时需要把窗口调小，这两个也必须能从环境覆盖，
            # 否则 W 一小、预算立刻为负，Config 直接拒绝启动。
            output_reserve=int(os.environ.get("MINI_OUTPUT_RESERVE", "8000")),
            max_output_tokens=(
                int(os.environ["MINI_MAX_OUTPUT_TOKENS"])
                if "MINI_MAX_OUTPUT_TOKENS" in os.environ
                else None
            ),
            sandbox_network=(
                os.environ.get("MINI_SANDBOX_NETWORK", "") in {"1", "true", "yes"}
            ),
        )


# --------------------------------------------------------------------------- #
# LLM
# --------------------------------------------------------------------------- #

# B6：只有这些状态码值得重试。其余 4xx 是确定性失败，重试只会浪费钱和时间。
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    """调用失败，可能可重试。"""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status in RETRYABLE_STATUS


class LLMFinalError(LLMError):
    """确定性失败：调用方应立即收敛，不要重试。"""

    @property
    def retryable(self) -> bool:
        return False


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)


class LLM(Protocol):
    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        purpose: str = "main",
        on_text: "Callable[[str], None] | None" = None,
    ) -> LLMResponse:
        ...


class OpenAICompatLLM:
    """OpenAI 兼容客户端（httpx）。

    用 httpx 而不是 urllib，换来三件事：
    - 连接池复用（长会话不会每次握手）；
    - 统一的超时拆分与异常类型；
    - 可用 `transport=` 注入 MockTransport，测试不再 patch 全局 urlopen。
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.0,
        timeout_s: float = 180.0,
        reasoning_effort: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.temperature = temperature
        self.timeout_s = timeout_s
        # OpenAI 兼容字段；不设就不发，避免不支持它的端点报 400
        self.reasoning_effort = reasoning_effort
        # R2：响应体里的真实模型名，用来发现"请求的模型"与"服务的模型"不一致。
        self.last_model: str | None = None
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_s),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            headers={"Authorization": f"Bearer {self.api_key}"},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "OpenAICompatLLM":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _post_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions", json=payload
            )
        except httpx.TimeoutException as exc:
            raise LLMError(f"timeout after {self.timeout_s:.0f}s: {exc}") from exc
        except httpx.TransportError as exc:
            raise LLMError(f"transport error: {exc}") from exc
        if response.status_code >= 400:
            detail = response.text[:500]
            error_cls = (
                LLMError if response.status_code in RETRYABLE_STATUS else LLMFinalError
            )
            raise error_cls(
                f"HTTP {response.status_code}: {detail}", status=response.status_code
            )
        try:
            return response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise LLMError(f"invalid JSON response: {exc}") from exc

    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        purpose: str = "main",
        on_text: "Callable[[str], None] | None" = None,
    ) -> LLMResponse:
        del purpose  # 线上请求不需要它；它只用于调用方分支与 mock 断言
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        if on_text is not None:
            return self._stream(payload, on_text)

        body = self._post_json(payload)

        self.last_model = body.get("model") or self.model
        try:
            message = body["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected response shape: {str(body)[:300]}") from exc

        calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            arguments_raw = function.get("arguments") or "{}"
            try:
                arguments = json.loads(arguments_raw)
            except json.JSONDecodeError:
                # 模型给了坏 JSON：保留原文，让工具层报错，而不是在这里崩。
                arguments = {"__raw_arguments__": arguments_raw}
            calls.append(
                ToolCall(
                    call_id=raw.get("id") or f"call_{len(calls)}",
                    name=function.get("name") or "",
                    arguments=arguments if isinstance(arguments, dict) else {"value": arguments},
                )
            )

        return LLMResponse(
            text=message.get("content") or "",
            tool_calls=calls,
            usage=body.get("usage") or {},
        )


    def _stream(
        self, payload: dict[str, Any], on_text: "Callable[[str], None]"
    ) -> LLMResponse:
        """SSE 逐行解析：文本增量实时回调，tool_calls 按 index 累积。"""
        payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        text_parts: list[str] = []
        slots: dict[int, dict[str, str]] = {}
        usage: dict[str, Any] = {}
        self.last_model = self.model

        try:
            with self._client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={"Accept": "text/event-stream"},
            ) as response:
                if response.status_code >= 400:
                    detail = response.read().decode("utf-8", errors="replace")[:500]
                    error_cls = (
                        LLMError
                        if response.status_code in RETRYABLE_STATUS
                        else LLMFinalError
                    )
                    raise error_cls(
                        f"HTTP {response.status_code}: {detail}",
                        status=response.status_code,
                    )
                for line in response.iter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    if chunk.get("model"):
                        self.last_model = chunk["model"]
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        piece = delta.get("content")
                        if piece:
                            text_parts.append(piece)
                            on_text(piece)
                        for call in delta.get("tool_calls") or []:
                            index = int(call.get("index", 0))
                            slot = slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
                            if call.get("id"):
                                slot["id"] = call["id"]
                            function = call.get("function") or {}
                            if function.get("name"):
                                slot["name"] = function["name"]
                            if function.get("arguments"):
                                slot["arguments"] += function["arguments"]
        except LLMError:
            raise
        except httpx.TimeoutException as exc:
            raise LLMError(f"timeout after {self.timeout_s:.0f}s: {exc}") from exc
        except httpx.TransportError as exc:
            raise LLMError(f"transport error: {exc}") from exc

        calls: list[ToolCall] = []
        for index in sorted(slots):
            slot = slots[index]
            try:
                arguments = json.loads(slot["arguments"] or "{}")
            except json.JSONDecodeError:
                arguments = {"__raw_arguments__": slot["arguments"]}
            calls.append(
                ToolCall(
                    call_id=slot["id"] or f"call_{index}",
                    name=slot["name"],
                    arguments=arguments if isinstance(arguments, dict) else {"value": arguments},
                )
            )
        return LLMResponse(text="".join(text_parts), tool_calls=calls, usage=usage)


class MockLLM:
    """按脚本返回固定响应，供测试与离线演示使用。

    记录 usage 时用近似值，这样计量链路的测试不依赖真实 API。
    """

    def __init__(
        self,
        script: list[LLMResponse] | None = None,
        prompt_tokens_per_call: int = 100,
        completion_tokens_per_call: int = 20,
    ) -> None:
        self.script: list[LLMResponse] = list(script or [])
        self.calls: list[list[Message]] = []
        self.max_tokens_seen: list[int | None] = []
        self.purposes: list[str] = []
        self.last_model = "mock"
        self._prompt_tokens = prompt_tokens_per_call
        self._completion_tokens = completion_tokens_per_call

    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        purpose: str = "main",
        on_text: "Callable[[str], None] | None" = None,
    ) -> LLMResponse:
        self.calls.append(list(messages))
        self.max_tokens_seen.append(max_tokens)
        self.purposes.append(purpose)
        if not self.script:
            response = LLMResponse(text="(no more scripted responses)")
        else:
            response = self.script.pop(0)
        if on_text is not None and response.text:
            on_text(response.text)
        if not response.usage:
            response.usage = {
                "prompt_tokens": self._prompt_tokens,
                "completion_tokens": self._completion_tokens,
            }
        return response


# --------------------------------------------------------------------------- #
# Trace（M9）
# --------------------------------------------------------------------------- #


@dataclass
class Tracer:
    path: Path
    run_id: str = ""
    records: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def step(self, record: dict[str, Any]) -> None:
        record = {"ts": time.time(), "run_id": self.run_id, **record}
        self.records.append(record)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()

    def summary(self, record: dict[str, Any]) -> None:
        self.step({"kind": "summary", **record})
