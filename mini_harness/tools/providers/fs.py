"""文件与补丁工具：read/write/edit/grep/ls/glob/apply_patch。"""
from __future__ import annotations

import difflib
import fnmatch
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from ...atomic import atomic_write_bytes
from ... import patch as patches
from ..core import ToolError, ToolContext, ToolSpec, is_sensitive
from ..paths import SKIP_DIRS, fingerprint, require_fresh_read, safe_path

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
    ctx.services.read_receipts[relative] = fingerprint(path)
    ctx.services.stale_reads.discard(relative)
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
    atomic_write_bytes(path, content.encode("utf-8"))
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
    atomic_write_bytes(path, data)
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
            atomic_write_bytes(path, content.encode("utf-8"))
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
        atomic_write_bytes(path, updated.encode("utf-8"))
        note = "（含模糊匹配）" if fuzzy else ""
        applied.append(f"{relative}: {hunks} hunks{note}")

    return "applied:\n" + "\n".join(f"- {line}" for line in applied)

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


def _present(args: dict[str, Any], ctx: ToolContext) -> str:
    files = args.get("files")
    if not isinstance(files, list) or not files:
        raise ToolError("files must be a non-empty list")
    note = str(args.get("note") or "")
    for relative in files:
        path = safe_path(ctx.workspace, str(relative))
        if not path.is_file():
            raise ToolError(f"{relative}: file not found")
    if ctx.services.log is not None:
        ctx.services.log.append("deliverable", {"files": [str(item) for item in files], "note": note})
    return "presented:\n" + "\n".join(f"- {item}" for item in files)


def register(registry, shell_name: str) -> None:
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
                    "ignore": {"type": "array", "items": {"type": "string"}, "description": "names to skip"},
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
                    "offset": {"type": "integer", "description": "1-based first line", "default": 1},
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
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
            risk="write",
            handler=_write,
        )
    )
    registry.register(
        ToolSpec(
            name="edit",
            description="Replace an exact string in a file. old_string must be unique unless replace_all.",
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
            name="present",
            description="Declare one or more workspace files as deliverables.",
            parameters={
                "type": "object",
                "properties": {
                    "files": {"type": "array", "items": {"type": "string"}},
                    "note": {"type": "string"},
                },
                "required": ["files"],
            },
            risk="read",
            handler=_present,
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
            parameters={"type": "object", "properties": {"patch": {"type": "string"}}, "required": ["patch"]},
            risk="write",
            handler=_apply_patch,
        )
    )
