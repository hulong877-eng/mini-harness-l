"""工具层：注册式装配。

每个能力是一个 provider（providers/ 下），只暴露 `register(registry, shell_name)`。
`default_registry()` 遍历 PROVIDERS 逐个注册——加新工具不再改这里的装配中心，
只需新增一个 provider 模块并把它加进 PROVIDERS 列表。

为了向后兼容，`from mini_harness.tools import X` 依旧可用。
"""

from __future__ import annotations

from .core import (
    DEFAULT_BUDGETS,
    SENSITIVE_PATTERNS,
    SUBAGENT_TOOLS,
    ToolCall,
    ToolContext,
    ToolError,
    ToolPipeline,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    UnknownToolError,
    is_sensitive,
    spill_text,
    truncate,
)
from .paths import (
    SKIP_DIRS,
    fingerprint,
    require_fresh_read,
    safe_path,
)
from .providers import fs, meta, shell
from .providers.meta import TODO_STATUSES, render_todos

# 装配顺序无关紧要（名字唯一），但保持"文件 → shell → 元工具"的可读顺序
PROVIDERS = (fs, shell, meta)

__all__ = [
    "ToolCall",
    "ToolError",
    "ToolSpec",
    "ToolContext",
    "ToolResult",
    "UnknownToolError",
    "ToolRegistry",
    "ToolPipeline",
    "truncate",
    "DEFAULT_BUDGETS",
    "safe_path",
    "fingerprint",
    "require_fresh_read",
    "is_sensitive",
    "SENSITIVE_PATTERNS",
    "SKIP_DIRS",
    "render_todos",
    "TODO_STATUSES",
    "spill_text",
    "default_registry",
    "SUBAGENT_TOOLS",
]


def default_registry(shell=None, only: tuple[str, ...] | None = None) -> ToolRegistry:
    shell_name = shell.name if shell is not None else "unknown"
    registry = ToolRegistry(shell)
    for provider in PROVIDERS:
        provider.register(registry, shell_name)
    if only is not None:
        # 卡 20：子 agent 只拿读类工具
        registry._specs = {
            name: spec for name, spec in registry._specs.items() if name in only
        }
    return registry
