"""M3：工具层。注册表 + 三段式管线 + 5 个内置工具。

管线顺序（对应详细设计 M3）：

    tool_call
      → ① 审批 gate（写/危险工具）
      → ② execute（异常收敛成 is_error）
      → ③ post：统一截断
      → tool_result

不变量：`execute_batch` 返回的列表与入参 calls 等长，每个 call 必有一条结果。
被拒绝、未知工具、超时、异常——全部产出 is_error=True 的结果。
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .approval import Approval
from . import patch as patches
from .boundary import clean_env
from .hooks import blocking_reason, notices as hook_notices, run_hooks
from .runtime import ToolCall
from .shell import Shell, shell_hint

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".mini-harness",
}

# 卡 1：命中这些模式时 read 也需要审批（凭据不该被"只读工具"顺手读走）
SPILL_THRESHOLD = 30_000   # 字符
SPILL_HEAD = 2_000
SPILL_TAIL = 2_000


def spill_text(text: str, call_id: str, ctx: ToolContext) -> str:
    """卡 28：把超大输出写到 <state>/spill/<call_id>.txt，返回头尾摘要。

    必须在"按工具预算截断"之前调用，否则原文已经被砍到 20k，
    落盘的就只是被砍过的版本。
    """
    if len(text) <= SPILL_THRESHOLD:
        return text
    spill_dir = (ctx.extra or {}).get("spill_dir")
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
    if len(content) <= SPILL_THRESHOLD:
        return result
    spill_dir = (ctx.extra or {}).get("spill_dir")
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


TODO_STATUSES = ("pending", "doing", "done")


def render_todos(items: list[dict[str, Any]]) -> str:
    marks = {"pending": "[ ]", "doing": "[~]", "done": "[x]"}
    lines = [f"{marks.get(item['status'], '[?]')} {item['text']}" for item in items]
    done = sum(1 for item in items if item["status"] == "done")
    return "\n".join(lines) + f"\n({done}/{len(items)} done)"


SENSITIVE_PATTERNS = (".env", "*.pem", "*.key", ".ssh/**", "**/.ssh/**", "id_rsa", "id_ed25519")


def fingerprint(path: Path) -> dict[str, Any]:
    """mtime + size + sha256：三个一起才能可靠判断"读完之后被外部改过"。"""
    stat = path.stat()
    return {
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def require_fresh_read(ctx: ToolContext, path: Path, relative: str) -> None:
    """卡 8：write/edit 前必须"读过且没变"。"""
    if not path.exists():
        return
    receipts = (ctx.extra or {}).get("read_receipts") or {}
    recorded = receipts.get(relative)
    if recorded is None:
        raise ToolError(
            f"refusing to modify {relative}: read it first "
            "(the file exists and this session never read it)"
        )
    if fingerprint(path) != recorded:
        raise ToolError(
            f"refusing to modify {relative}: it changed on disk since it was read "
            "(mtime/size/sha256 differ); read it again before editing"
        )


def is_sensitive(relative: str) -> bool:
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


class ToolError(Exception):
    """预期的工具失败：转成 is_error=True 的结果返回给模型，不向上抛。"""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    risk: str  # read | write | danger
    handler: Callable[[dict[str, Any], "ToolContext"], str]


@dataclass
class ToolContext:
    workspace: Path
    extra: dict[str, Any] | None = None

    @property
    def shell(self) -> Shell | None:
        return (self.extra or {}).get("shell")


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

    def schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                },
            }
            for spec in self._specs.values()
        ]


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
        self.context = ToolContext(
            workspace=Path(workspace).resolve(),
            extra={"shell": self.shell} if self.shell is not None else {},
        )
        self.budgets = {**DEFAULT_BUDGETS, **(budgets or {})}
        self.log: Any = None  # 由 loop 注入，用于把 trace 落盘

    READ_ONLY_PARALLEL = {"read", "grep", "glob", "ls", "job_output", "job_list"}

    def execute_batch(self, calls: list[ToolCall], agent_key: str = "agent") -> list[ToolResult]:
        # 同一步里的只读工具可以并行：它们不改状态，顺序无关。
        # 写类工具保持串行，避免并发写同一文件。
        if len(calls) > 1 and all(call.name in self.READ_ONLY_PARALLEL for call in calls):
            from .concurrency import map_parallel

            raw = map_parallel(
                lambda call: self._execute_one(call, agent_key), calls, max_workers=4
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
            results = [self._execute_one(call, agent_key) for call in calls]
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

        # ① 审批 gate
        needs_approval = spec.risk != "read"
        if not needs_approval and spec.name == "read":
            candidate = str(call.arguments.get("path") or "")
            if is_sensitive(candidate):
                needs_approval = True
        if needs_approval:
            outcome = self.approval.request(
                tool_name=call.name,
                call_id=call.call_id,
                arguments=call.arguments,
                reason=f"risk={spec.risk}",
            )
            if outcome != "allowed-once":
                return done(f"not approved (outcome={outcome}); operation skipped", True)

        # 卡 31：pre_tool hook 可以拒绝
        hooks = (self.context.extra or {}).get("hooks") or {}
        notice = (self.context.extra or {}).get("hook_notice")
        if hooks.get("pre_tool"):
            outcomes = run_hooks(
                hooks["pre_tool"],
                {"event": "pre_tool", "tool": call.name, "arguments": call.arguments,
                 "workspace": str(self.context.workspace)},
                cwd=self.context.workspace,
            )
            if notice is not None:
                for text in hook_notices(outcomes):
                    notice(text)
            blocked = blocking_reason(outcomes)
            if blocked is not None:
                return done(f"rejected by hook: {blocked}", True)

        # ② 执行 + 异常收敛
        try:
            raw = spec.handler(call.arguments, self.context)
            is_error = False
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


# --------------------------------------------------------------------------- #
# 路径安全
# --------------------------------------------------------------------------- #


def safe_path(workspace: Path, raw: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise ToolError("path must be a non-empty string")
    # 根目录也必须 resolve：Windows 上临时目录可能是 8.3 短名（RUNNER~1），
    # 而子路径 resolve 后是长名（runneradmin），直接 relative_to 会失败。
    root = Path(workspace).resolve()
    candidate = (root / raw).resolve()
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise ToolError(
            f"path escapes workspace: {raw!r}; allowed root is {root}"
        ) from exc
    # R3：状态目录是审计证据，被测者不能写。这里硬拒绝，不看审批策略。
    if relative.parts and relative.parts[0] == ".mini-harness":
        raise ToolError(
            "refuse to touch .mini-harness/: it holds the audit log and is not part of the workspace"
        )
    return candidate


# --------------------------------------------------------------------------- #
# 5 个内置工具
# --------------------------------------------------------------------------- #


def _read(args: dict[str, Any], ctx: ToolContext) -> str:
    path = safe_path(ctx.workspace, args.get("path"))
    offset = int(args.get("offset", 1) or 1)
    limit = int(args.get("limit", 2000) or 2000)
    if offset < 1:
        raise ToolError("offset must be >= 1")
    if not path.exists():
        parent = path.parent
        siblings = sorted(p.name for p in parent.iterdir())[:10] if parent.is_dir() else []
        raise ToolError(
            f"file not found: {args.get('path')}"
            + (f"; siblings: {siblings}" if siblings else "")
        )
    if not path.is_file():
        raise ToolError(f"not a regular file: {args.get('path')}")

    raw = path.read_bytes()
    if b"\x00" in raw[:8192]:
        raise ToolError(f"binary file, {len(raw)} bytes; not readable as text")

    # Windows 编辑器常带 BOM：utf-8-sig 会剥掉它，否则模型会看到一个 \ufeff 开头。
    text = raw.decode("utf-8-sig", errors="replace")
    lines = text.splitlines()
    window = lines[offset - 1 : offset - 1 + limit]
    if not window:
        raise ToolError(f"offset {offset} beyond end of file ({len(lines)} lines)")
    relative = str(args.get("path") or "")
    ctx.extra.setdefault("read_receipts", {})[relative] = fingerprint(path)
    body = "\n".join(f"{offset + i:6}\u2192{line}" for i, line in enumerate(window))
    remaining = len(lines) - (offset - 1 + len(window))
    if remaining > 0:
        body += f"\n... {remaining} more lines; use offset={offset + len(window)}"
    return body


def _write(args: dict[str, Any], ctx: ToolContext) -> str:
    path = safe_path(ctx.workspace, args.get("path"))
    content = args.get("content")
    if not isinstance(content, str):
        raise ToolError("content must be a string")
    if path.exists() and path.is_file() and path.stat().st_size > 1_000_000:
        head = path.read_bytes()[:1024]
        if b"\x00" in head:
            raise ToolError("refuse to overwrite a >1MB binary file")
    require_fresh_read(ctx, path, str(args.get("path") or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    # 写 bytes：绕开文本模式在 Windows 上把 \n 翻译成 \r\n。
    path.write_bytes(content.encode("utf-8"))
    return f"wrote {len(content.encode('utf-8'))} bytes to {args.get('path')}"


def _edit(args: dict[str, Any], ctx: ToolContext) -> str:
    path = safe_path(ctx.workspace, args.get("path"))
    old = args.get("old_string")
    new = args.get("new_string")
    replace_all = bool(args.get("replace_all", False))
    if not isinstance(old, str) or not isinstance(new, str):
        raise ToolError("old_string and new_string must be strings")
    if old == new:
        raise ToolError("old_string and new_string are identical; nothing to do")
    if not path.is_file():
        raise ToolError(f"file not found: {args.get('path')}")

    require_fresh_read(ctx, path, str(args.get("path") or ""))
    raw = path.read_bytes()
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="replace")
    original_eol = "\r\n" if "\r\n" in text else "\n"

    # 评审死穴 3：匹配在 \n 归一化视图上做，写回时恢复原换行符。
    # 之前 read_text/write_text 会把 LF 文件整体改写成 CRLF，等于每次 edit 都在
    # 重写整个文件的换行 —— git diff 全变，基于 diff 的判分全部失真。
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    old_norm = old.replace("\r\n", "\n")
    new_norm = new.replace("\r\n", "\n")

    count = normalized.count(old_norm)
    if count == 0:
        hint = difflib.get_close_matches(
            old_norm.splitlines()[0] if old_norm else "", normalized.splitlines(), n=3
        )
        raise ToolError(
            "old_string not found in file"
            + (f"; closest lines: {hint}" if hint else "")
        )
    if count > 1 and not replace_all:
        raise ToolError(
            f"old_string appears {count} times; provide a longer unique string "
            "or set replace_all=true"
        )

    updated = (
        normalized.replace(old_norm, new_norm)
        if replace_all
        else normalized.replace(old_norm, new_norm, 1)
    )
    output = updated if original_eol == "\n" else updated.replace("\n", original_eol)
    data = output.encode("utf-8")
    if had_bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return f"replaced {count if replace_all else 1} occurrence(s) in {args.get('path')}"


MAX_GREP_FILE_BYTES = 1_000_000


def _gitignore_patterns(root: Path) -> list[str]:
    path = root / ".gitignore"
    if not path.is_file():
        return []
    patterns: list[str] = []
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        patterns.append(line.rstrip("/"))
    return patterns


def _ignored(relative: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    name = relative.rsplit("/", 1)[-1]
    for pattern in patterns:
        if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(name, pattern):
            return True
        if fnmatch.fnmatch(relative, pattern + "/*"):
            return True
    return False


def _grep_with_ripgrep(pattern: str, root: Path, include: str | None) -> str | None:
    """有 rg 就用 rg（它懂 .gitignore、快得多）；没有就返回 None 走 Python 实现。"""
    import shutil as _shutil

    binary = _shutil.which("rg")
    if binary is None:
        return None
    command = [binary, "--no-heading", "--line-number", "--color", "never", "--max-columns", "400"]
    if include:
        command += ["--glob", include]
    command += [pattern, str(root)]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=30, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode not in (0, 1):
        return None  # 正则语法错误等，交给 Python 实现报出准确信息
    output = (completed.stdout or "").strip()
    return output or "no matches"


def _grep(args: dict[str, Any], ctx: ToolContext) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ToolError("pattern must be a non-empty string")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ToolError(f"invalid regex: {exc}") from exc

    root = safe_path(ctx.workspace, args.get("path") or ".")
    include = args.get("include")
    limit = int(args.get("limit", 250) or 250)
    if not root.exists():
        raise ToolError(f"path not found: {args.get('path')}")

    if root.is_dir():
        via_rg = _grep_with_ripgrep(pattern, root, include if isinstance(include, str) else None)
        if via_rg is not None:
            return via_rg

    ignore_patterns = _gitignore_patterns(ctx.workspace)
    matches: list[str] = []
    total = 0
    files = [root] if root.is_file() else sorted(root.rglob("*"))
    for path in files:
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(ctx.workspace).parts):
            continue
        relative = str(path.relative_to(ctx.workspace)).replace("\\", "/")
        if _ignored(relative, ignore_patterns):
            continue
        if include and not fnmatch.fnmatch(path.name, include):
            continue
        try:
            if path.stat().st_size > MAX_GREP_FILE_BYTES:
                continue  # 大文件跳过：宁可漏，不要卡
        except OSError:
            continue
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if b"\x00" in text[:1024].encode("utf-8", errors="ignore"):
            continue
        rel = path.relative_to(ctx.workspace).as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            if compiled.search(line):
                total += 1
                if len(matches) < limit:
                    matches.append(f"{rel}:{lineno}:{line}")

    if total == 0:
        # 评审 B5：「文件里没有这个词」是成功的信息，不是错误。
        # 标成 is_error 会让模型以为工具用错了，换个姿势再 grep 一次，白烧 step。
        return f"no matches for {pattern!r} in {args.get('path') or '.'}"
    body = "\n".join(matches)
    if total > len(matches):
        body += f"\n... showing {len(matches)} of {total} matches; narrow the pattern or include"
    return body


def _decode_output(raw: bytes | str | None) -> str:
    """子进程输出解码：先 utf-8，再 gbk（中文 Windows 的 cmd 输出），最后兜底。"""
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _kill_tree(proc: subprocess.Popen) -> None:
    """杀掉整个进程组——只杀父进程会留下孙子进程。"""
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
    except (ProcessLookupError, OSError):
        proc.kill()


def _team(args: dict[str, Any], ctx: ToolContext) -> str:
    """并发跑多个子 agent，按输入顺序汇总。"""
    raw = args.get("tasks")
    if not isinstance(raw, list) or not raw:
        raise ToolError("tasks must be a non-empty list of descriptions")
    descriptions: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            descriptions.append(item.strip())
        elif isinstance(item, dict) and str(item.get("description") or "").strip():
            descriptions.append(str(item["description"]).strip())
        else:
            raise ToolError("each task must be a string or {description}")
    if len(descriptions) > 8:
        raise ToolError("at most 8 tasks at a time; split them into batches")

    factory = (ctx.extra or {}).get("team")
    if factory is None:
        raise ToolError("team execution is not available in this workspace")
    max_steps = int(args.get("max_steps") or 12)
    max_steps = max(1, min(max_steps, 40))

    results = factory(descriptions, max_steps)
    sink = (ctx.extra or {}).get("subagent_sink")

    blocks: list[str] = []
    failed = 0
    for index, result in enumerate(results, start=1):
        if isinstance(result, Exception):  # 池里抛出来的
            failed += 1
            blocks.append(f"[{index}] failed: {type(result).__name__}: {result}")
            continue
        if sink is not None:
            sink(result)
        if result.error:
            failed += 1
        status = "error" if result.error else ("truncated" if result.truncated else "ok")
        body = (result.text or "").strip() or "(no text)"
        blocks.append(
            f"[{index}] subagent {result.id} · {result.steps} steps · {status}\n{body}"
        )
    header = f"ran {len(results)} subagents in parallel ({failed} failed)"
    return header + "\n\n" + "\n\n".join(blocks)


def _task(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 20：把一段任务丢给子 agent，只拿回最终文本。"""
    description = args.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ToolError("description must be a non-empty string")
    factory = (ctx.extra or {}).get("subagent")
    if factory is None:
        raise ToolError("subagents are not available in this workspace")
    max_steps = int(args.get("max_steps") or 12)
    max_steps = max(1, min(max_steps, 40))

    result = factory(description, max_steps)
    sink = (ctx.extra or {}).get("subagent_sink")
    if sink is not None:
        sink(result)
    if result.error:
        raise ToolError(f"subagent {result.id} failed: {result.error}")
    text = (result.text or "").strip() or "(subagent returned no text)"
    if result.truncated:
        text += f"\n[truncated: subagent hit its {max_steps}-step budget]"
    return f"[subagent {result.id} · {result.steps} steps · {result.reason}]\n{text}"


