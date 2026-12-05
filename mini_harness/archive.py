"""P2-10：会话日志归档。

为什么需要：日志只追加，完成的会话不会自己变小。归档是**显式命令**，
不是自动清理——因为回放要求文件边界清晰，悄悄搬走日志会让人以为丢数据。

设计：
- `sessions/<id>/session.jsonl` → `archive/<id>.jsonl.gz`
- 原目录留一个 `archived.json`（标题、mtime、gz 路径），列表和回放都靠它
- 回放/搜索读 gz，行为和归档前一致
"""

from __future__ import annotations

import gzip
import json
import shutil
import time
from pathlib import Path


def archive_dir(workspace: Path) -> Path:
    return Path(workspace) / ".mini-harness" / "archive"


def session_dir(workspace: Path, session: str) -> Path:
    return Path(workspace) / ".mini-harness" / "sessions" / session


def archive_session(workspace: Path, session: str) -> Path:
    """把会话日志压成 gz 并删除原文件，返回 gz 路径。"""
    source = session_dir(workspace, session) / "session.jsonl"
    if not source.is_file():
        raise FileNotFoundError(f"会话日志不存在：{source}")

    target_dir = archive_dir(workspace)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{session}.jsonl.gz"

    # 先写临时文件再替换：归档过程本身也不能留半截
    tmp = target.with_name(target.name + ".tmp")
    with source.open("rb") as src, gzip.open(tmp, "wb") as dst:
        shutil.copyfileobj(src, dst)
    tmp.replace(target)

    meta = {
        "session": session,
        "gz": target.name,
        "size": target.stat().st_size,
        "raw_size": source.stat().st_size,
        "archived_at": time.time(),
    }
    (session_dir(workspace, session) / "archived.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    source.unlink()
    return target


def archived_meta(workspace: Path, session: str) -> dict | None:
    path = session_dir(workspace, session) / "archived.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_archived(workspace: Path, session: str) -> str:
    """读出归档后的日志文本（回放/搜索用）。"""
    meta = archived_meta(workspace, session)
    if meta is None:
        raise FileNotFoundError(f"会话未归档：{session}")
    target = archive_dir(workspace) / str(meta.get("gz") or f"{session}.jsonl.gz")
    with gzip.open(target, "rb") as handle:
        return handle.read().decode("utf-8", errors="replace")
