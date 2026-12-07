"""工具层核心：类型、注册表、三段式管线、spill。

管线顺序：审批 gate -> 执行（异常收敛）-> spill -> 截断 -> tool_result。
不变量：execute_batch 返回与入参等长，每条 call 都有一条结果。
"""
from __future__ import annotations

import fnmatch
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..approval import Approval
from ..log import estimate_text_tokens
from ..plan import plan_allows, tool_is_write
from ..hooks import blocking_reason, notices as hook_notices, run_hooks
from ..runtime import ToolCall
from ..shell import Shell

SPILL_TOKEN_BUDGET = 8_000   # 卡 37：按 token 预算决定是否落盘，不再看字符数
SPILL_HEAD = 2_000
SPILL_TAIL = 2_000
# 卡 47：子 agent 只拿只读工具（对齐 deck 说明与 DSH depth 思路）。
# 没有 task/team，因此子 agent 无法再派孙 agent —— 深度天然是 1。
SUBAGENT_TOOLS: tuple[str, ...] = ("read", "grep", "glob", "ls")


def spill_text(text: str, call_id: str, ctx: ToolContext) -> str:
    """卡 28：把超大输出写到 <state>/spill/<call_id>.txt，返回头尾摘要。

    必须在"按工具预算截断"之前调用，否则原文已经被砍到 20k，
    落盘的就只是被砍过的版本。
    """
    if estimate_text_tokens(text) <= SPILL_TOKEN_BUDGET:
        return text
    spill_dir = ctx.services.spill_dir
    if spill_dir is None:
        return text
    directory = Path(spill_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{call_id}.txt"
    target.write_text(text, encoding="utf-8")
    lines = text.count(chr(10)) + 1
    return (
        f"[output spilled: {len(text)} chars, {lines} lines -> {target}]\n"
        f"--- head ---\n{text[:SPILL_HEAD]}\n"
        f"--- tail ---\n{text[-SPILL_TAIL:]}\n"
        f"Use the read tool with offset/limit to page through the full file."
    )


def _spill_if_large(result: ToolResult, ctx: ToolContext) -> ToolResult:
    """卡 28：输出过大就落盘，只把头尾塞回上下文。"""
    content = result.content or ""
    if estimate_text_tokens(content) <= SPILL_TOKEN_BUDGET:
        return result
    spill_dir = ctx.services.spill_dir
    if spill_dir is None:
        return result
    directory = Path(spill_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{result.call_id}.txt"
    target.write_text(content, encoding="utf-8")
    lines = content.count(chr(10)) + 1
    summary = (
        f"[output spilled: {len(content)} chars, {lines} lines -> {target}]\n"
        f"--- head ---\n{content[:SPILL_HEAD]}\n"
        f"--- tail ---\n{content[-SPILL_TAIL:]}\n"
        f"Use the read tool with offset/limit to page through the full file."
    )
    return ToolResult(
        call_id=result.call_id,
        name=result.name,
        content=summary,
        is_error=result.is_error,
        duration_ms=result.duration_ms,
        truncated=True,
    )

SENSITIVE_PATTERNS = (".env", "*.pem", "*.key", ".ssh/**", "**/.ssh/**", "id_rsa", "*id_rsa*")


def is_sensitive(relative: str) -> bool:
    """读这类路径要审批：密钥、凭据、.ssh。"""
    relative = relative.replace("\\", "/")
    while relative.startswith("./"):
        relative = relative[2:]
    relative = relative.lstrip("/")
    name = relative.rsplit("/", 1)[-1]
    for pattern in SENSITIVE_PATTERNS:
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(name, pattern):
            return True
    return False


DEFAULT_BUDGETS = {
    "read": 30_000,
    "grep": 20_000,
    "bash": 30_000,
    "write": 2_000,
    "edit": 2_000,
}

WRITE_LOCK = threading.Lock()

SIDE_EFFECT_TOOLS = {
    "write", "edit", "apply_patch", "bash", "bash_bg", "job_kill", "present", "board",
}


class ToolError(Exception):
    """预期的工具失败：转成 is_error=True 的结果返回给模型，不向上抛。"""


@dataclass
class ToolSpec:
    name: str
    description: str
    risk: str  # read | write | danger
    handler: Callable[[dict[str, Any], "ToolContext"], str]
    # 手写 JSON schema；有 args_model 时被 model_json_schema() 取代。
    parameters: dict[str, Any] | None = None
    # 可选：pydantic 参数模型。提供时，schema 由 model_json_schema() 生成、
    # 入参在 handler 前校验并做类型收敛；校验失败返回 is_error 给模型。
    args_model: Any = None


@dataclass
class ToolContext:
    workspace: Path
    services: Any = None  # Services；独立管线（测试）里为 None，用 __post_init__ 兜底

    # 取消信号：跑长命令的工具要自己轮询它（P0-2）。
    # 必须放在所有无默认值字段之后，否则 dataclass 报错。
    cancel: Any = None

    def __post_init__(self) -> None:
        if self.services is None:
            from ..services import Services

            self.services = Services()

    @property
    def shell(self) -> Shell | None:
        return self.services.shell if self.services else None


@dataclass
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool
    truncated: bool = False
    duration_ms: int = 0

    def as_payload(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "name": self.name,
            "content": self.content,
            "is_error": self.is_error,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
        }


# --------------------------------------------------------------------------- #
# 截断（统一在 post 阶段，不写进工具内部）
# --------------------------------------------------------------------------- #


def truncate(content: str, budget: int) -> tuple[str, bool]:
    if len(content) <= budget:
        return content, False
    head = int(budget * 0.6)
    tail = max(0, budget - head - 40)
    omitted = len(content) - head - tail
    marker = f"\n...[truncated {omitted} chars]...\n"
    return content[:head] + marker + (content[-tail:] if tail else ""), True


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #


class UnknownToolError(KeyError):
    pass


class ToolRegistry:
    def __init__(self, shell: Shell | None = None) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self.shell = shell

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"tool already registered: {spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._specs[name]
        except KeyError as exc:
            raise UnknownToolError(name) from exc

    def names(self) -> list[str]:
        return sorted(self._specs)

    def restrict(self, names: tuple[str, ...]) -> None:
        """只保留给定工具。子 agent 用：只读委派，同时天然禁止再递归委派。"""
        keep = set(names)
        self._specs = {name: spec for name, spec in self._specs.items() if name in keep}

    def schemas(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for spec in self._specs.values():
            if spec.args_model is not None:
                parameters = spec.args_model.model_json_schema()
            elif spec.parameters is not None:
                parameters = spec.parameters
            else:
                parameters = {"type": "object", "properties": {}}
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": parameters,
                    },
                }
            )
        return out


