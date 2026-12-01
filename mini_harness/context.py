"""卡 16：@文件引用解析。

语义（和上一版不同，这里说清楚）：
- 引用解析出的内容**只进本轮**的 messages，不写进持久历史；
- 日志里记的是附件快照（path/size/sha256 + 落盘文件），下一轮可以按快照重建，
  但下一轮的 messages 里不会再出现这些正文。

之所以要拆开：如果把正文直接拼进 user_message，它会永久留在历史里，
每一轮都重复付费；而只记快照则既有审计能力，又不污染上下文。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

MAX_FILE_BYTES = 64 * 1024   # 单个文件
MAX_TOTAL_BYTES = 32 * 1024  # 单轮合计

_MENTION = re.compile(r"@([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+)")


class MentionError(ValueError):
    """引用解析失败。"""


class MentionTooLarge(MentionError):
    """超出大小上限。files 里是被拒的文件，方便直接告诉用户。"""

    def __init__(self, message: str, files: list[str]) -> None:
        super().__init__(message)
        self.files = files


@dataclass(frozen=True)
class Attachment:
    path: str
    text: str
    size: int
    sha256: str

    def as_log(self) -> dict:
        """写进事件日志的字段：不带正文。"""
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


def resolve_mentions(
    text: str,
    workspace: Path,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> list[Attachment]:
    """把 `@相对路径` 解析成附件列表；越界或不存在的直接跳过。"""
    root = Path(workspace).resolve()
    found: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for match in _MENTION.finditer(text or ""):
        relative = match.group(1)
        if relative in seen:
            continue
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)  # 越界引用不算引用
        except ValueError:
            continue
        if not candidate.is_file():
            continue
        seen.add(relative)
        found.append((relative, candidate))

    oversize = [rel for rel, path in found if path.stat().st_size > max_file_bytes]
    if oversize:
        raise MentionTooLarge(
            f"@引用超过单文件上限 {max_file_bytes} 字节：{', '.join(oversize)}", oversize
        )

    total = sum(path.stat().st_size for _, path in found)
    if total > max_total_bytes:
        names = [rel for rel, _ in found]
        raise MentionTooLarge(
            f"@引用总量 {total} 字节超过单轮上限 {max_total_bytes} 字节："
            f"{', '.join(names)}",
            names,
        )

    attachments: list[Attachment] = []
    for relative, path in found:
        raw = path.read_bytes()
        attachments.append(
            Attachment(
                path=relative,
                text=raw.decode("utf-8-sig", errors="replace"),
                size=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
            )
        )
    return attachments


def render_attachments(attachments: list[Attachment]) -> str:
    """渲染成一段可注入的上下文块。"""
    if not attachments:
        return ""
    blocks = [
        f"--- 引用 @{item.path} ({item.size} 字节) ---\n```\n{item.text}\n```"
        for item in attachments
    ]
    return "以下是本轮引用的文件内容：\n\n" + "\n\n".join(blocks)


def write_snapshot(attachments: list[Attachment], path: Path) -> Path:
    """附件快照落盘：正文只在这里，不进事件日志的派生历史。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {"path": item.path, "size": item.size, "sha256": item.sha256, "text": item.text}
        for item in attachments
    ]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