def _skill(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 19：list 只给 name+description；load 交给本轮上下文（不进历史）。"""
    index = (ctx.extra or {}).get("skills")
    if index is None:
        raise ToolError("skills are not available in this workspace")
    action = str(args.get("action") or "list")
    if action == "list":
        skills = index.list()
        if not skills:
            return "no skills available"
        return "\n".join(f"{item.name}: {item.description}" for item in skills)
    if action != "load":
        raise ToolError("action must be list or load")
    name = str(args.get("name") or "")
    if not name:
        raise ToolError("name is required for load")
    try:
        body = index.load(name)
    except KeyError:
        available = ", ".join(item.name for item in index.list()) or "(none)"
        raise ToolError(f"unknown skill {name!r}; available: {available}") from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    sink = (ctx.extra or {}).get("skill_sink")
    if sink is not None:
        sink(name, body)
    return f"loaded skill {name} ({len(body)} chars); its content is now in context"


def _ask_user(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 13：向人提问。没有交互通道时明确返回 unavailable，让模型自己继续。"""
    question = args.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ToolError("question must be a non-empty string")
    options = args.get("options") or []
    if not isinstance(options, list):
        raise ToolError("options must be a list of strings")
    asker = (ctx.extra or {}).get("asker")
    if asker is None:
        return (
            "unavailable: no interactive channel in this mode "
            "(non-interactive run); proceed with your best judgement"
        )
    try:
        answer = asker(question, [str(option) for option in options])
    except Exception as exc:  # noqa: BLE001 —— 提问失败不该炸掉主循环
        return f"unavailable: {type(exc).__name__}: {exc}"
    if answer is None:
        return "unavailable: the user did not answer"
    return f"user answered: {answer}"


def _jobs(ctx: ToolContext):
    manager = (ctx.extra or {}).get("jobs")
    if manager is None:
        raise ToolError("background jobs are not available in this workspace")
    return manager


def _bash_bg(args: dict[str, Any], ctx: ToolContext) -> str:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string")
    shell = ctx.shell
    if shell is None:
        raise ToolError("no shell configured for this workspace")
    hint = shell_hint(shell, command)
    if hint is not None:
        raise ToolError(hint)
    timeout_s = float((ctx.extra or {}).get("tool_timeout_s") or 120.0)
    job = _jobs(ctx).start(shell, command, ctx.workspace, timeout_s=timeout_s)
    return f"started {job.id} pid={job.pid} log=jobs/{job.log_path.name}"


def _job_output(args: dict[str, Any], ctx: ToolContext) -> str:
    job_id = str(args.get("job_id") or "")
    if not job_id:
        raise ToolError("job_id is required")
    offset = int(args.get("offset", 0) or 0)
    result = _jobs(ctx).output(job_id, offset)
    if not result.get("ok"):
        raise ToolError(result.get("error", "job not found"))
    header = f"[{result['status']}] next_offset={result['next_offset']}"
    if result.get("truncated"):
        header += " (truncated to last 2MB)"
    text = result.get("text") or ""
    return header + ("\n" + text if text else "\n(no new output)")


def _job_list(args: dict[str, Any], ctx: ToolContext) -> str:
    rows = _jobs(ctx).listing()
    if not rows:
        return "no background jobs"
    return "\n".join(
        f"{row['id']}  {row['status']:14s} pid={row['pid']:<7d} {row['elapsed_s']:6.1f}s  {row['command']}"
        for row in rows
    )


def _job_kill(args: dict[str, Any], ctx: ToolContext) -> str:
    job_id = str(args.get("job_id") or "")
    if not job_id:
        raise ToolError("job_id is required")
    ok, detail = _jobs(ctx).kill(job_id)
    if not ok:
        raise ToolError(f"could not kill {detail}")
    return detail


class _PipeReader:
    """后台读线程：把管道读进缓冲区。

    关键点：主流程**不等 EOF**。kill 之后如果孙进程还握着管道，
    EOF 可能永远不来——这就是原来 communicate() 卡死的原因。
    """

    def __init__(self, stream) -> None:
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self.stream = stream
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        try:
            while True:
                chunk = self.stream.read1(65536) if hasattr(self.stream, "read1") else self.stream.read(65536)
                if not chunk:
                    break
                with self._lock:
                    self._buffer.extend(chunk)
        except (ValueError, OSError):
            pass

    def snapshot(self) -> bytes:
        with self._lock:
            return bytes(self._buffer)

    def join(self, timeout: float) -> None:
        self.thread.join(timeout)


def _bash(args: dict[str, Any], ctx: ToolContext) -> str:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string")
    shell = ctx.shell
    if shell is None:
        raise ToolError("no shell configured for this workspace")
    hint = shell_hint(shell, command)
    if hint is not None:
        raise ToolError(hint)

    # 卡 15/25：硬截止来自配置，模型给的 timeout_ms 只能往小调
    ceiling = float((ctx.extra or {}).get("tool_timeout_s") or 120.0)
    timeout_ms = min(int(args.get("timeout_ms") or ceiling * 1000), int(ceiling * 1000))
    timeout_s = max(0.1, timeout_ms / 1000.0)

    popen_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(
        shell.wrap(command),
        cwd=str(ctx.workspace),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=clean_env(),  # 卡 21：子进程不该继承 *_KEY / *_TOKEN
        **popen_kwargs,
    )
    out_reader = _PipeReader(proc.stdout)
    err_reader = _PipeReader(proc.stderr)
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)

    # 只给读线程很短的收尾时间：拖下去就是在等一个可能永远不来的 EOF
    out_reader.join(0.3)
    err_reader.join(0.3)
    stdout = _decode_output(out_reader.snapshot())
    stderr = _decode_output(err_reader.snapshot())
    if timed_out:
        partial = (stdout + stderr).strip()
        raise ToolError(
            f"command timed out after {timeout_ms}ms (process group killed); "
            f"partial output:\n{partial or '(none)'}"
        )
    parts = []
    if stdout:
        parts.append(stdout.rstrip("\n"))
    if stderr:
        parts.append(f"[stderr]\n{stderr.rstrip(chr(10))}")
    body = "\n".join(parts) if parts else "(no output)"
    if proc.returncode != 0:
        raise ToolError(f"exit code {proc.returncode}\n{body}")
    return body