# --------------------------------------------------------------------------- #
# 管线
# --------------------------------------------------------------------------- #


class ToolPipeline:
    def __init__(
        self,
        registry: ToolRegistry,
        approval: Approval,
        workspace: Path,
        budgets: dict[str, int] | None = None,
        shell: Shell | None = None,
    ) -> None:
        self.registry = registry
        self.approval = approval
        # 单一来源：registry 上记着这个工具集属于哪个 shell，pipeline 直接沿用
        self.shell = shell if shell is not None else getattr(registry, "shell", None)
        self.context = ToolContext(workspace=Path(workspace).resolve())
        # 独立管线（测试）没有完整 Services，但 shell 必须可用
        self.context.services.shell = self.shell
        self.budgets = {**DEFAULT_BUDGETS, **(budgets or {})}
        self.log: Any = None  # 由 loop 注入，用于把 trace 落盘

    READ_ONLY_PARALLEL = {"read", "grep", "glob", "ls", "job_output", "job_list"}

    def _cancelled_result(self, call: ToolCall) -> ToolResult:
        return ToolResult(
            call_id=call.call_id,
            name=call.name,
            content="cancelled",
            is_error=True,
            duration_ms=0,
        )

    def _cancel_set(self) -> bool:
        cancel = getattr(self.context, "cancel", None)
        return bool(cancel is not None and cancel.is_set())

    def execute_batch(self, calls: list[ToolCall], agent_key: str = "agent") -> list[ToolResult]:
        # 同一步里的只读工具可以并行：它们不改状态，顺序无关。
        # 写类工具保持串行，避免并发写同一文件。
        if len(calls) > 1 and all(call.name in self.READ_ONLY_PARALLEL for call in calls):
            from ..concurrency import map_parallel

            raw = map_parallel(
                lambda call: (
                    self._cancelled_result(call)
                    if self._cancel_set()
                    else self._execute_one(call, agent_key)
                ),
                calls,
                max_workers=4,
            )
            results = []
            for call, item in zip(calls, raw):
                if isinstance(item, ToolResult):
                    results.append(item)
                else:
                    results.append(
                        ToolResult(
                            call_id=call.call_id,
                            name=call.name,
                            content=f"{type(item).__name__}: {item}",
                            is_error=True,
                            duration_ms=0,
                        )
                    )
        else:
            results = []
            for call in calls:
                if self._cancel_set():
                    # 已取消：仍为每个 call 产出 result，否则下一轮消息不成对
                    results.append(self._cancelled_result(call))
                    continue
                results.append(self._execute_one(call, agent_key))
        # 不变量（对应详细设计 M3.3）。用 raise 而不是 assert：
        # `python -O` 会把 assert 全部去掉，关键不变量不能靠它守。
        if len(results) != len(calls):
            raise RuntimeError(
                f"tool batch drifted: {len(calls)} calls -> {len(results)} results"
            )
        if [r.call_id for r in results] != [c.call_id for c in calls]:
            raise RuntimeError("tool batch drifted: call_id order changed")
        if len({r.call_id for r in results}) != len(results):
            raise RuntimeError("tool batch produced duplicate call_ids")
        # 卡 28：超大输出落盘，避免一次工具调用把上下文打爆
        return [_spill_if_large(result, self.context) for result in results]

    # ---------- 单个 ----------

    def _invalidate_stale_receipts(self) -> list[str]:
        """45-6：bash 能绕过 write 护栏，所以跑完要核对读凭据。"""
        from .paths import fingerprint

        receipts = self.context.services.read_receipts or {}
        stale: list[str] = []
        for relative, recorded in list(receipts.items()):
            candidate = Path(relative)
            if not candidate.is_absolute():
                candidate = self.context.workspace / candidate
            current = fingerprint(candidate) if candidate.is_file() else None
            if current != recorded:
                stale.append(relative)
                receipts.pop(relative, None)
                self.context.services.stale_reads.add(relative)
        return stale

    def _intent_targets(self, name: str, arguments: dict[str, Any]) -> dict[str, str]:
        from .paths import fingerprint, safe_path

        if name == "memory":
            # forget 会改 AGENTS.md 与 archive，崩溃后要能报"可能已改"
            if (arguments or {}).get("action") != "forget":
                return {}
            targets = {}
            for candidate in ("AGENTS.md", "AGENTS.archive.md"):
                path = self.context.workspace / candidate
                if path.is_file():
                    targets[str(path)] = fingerprint(path)["sha256"]
            return targets
        if name not in {"write", "edit", "apply_patch"}:
            return {}

        raw = (arguments or {}).get("path")
        if not isinstance(raw, str) or not raw:
            return {}
        try:
            path = safe_path(self.context.workspace, raw)
        except Exception:  # noqa: BLE001
            return {}
        if not path.is_file():
            return {}
        return {str(path): fingerprint(path)["sha256"]}

    def _execute_one(self, call: ToolCall, agent_key: str) -> ToolResult:
        started = time.perf_counter()

        def done(content: str, is_error: bool, truncated: bool = False) -> ToolResult:
            return ToolResult(
                call_id=call.call_id,
                name=call.name,
                content=content,
                is_error=is_error,
                truncated=truncated,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        try:
            spec = self.registry.get(call.name)
        except UnknownToolError:
            known = ", ".join(self.registry.names()) or "(none)"
            return done(f"unknown tool: {call.name}. available: {known}", True)

        # 参数校验（pydantic）：schema 与校验一体，类型错/缺必填在这里拦，
        # 转成 is_error 文本回给模型，而不是抛原生异常。
        arguments = call.arguments
        if spec.args_model is not None:
            if not isinstance(arguments, dict):
                return done("arguments must be a JSON object", True)
            try:
                validated = spec.args_model.model_validate(arguments)
                arguments = validated.model_dump()
            except Exception as exc:  # noqa: BLE001 —— 任何校验失败都收敛成工具错误
                return done(f"invalid arguments: {exc}", True)

        # 卡 35：plan mode 下只允许只读工具
        plan = self.context.services.plan
        if plan is not None and plan.active and not plan_allows(spec.name, arguments):
            return done(f"plan mode: {spec.name} 是写操作，先产出计划并用 /ok 批准", True)

        # ① 审批 gate（risk + 写操作判据，两者取并集）
        needs_approval = spec.risk != "read" or tool_is_write(spec.name, arguments)
        if not needs_approval and spec.name == "read":
            candidate = str(arguments.get("path") or "")
            if is_sensitive(candidate):
                needs_approval = True
        if needs_approval:
            outcome = self.approval.request(
                tool_name=call.name,
                call_id=call.call_id,
                arguments=arguments,
                reason=f"risk={spec.risk}",
            )
            if outcome != "allowed-once":
                return done(f"not approved (outcome={outcome}); operation skipped", True)

        # 卡 31：pre_tool hook 可以拒绝
        hooks = self.context.services.hooks or {}
        notice = self.context.services.hook_notice
        if hooks.get("pre_tool"):
            outcomes = run_hooks(
                hooks["pre_tool"],
                {"event": "pre_tool", "tool": call.name, "arguments": arguments,
                 "workspace": str(self.context.workspace)},
                cwd=self.context.workspace,
            )
            if notice is not None:
                for text in hook_notices(outcomes):
                    notice(text)
            blocked = blocking_reason(outcomes)
            if blocked is not None:
                return done(f"rejected by hook: {blocked}", True)

        # 卡 36：副作用前写 intent（含目标文件当前 hash），崩溃后可判断"是否已生效"
        if spec.name in SIDE_EFFECT_TOOLS:
            log = self.context.services.log
            if log is not None:
                log.append(
                    "tool_intent",
                    {
                        "call_id": call.call_id,
                        "name": spec.name,
                        "targets": self._intent_targets(spec.name, arguments),
                    },
                )

        # ② 执行 + 异常收敛
        try:
            if tool_is_write(spec.name, arguments):
                # 卡 43：同一 workspace 的写操作串行，避免两个任务把文件写花
                with WRITE_LOCK:
                    raw = spec.handler(arguments, self.context)
            else:
                raw = spec.handler(arguments, self.context)
            is_error = False
            if spec.name in {"bash", "bash_bg"}:
                stale = self._invalidate_stale_receipts()
                if stale:
                    raw = (
                        f"{raw}\n[shell modified: {', '.join(stale)}; "
                        "read receipts invalidated, re-read before editing]"
                    )
        except ToolError as exc:
            raw, is_error = str(exc), True
        except Exception as exc:  # noqa: BLE001 —— 工具内部异常不能逃出管线
            raw, is_error = f"{type(exc).__name__}: {exc}", True

        # 卡 31：post_tool 只记录，不影响结果
        if hooks.get("post_tool"):
            outcomes = run_hooks(
                hooks["post_tool"],
                {"event": "post_tool", "tool": call.name, "arguments": call.arguments,
                 "is_error": is_error, "output": str(raw)[:2000]},
                cwd=self.context.workspace,
            )
            if notice is not None:
                for text in hook_notices(outcomes):
                    notice(text)

        # ③ post：先 spill 再截断（顺序反了就只能落盘被砍过的版本）
        budget = self.budgets.get(spec.name, 20_000)
        content, truncated = truncate(
            spill_text(str(raw), call.call_id, self.context), budget
        )
        return done(content, is_error, truncated)
