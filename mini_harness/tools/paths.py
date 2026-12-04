"""路径安全 + 读前编辑指纹。"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .core import ToolError, ToolContext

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
    if relative in (ctx.services.stale_reads or set()):
        raise ToolError(
            f"stale read: {relative} was modified by a shell command; read it again before editing"
        )
    receipts = ctx.services.read_receipts or {}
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