def _apply_patch(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 27：按 hunk 应用补丁；失败的文件一个字节都不写。"""
    text = args.get("patch")
    if not isinstance(text, str) or not text.strip():
        raise ToolError("patch must be a non-empty string")
    try:
        file_patches = patches.parse(text)
    except ValueError as exc:
        raise ToolError(f"patch 解析失败: {exc}") from None
    if not file_patches:
        raise ToolError("patch 里没有任何文件段")

    applied: list[str] = []
    for file_patch in file_patches:
        path = safe_path(ctx.workspace, file_patch.path)
        relative = str(file_patch.path)
        if file_patch.kind == "delete":
            if not path.is_file():
                raise ToolError(f"{relative}: 文件不存在，无法删除")
            require_fresh_read(ctx, path, relative)
            path.unlink()
            applied.append(f"deleted {relative}")
            continue
        if file_patch.kind == "add":
            if path.exists():
                raise ToolError(f"{relative}: 文件已存在，Add File 不能覆盖")
            content = "\n".join(hunk.new_lines for hunk in file_patch.hunks)
            if file_patch.hunks and file_patch.hunks[-1].lines:
                content += "\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode("utf-8"))
            applied.append(f"added {relative}")
            continue

        if not path.is_file():
            raise ToolError(f"{relative}: 文件不存在")
        require_fresh_read(ctx, path, relative)  # 卡 8 的规则同样适用
        original = path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            updated, hunks, fuzzy = patches.apply_to_text(original, file_patch)
        except patches.PatchError as exc:
            raise ToolError(f"补丁未应用（该文件未修改）：{exc}") from None
        path.write_bytes(updated.encode("utf-8"))
        note = "（含模糊匹配）" if fuzzy else ""
        applied.append(f"{relative}: {hunks} hunks{note}")

    return "applied:\n" + "\n".join(f"- {line}" for line in applied)


def _todo(args: dict[str, Any], ctx: ToolContext) -> str:
    raw = args.get("items")
    if not isinstance(raw, list) or not raw:
        raise ToolError("items must be a non-empty list of {text, status}")
    items: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ToolError("each item must be an object with text and status")
        text_value = str(entry.get("text") or "").strip()
        status = str(entry.get("status") or "").strip()
        if not text_value:
            raise ToolError("item text must be non-empty")
        if status not in TODO_STATUSES:
            raise ToolError(f"status must be one of {TODO_STATUSES}, got {status!r}")
        items.append({"text": text_value, "status": status})
    sink = (ctx.extra or {}).get("todo_sink")
    if sink is None:
        raise ToolError("todo is not available in this workspace")
    sink(items)  # 写进事件日志，回放时能重建
    return render_todos(items)


def _ls(args: dict[str, Any], ctx: ToolContext) -> str:
    root = safe_path(ctx.workspace, args.get("path") or ".")
    ignore = set(args.get("ignore") or [".git", ".mini-harness", "__pycache__"])
    limit = int(args.get("limit", 200) or 200)
    depth_limit = int(args.get("depth", 3) or 3)
    if not root.exists():
        raise ToolError(f"path not found: {args.get('path')}")

    lines: list[str] = []

    def walk(directory: Path, prefix: str, depth: int) -> None:
        if depth > depth_limit or len(lines) >= limit:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError as exc:
            lines.append(f"{prefix}!{exc}")
            return
        for entry in entries:
            if len(lines) >= limit:
                return
            if entry.name in ignore:
                continue
            if entry.is_dir():
                lines.append(f"{prefix}{entry.name}/")
                walk(entry, prefix + "  ", depth + 1)
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                lines.append(f"{prefix}{entry.name}  {size} B")

    walk(root, "", 1)
    body = "\n".join(lines) if lines else "(empty)"
    if len(lines) >= limit:
        body += f"\n... truncated at {limit} entries"
    return body


def _glob(args: dict[str, Any], ctx: ToolContext) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        raise ToolError("pattern must be a non-empty string")
    root = safe_path(ctx.workspace, args.get("path") or ".")
    limit = int(args.get("limit", 200) or 200)
    if not root.exists():
        raise ToolError(f"path not found: {args.get('path')}")

    matches: list[str] = []
    for path in sorted(root.glob(pattern)):
        if not path.is_file():
            continue
        try:
            relative = path.relative_to(ctx.workspace)
        except ValueError:
            continue
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        matches.append(relative.as_posix())

    if not matches:
        return f"no files match {pattern!r} under {args.get('path') or '.'}"
    body = "\n".join(matches[:limit])
    if len(matches) > limit:
        body += f"\n... showing {limit} of {len(matches)}"
    return body


# --------------------------------------------------------------------------- #
# 默认工具集
# --------------------------------------------------------------------------- #


def default_registry(
    shell: Shell | None = None, only: tuple[str, ...] | None = None
) -> ToolRegistry:
    shell_name = shell.name if shell is not None else "unknown"
    registry = ToolRegistry(shell)
    _register_all(registry, shell_name)
    if only is not None:
        # 卡 20：子 agent 只拿读类工具
        registry._specs = {name: spec for name, spec in registry._specs.items() if name in only}
    return registry


def _register_all(registry: ToolRegistry, shell_name: str) -> None:
    registry.register(
        ToolSpec(
            name="ls",
            description=(
                "List a directory tree. Each line is 'name/' for a directory or "
                "'name  N B' for a file. Prefer this over shell listing."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "."},
                    "ignore": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "names to skip",
                    },
                    "depth": {"type": "integer", "default": 3},
                    "limit": {"type": "integer", "default": 200},
                },
                "required": [],
            },
            risk="read",
            handler=_ls,
        )
    )
    registry.register(
        ToolSpec(
            name="todo",
            description=(
                "Replace the current task list. Pass every item each time. "
                "status is pending | doing | done. Use it to plan multi-step work "
                "and keep it updated as you go."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "status": {"type": "string", "enum": list(TODO_STATUSES)},
                            },
                            "required": ["text", "status"],
                        },
                    }
                },
                "required": ["items"],
            },
            risk="read",
            handler=_todo,
        )
    )
    registry.register(
        ToolSpec(
            name="glob",
            description="Find files by glob pattern (supports **). Returns relative paths.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "default": "."},
                    "limit": {"type": "integer", "default": 200},
                },
                "required": ["pattern"],
            },
            risk="read",
            handler=_glob,
        )
    )
    registry.register(
        ToolSpec(
            name="read",
            description="Read a text file with line numbers. Use offset/limit for long files.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to the workspace"},
                    "offset": {
                        "type": "integer",
                        "description": "1-based first line",
                        "default": 1,
                    },
                    "limit": {"type": "integer", "description": "Max lines", "default": 2000},
                },
                "required": ["path"],
            },
            risk="read",
            handler=_read,
        )
    )
    registry.register(
        ToolSpec(
            name="write",
            description="Create or overwrite a file with the given content.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            risk="write",
            handler=_write,
        )
    )
    registry.register(
        ToolSpec(
            name="edit",
            description=(
                "Replace an exact string in a file. "
                "old_string must be unique unless replace_all."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean", "default": False},
                },
                "required": ["path", "old_string", "new_string"],
            },
            risk="write",
            handler=_edit,
        )
    )
    registry.register(
        ToolSpec(
            name="grep",
            description="Regex search across files. Returns path:line:content.",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "default": "."},
                    "include": {"type": "string", "description": "filename glob, e.g. *.py"},
                    "limit": {"type": "integer", "default": 250},
                },
                "required": ["pattern"],
            },
            risk="read",
            handler=_grep,
        )
    )
    registry.register(
        ToolSpec(
            name="bash_bg",
            description=(
                f"Run a command through {shell_name} in the background and return a job id. "
                "Use job_output to read incremental output, job_kill to stop it."
            ),
            parameters={
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
            risk="danger",
            handler=_bash_bg,
        )
    )
    registry.register(
        ToolSpec(
            name="task",
            description=(
                "Delegate a self-contained subtask to a subagent with a fresh context. "
                "The subagent only has read/grep/glob/ls. Returns its final text only."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "max_steps": {"type": "integer", "default": 12},
                },
                "required": ["description"],
            },
            risk="read",
            handler=_task,
        )
    )
    registry.register(
        ToolSpec(
            name="apply_patch",
            description=(
                "Apply a unified-diff style patch. Format: *** Begin Patch / "
                "*** Update File: path / @@ anchor / context / -old / +new / *** End Patch. "
                "If any hunk does not match, that file is left untouched and the error "
                "reports the hunk and the nearest lines."
            ),
            parameters={
                "type": "object",
                "properties": {"patch": {"type": "string"}},
                "required": ["patch"],
            },
            risk="write",
            handler=_apply_patch,
        )
    )
    registry.register(
        ToolSpec(
            name="team",
            description=(
                "Run several subagents concurrently (bounded pool) and collect their "
                "final texts in input order. Use it when subtasks are independent."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 8,
                    },
                    "max_steps": {"type": "integer", "default": 12},
                },
                "required": ["tasks"],
            },
            risk="read",
            handler=_team,
        )
    )
    registry.register(
        ToolSpec(
            name="skill",
            description=(
                "List or load reusable skill instructions. "
                "action=list returns names and descriptions; action=load brings the body "
                "into this turn's context (single skill, max 32KB)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "load"]},
                    "name": {"type": "string"},
                },
                "required": ["action"],
            },
            risk="read",
            handler=_skill,
        )
    )
    registry.register(
        ToolSpec(
            name="ask_user",
            description=(
                "Ask the human a question when you are genuinely blocked on a decision. "
                "Provide options when the answer is a choice. In non-interactive runs "
                "this returns unavailable and you must decide yourself."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question"],
            },
            risk="read",
            handler=_ask_user,
        )
    )
    registry.register(
        ToolSpec(
            name="job_output",
            description="Read new output from a background job. Pass the previous next_offset.",
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "offset": {"type": "integer", "default": 0},
                },
                "required": ["job_id"],
            },
            risk="read",
            handler=_job_output,
        )
    )
    registry.register(
        ToolSpec(
            name="job_list",
            description="List background jobs with status, pid and elapsed time.",
            parameters={"type": "object", "properties": {}, "required": []},
            risk="read",
            handler=_job_list,
        )
    )
    registry.register(
        ToolSpec(
            name="job_kill",
            description="Kill a background job and its child processes.",
            parameters={
                "type": "object",
                "properties": {"job_id": {"type": "string"}},
                "required": ["job_id"],
            },
            risk="danger",
            handler=_job_kill,
        )
    )
    registry.register(
        ToolSpec(
            name="bash",
            description=(
                f"Run a command through {shell_name} on this host. "
                "Use for tests and git. Prefer ls/glob/read over shell listing."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_ms": {"type": "integer", "default": 60000},
                },
                "required": ["command"],
            },
            risk="danger",
            handler=_bash,
        )
    )
    return registry
