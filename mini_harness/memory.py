"""M5：双载体记忆。DocStore = 约定文件。

三种 doc_mode（对应评审 §3.2 的六臂设计）：
  - `none`       不进上下文（L / LC 臂）
  - `volatile`   作为首条 user 消息进 history，因此会被压缩摘掉（Dv / DvC 臂）
  - `persistent` 拼进 system，免疫压缩（Dp / DpC 臂）

`doc_text()` 总是读文件并更新 stats：这样"如果有 doc 会是多少 token"这个反事实
成本能被记录下来。但要和"真正注入的成本"分开记（评审 B13-m）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
import re
from pathlib import Path

# 默认 16KB。参考 DSH 的 agent 指令预算（64KB），本项目取其 1/4：
# 约定文件是每轮固定成本，64KB 中文约 16k token，会直接压死短任务。
DEFAULT_DOC_MAX_BYTES = 16_000

DOC_MODES = ("none", "volatile", "persistent")


@dataclass
class DocStore:
    workspace: Path
    home_notes: Path | None = None
    max_bytes: int = DEFAULT_DOC_MAX_BYTES
    # R1：默认不读 HOME 下的 NOTES.md —— 否则每一臂的 prompt 里都会混入
    # 评测机上的私人笔记，而且 L 臂也会中招。CLI 想用再显式打开。
    include_home_notes: bool = True

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).resolve()
        if self.include_home_notes and self.home_notes is None:
            self.home_notes = Path.home() / ".mini-harness" / "NOTES.md"
        self.last_stats: dict = {
            "bytes": 0,
            "tokens": 0,
            "truncated": False,
            "sources": [],
        }

    @property
    def workspace_doc(self) -> Path:
        return self.workspace / "AGENTS.md"

    def agents_chain(self) -> list[Path]:
        """卡 6：从 cwd 向上收集 AGENTS.md，按"远 → 近"返回（近的在后，覆盖前面的）。

        停在 home（如果它是祖先），否则最多向上 8 层，避免走到根目录捡到无关文件。
        """
        home = Path.home().resolve()
        chain: list[Path] = []
        current = self.workspace
        for _ in range(8):
            candidate = current / "AGENTS.md"
            if candidate.is_file():
                chain.append(candidate)
            if current == home or current.parent == current:
                break
            current = current.parent
        return list(reversed(chain))

    def load(self) -> str:
        from .log import estimate_text_tokens

        chunks: list[str] = []
        sources: list[str] = []
        sources_to_read: list[tuple[Path | None, str]] = []
        if self.include_home_notes:
            sources_to_read.append((self.home_notes, "user"))
        # 远 → 近：home 笔记最远，cwd 的 AGENTS.md 最近，后者在后、冲突时胜出
        sources_to_read.extend((path, "chain") for path in self.agents_chain())
        for path, label in sources_to_read:
            if path is None or not path.is_file():
                continue
            # utf-8-sig：Windows 编辑器常带 BOM，否则模型会看到开头的 \ufeff。
            text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
            if not text:
                continue
            chunks.append(f"<!-- 约定来源：{label} · {path} -->\n{text}")
            sources.append(str(path))

        joined = "\n\n".join(chunks)
        if len(chunks) > 1:
            joined = (
                "<!-- 下面是按\"远 → 近\"合并的约定；越靠后的来源越近，冲突时以它为准 -->\n"
                + joined
            )
        truncated = False
        encoded = joined.encode("utf-8")
        if len(encoded) > self.max_bytes:
            joined = encoded[: self.max_bytes].decode("utf-8", errors="ignore")
            joined += "\n\n<!-- truncated: doc exceeded max_bytes -->"
            truncated = True

        self.last_stats = {
            "bytes": len(joined.encode("utf-8")),
            "tokens": estimate_text_tokens(joined),
            "truncated": truncated,
            "sources": sources,
        }
        return joined

    def append_note(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            raise ValueError("note text must not be empty")
        stamp = time.strftime("%Y-%m-%d %H:%M")
        # P1-4：和 tools._edit 同一个坑——read_text/write_text 会把 CRLF 规范成 LF。
        # 这里也走 read_bytes → 归一化 → 恢复原 EOL → write_bytes。
        raw = self.workspace_doc.read_bytes() if self.workspace_doc.exists() else b""
        had_bom = raw.startswith(b"\xef\xbb\xbf")
        decoded = raw.decode("utf-8-sig", errors="replace")
        original_eol = "\r\n" if "\r\n" in decoded else "\n"
        normalized = decoded.replace("\r\n", "\n").replace("\r", "\n")
        if not normalized.strip():
            normalized = "# 项目约定\n"
        updated = f"{normalized.rstrip(chr(10))}\n\n- {text}  <!-- {stamp} -->\n"
        if original_eol != "\n":
            updated = updated.replace("\n", original_eol)
        data = updated.encode("utf-8")
        if had_bom:
            data = b"\xef\xbb\xbf" + data
        self.workspace_doc.write_bytes(data)

    def stats(self) -> dict:
        return dict(self.last_stats)


_REF_PATTERN = re.compile(r"@([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+)")
REF_MAX_FILE_BYTES = 64 * 1024   # 卡 9：单文件上限
REF_MAX_TOTAL_BYTES = 32 * 1024  # 卡 9：总注入上限
REF_MAX_COUNT = 5


class RefTooLarge(ValueError):
    """@引用超出上限。带上文件名，让调用方能直接告诉用户改哪个。"""

    def __init__(self, message: str, files: list[str]) -> None:
        super().__init__(message)
        self.files = files


def expand_refs(text: str, workspace: Path) -> tuple[str, list[str]]:
    """卡 6：把消息里的 @path 展开成附加上下文。

    只在这一轮展开一次：展开后的文本会作为那条 user_message 存进日志，
    下一轮不会再次注入（历史里本来就有）。
    """
    root = Path(workspace).resolve()
    candidates: list[tuple[str, Path, int]] = []
    seen: set[str] = set()
    for match in _REF_PATTERN.finditer(text or ""):
        if len(candidates) >= REF_MAX_COUNT:
            break
        relative = match.group(1)
        if relative in seen:
            continue
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if not candidate.is_file():
            continue
        seen.add(relative)
        candidates.append((relative, candidate, candidate.stat().st_size))

    # 卡 9：先校验再注入，任何一条超限都整体失败并列出文件名
    oversize = [rel for rel, _, size in candidates if size > REF_MAX_FILE_BYTES]
    if oversize:
        raise RefTooLarge(
            f"@引用超过单文件上限 {REF_MAX_FILE_BYTES} 字节：{', '.join(oversize)}", oversize
        )
    total = sum(size for _, _, size in candidates)
    if total > REF_MAX_TOTAL_BYTES:
        names = [rel for rel, _, _ in candidates]
        raise RefTooLarge(
            f"@引用总量 {total} 字节超过上限 {REF_MAX_TOTAL_BYTES} 字节：{', '.join(names)}", names
        )

    blocks = [
        f"--- 引用 @{relative} ---\n```\n"
        + candidate.read_bytes().decode("utf-8-sig", errors="replace")
        + "\n```"
        for relative, candidate, _ in candidates
    ]
    used = [relative for relative, _, _ in candidates]
    if not blocks:
        return text, []
    return text + "\n\n" + "\n\n".join(blocks), used


class MemoryManager:
    def __init__(self, doc: DocStore, doc_mode: str = "persistent") -> None:
        if doc_mode not in DOC_MODES:
            raise ValueError(f"doc_mode must be one of {DOC_MODES}")
        self.doc = doc
        self.doc_mode = doc_mode

    @property
    def doc_enabled(self) -> bool:
        return self.doc_mode != "none"

    def doc_text(self) -> str:
        """总是加载：stats 需要记录"反事实成本"。是否注入由 doc_mode 决定。"""
        return self.doc.load()

    def doc_text_for_system(self, preloaded: str | None = None) -> str:
        """只有 persistent 模式才进 system。

        `preloaded` 由调用方传入本轮已经读好的文本，避免每步重复读盘。
        """
        if self.doc_mode != "persistent":
            return ""
        return preloaded if preloaded is not None else self.doc.load()
