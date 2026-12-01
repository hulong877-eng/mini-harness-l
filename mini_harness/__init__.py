"""mini-harness：本地运行的 Agent 运行时内核。

公开入口只有一个 `build_agent`，把各模块按依赖顺序接好。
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
from .jobs import JobManager
from .skills import SkillIndex
from .shell import detect_shell
from .tools import (
    ToolError,
    ToolPipeline,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    default_registry,
)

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
    "ToolCall",
    "ToolError",
    "ToolPipeline",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "Tracer",
    "TurnResult",
    "UnpairedToolCallError",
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
) -> AgentLoop:
    """按依赖顺序组装一条可运行的 agent。

    `state_dir` 默认放在 `<workspace>/.mini-harness`，grep 会自动跳过它。
    """
    workspace = Path(config.workspace)
    base = Path(state_dir) if state_dir else workspace / ".mini-harness"
    state = base / "sessions" / session_id if session_id else base
    state.mkdir(parents=True, exist_ok=True)

    log = LogStore(state / "session.jsonl")
    shell = detect_shell()
    registry: ToolRegistry = default_registry(shell)

    settings = Settings.load(config.settings_path)
    if answerer is None:
        answerer = AutoApprove()
    approval = Approval(
        log=log,
        answerers=[SettingsAnswerer(settings), answerer],
        policy=approval_policy,
    )

    pipeline = ToolPipeline(
        registry=registry,
        approval=approval,
        workspace=workspace,
        budgets=budgets,
        shell=shell,
    )

    # 卡 5：todo 工具把清单写进事件日志（不是内存），所以崩溃后能重建
    agent_ref: list = [None]
    pipeline.context.extra = {
        **(pipeline.context.extra or {}),
        "todo_sink": lambda items: log.append("todo_update", {"items": items}),
        "jobs": JobManager(state / "jobs"),
        "asker": asker,
        "tool_timeout_s": config.tool_timeout_s,
        "skills": SkillIndex(config.workspace / "skills"),
        "skill_sink": lambda name, body: setattr(
            agent_ref[0], "_turn_skills", f"--- skill: {name} ---\n{body}"
        ),
    }

    doc = DocStore(
        workspace=workspace,
        max_bytes=config.doc_max_bytes,
        include_home_notes=config.include_home_notes,
    )
    memory = MemoryManager(doc=doc, doc_mode=config.doc_mode)

    model = llm or OpenAICompatLLM(
        base_url=config.base_url,
        api_key=config.api_key,
        model=config.model,
    )
    compactor = Compactor(config=config, log=log, llm=model)
    tracer = Tracer(path=state / "traces" / f"{config.run_id}.jsonl", run_id=config.run_id)
    # 评审 B10：restart_after 必须真的接上，设计 M7.1 要求 ["bash"]。
    guard = RepeatGuard(restart_after=("bash",))

    loop = AgentLoop(
        config=config,
        log=log,
        llm=model,
        registry=registry,
        pipeline=pipeline,
        approval=approval,
        memory=memory,
        compactor=compactor,
        tracer=tracer,
        guard=guard,
        on_text=on_text,
    )
    agent_ref[0] = loop
    return loop
