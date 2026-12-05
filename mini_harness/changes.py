"""卡 29：每轮变更摘要。

做法很土但可靠：每轮开始给 workspace 拍一张快照（路径 → sha/行数/文本），
轮末再拍一张，diff 出增删行数。文本只对小于 64KB 的文件保留，且总量有上限——
快照是为了"这一轮改了什么"，不是备份。

输出的 `patch` 送给下一轮的 system，长度硬截到 2k。
"""

from __future__ import annotations

import difflib
import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path

SKIP_DIRS = {
    ".git", ".mini-harness", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache",
}
# 评测产物可能有几千个 trace、上 GB，绝不能每轮都去算哈希
SKIP_PREFIXES = ("eval/results", "results/")
# 超过这个大小的文件不参与变化追踪（读一遍就要几秒，而且没有 diff 价值）
MAX_HASH_BYTES = 2 * 1024 * 1024
MAX_FILES = 800
# 每轮都扫一遍：给死时间预算，超了就标 truncated，绝不能让一轮卡在这里
MAX_SECONDS = 0.8
MAX_FILE_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_PATCH_CHARS = 2_000


@dataclass
class Snapshot:
    files: dict[str, dict] = field(default_factory=dict)
    # 命中文件数上限时为 True：system 里要说明"变化追踪已截断"
    truncated: bool = False

    def __len__(self) -> int:
        return len(self.files)


def capture(root: Path) -> Snapshot:
    root = Path(root).resolve()
    snapshot = Snapshot()
    total = 0
    if not root.is_dir():
        return snapshot

    started = time.perf_counter()
    for path in root.rglob("*"):
        if len(snapshot.files) >= MAX_FILES:
            snapshot.truncated = True
            break
        if time.perf_counter() - started > MAX_SECONDS:
            snapshot.truncated = True
            break
        if not path.is_file():
            continue
        relative = str(path.relative_to(root)).replace("\\", "/")
        if relative.startswith(SKIP_PREFIXES):
            continue
        parts = set(path.relative_to(root).parts[:-1])
        if parts & SKIP_DIRS:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > MAX_HASH_BYTES:
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        entry = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": size,
            "lines": raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0),
            "text": None,
        }
        if size <= MAX_FILE_BYTES and total + size <= MAX_TOTAL_BYTES:
            try:
                entry["text"] = raw.decode("utf-8")
                total += size
            except UnicodeDecodeError:
                pass  # 二进制文件只比哈希
        snapshot.files[str(path.relative_to(root)).replace("\\", "/")] = entry
    return snapshot


def diff(before: Snapshot, after: Snapshot) -> dict:
    """返回 {files:[{path,added,removed,status}], added, removed, patch, text}。"""
    paths = sorted(set(before.files) | set(after.files))
    changed: list[dict] = []
    added_total = removed_total = 0
    patch_lines: list[str] = []

    for relative in paths:
        old = before.files.get(relative)
        new = after.files.get(relative)
        if old and new and old["sha256"] == new["sha256"]:
            continue
        if old is None:
            status = "added"
            added = new["lines"] if new else 0
            removed = 0
        elif new is None:
            status = "deleted"
            added = 0
            removed = old["lines"]
        else:
            status = "modified"
            old_text = old.get("text")
            new_text = new.get("text")
            if old_text is not None and new_text is not None:
                delta = list(
                    difflib.unified_diff(
                        old_text.splitlines(),
                        new_text.splitlines(),
                        fromfile=f"a/{relative}",
                        tofile=f"b/{relative}",
                        lineterm="",
                    )
                )
                added = sum(1 for line in delta if line.startswith("+") and not line.startswith("+++"))
                removed = sum(1 for line in delta if line.startswith("-") and not line.startswith("---"))
                patch_lines.extend(delta)
            else:
                added = removed = 0
        changed.append({"path": relative, "status": status, "added": added, "removed": removed})
        added_total += added
        removed_total += removed

    patch = "\n".join(patch_lines)
    if len(patch) > MAX_PATCH_CHARS:
        patch = patch[:MAX_PATCH_CHARS] + "\n... (patch truncated)"
    summary = (
        f"{len(changed)} files changed, +{added_total} -{removed_total}"
        if changed
        else "no changes"
    )
    return {
        "files": changed,
        "added": added_total,
        "removed": removed_total,
        "summary": summary,
        "patch": patch,
    }


def render_for_system(changes: dict) -> str:
    """给下一轮 system 用的紧凑摘要。"""
    if not changes or not changes.get("files"):
        return ""
    names = ", ".join(item["path"] for item in changes["files"][:8])
    more = "" if len(changes["files"]) <= 8 else " ..."
    text = f"Last turn: {changes['summary']} ({names}{more})"
    patch = changes.get("patch") or ""
    if patch:
        text += "\n" + patch
    return text[:MAX_PATCH_CHARS + 200]
