"""mini-harness：本地运行的 Agent 运行时内核。

公开入口只有一个 `build_agent`——它把装配参数塞进 `Services`，
`assemble()` 按 provider 的依赖拓扑序组装，再交给 `AgentLoop`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from .approval import (
    Answerer,
    Approval,
    AutoApprove,
    CLIAnswerer,
    DenyAll,
    SettingsAnswerer,
)
from .settings import Settings
from .compaction import Compactor
from .events import Event, EventSchemaError
from .guard import RepeatGuard
from .log import Block, LogStore, UnpairedToolCallError, estimate_text_tokens
from .loop import BASE_SYSTEM_PROMPT, AgentLoop, TurnResult
from .memory import DEFAULT_DOC_MAX_BYTES, DocStore, MemoryManager
from .runtime import (
    ARMS,
    Config,
    LLM,
    LLMError,
    LLMFinalError,
    LLMResponse,
    MockLLM,
    OpenAICompatLLM,
    Tracer,
    ToolCall,
)
from .services import (
    BoardProvider,
    CoreProvider,
    FsProvider,
    HooksProvider,
    McpProvider,
    MetaProvider,
    Services,
    ShellProvider,
    WebProvider,
    assemble,
)
from .shell import detect_shell
from .tools import (
    ToolError,
    ToolPipeline,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    default_registry,
)

# 装配顺序由 topo_sort 决定，这里只声明"有哪些 provider"
PROVIDERS = [
    CoreProvider(),
    FsProvider(),
    ShellProvider(),
    MetaProvider(),
    WebProvider(),
    BoardProvider(),
    McpProvider(),
    HooksProvider(),
]

__all__ = [
    "ARMS",
    "AgentLoop",
    "Answerer",
    "Approval",
    "AutoApprove",
    "BASE_SYSTEM_PROMPT",
    "Block",
    "CLIAnswerer",
    "Compactor",
    "Config",
    "DEFAULT_DOC_MAX_BYTES",
    "DenyAll",
    "DocStore",
    "Event",
    "EventSchemaError",
    "LLM",
    "LLMError",
    "LLMFinalError",
    "LLMResponse",
    "LogStore",
    "MemoryManager",
    "MockLLM",
    "OpenAICompatLLM",
    "RepeatGuard",
    "Services",
    "ToolCall",
    "ToolError",
    "ToolPipeline",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "Tracer",
    "TurnResult",
    "UnpairedToolCallError",
    "assemble",
    "build_agent",
    "default_registry",
    "estimate_text_tokens",
]


def build_agent(
    config: Config,
    llm: LLM | None = None,
    answerer: Answerer | Callable | None = None,
    approval_policy: str = "ask",
    state_dir: Path | None = None,
    budgets: dict[str, int] | None = None,
    session_id: str | None = None,
    on_text=None,
    asker=None,
    subagent_llm=None,
) -> AgentLoop:
    """组装一条可运行的 agent。

    `state_dir` 是"基准目录"（默认 `<workspace>/.mini-harness`）；
    会话状态落在 `<base>/sessions/<session_id>`（无 session_id 则直接用 base）。
    """
    workspace = Path(config.workspace)
    base = Path(state_dir) if state_dir else workspace / ".mini-harness"
    state = base / "sessions" / session_id if session_id else base
    state.mkdir(parents=True, exist_ok=True)

    services: Services = assemble(
        config,
        PROVIDERS,
        workspace=workspace,
        base_dir=base,
        state_dir=state,
        llm=llm,
        answerer=answerer,
        approval_policy=approval_policy,
        budgets=budgets,
        asker=asker,
        subagent_llm=subagent_llm,
        on_text=on_text,
    )
    return AgentLoop(services)
