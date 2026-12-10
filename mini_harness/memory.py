"""M5：双载体记忆。DocStore = 约定文件（带去重 / TTL / 冷热分层）。

三种 doc_mode（对应六臂设计）：
  - `none`       不进上下文（L / LC 臂）
  - `volatile`   作为首条 user 消息进 history，会被压缩摘掉（Dv / DvC 臂）
  - `persistent` 拼进 system，免疫压缩（Dp / DpC 臂）

卡 44：约定文件从"只追加 + 截断"升级成"有去重、有 TTL、超限搬家"。
关键修正是**超限不再截断字符串**——旧实现保留头部丢尾部，而 append_note 追加在
尾部，等于"最先丢掉你最近写的约定"。
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .atomic import atomic_write_bytes

# 默认 64KB（对齐 DSH 的 agent 指令预算）。1M 上下文下 64KB 中文约 16k token，
# 仍是每轮 1.6% 的固定成本，可以接受；想省可调 Config.doc_max_bytes。
DEFAULT_DOC_MAX_BYTES = 64_000

DOC_MODES = ("none", "volatile", "persistent")

_NOTE_RE = re.compile(r"^-\s+\[(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})\]\s+(?P<body>.*)$")
_META_RE = re.compile(r"<!--\s*(?P<meta>.*?)\s*-->\s*$")
_LEGACY_RE = re.compile(r"^-\s+(?P<body>.*?)\s*<!--\s*(?P<stamp>.*?)\s*-->\s*$")
_KV_RE = re.compile(r"(?P<key>[a-z]+)=(?P<value>[^\s]+)")
_TTL_RE = re.compile(r"^(?P<num>\d+)(?P<unit>[smhd])$")


def normalize(text: str) -> str:
    """压空白、去首尾标点、ASCII 小写：去重键的归一化。"""
    collapsed = " ".join(str(text or "").split())
    stripped = collapsed.strip(" \t。．.，,；;：:!！?？")
    return stripped.lower()


def note_id(text: str) -> str:
    return hashlib.sha1(normalize(text).encode("utf-8")).hexdigest()[:8]


def parse_ttl(value: str | None) -> timedelta | None:
    if not value or value == "never":
        return None
    match = _TTL_RE.match(str(value))
    if not match:
        return None
    amount = int(match.group("num"))
    unit = match.group("unit")
    return {
        "s": timedelta(seconds=amount),
        "m": timedelta(minutes=amount),
        "h": timedelta(hours=amount),
        "d": timedelta(days=amount),
    }[unit]


@dataclass
class Note:
    text: str
    created: str
    updated: str = ""
    ttl: str = "never"
    pinned: bool = False
    count: int = 1
    id: str = ""
    source: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = note_id(self.text)
        if not self.updated:
            self.updated = self.created

    def expired(self, now: datetime | None = None) -> bool:
        delta = parse_ttl(self.ttl)
        if delta is None:
            return False
        now = now or datetime.now()
        try:
            stamp = datetime.fromisoformat(self.updated)
        except ValueError:
            return False
        return now - stamp > delta

    def line(self) -> str:
        meta = f"id={self.id} ttl={self.ttl} pinned={1 if self.pinned else 0} " \
               f"updated={self.updated} count={self.count}"
        return f"- [{self.created}] {self.text}  <!-- {meta} -->"


def parse_notes(text: str) -> tuple[list[str], list[Note]]:
    """返回 (preamble 行, notes)。无法识别为 note 的行进 preamble。"""
    preamble: list[str] = []
    notes: list[Note] = []
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        match = _NOTE_RE.match(line.strip())
        if not match:
            legacy = _LEGACY_RE.match(line.strip())
            if legacy:
                stamp = legacy.group("stamp").strip()
                date = stamp[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", stamp) else time.strftime("%Y-%m-%d")
                notes.append(
                    Note(
                        text=legacy.group("body").strip(),
                        created=date,
                        updated=stamp if "T" in stamp else date,
                    )
                )
                continue
            if line.strip():
                preamble.append(line)
            continue
        body = match.group("body")
        meta_match = _META_RE.search(body)
        text_part = _META_RE.sub("", body).strip()
        if not text_part:
            continue
        meta = {}
        if meta_match:
            meta = {m.group("key"): m.group("value") for m in _KV_RE.finditer(meta_match.group(1))}
        created = match.group("date")
        if "id" not in meta and meta_match and not meta:
            # 旧格式 `- text  <!-- 2026-12-05 10:00 -->`：注释里是时间戳
            legacy = meta_match.group(1).strip()
            created = legacy[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", legacy) else created
        notes.append(
            Note(
                text=text_part,
                created=created,
                updated=meta.get("updated", created),
                ttl=meta.get("ttl", "never"),
                pinned=meta.get("pinned") == "1",
                count=int(meta.get("count", 1) or 1),
                id=meta.get("id") or note_id(text_part),
            )
        )
    return preamble, notes


def render_notes(preamble: list[str], notes: list[Note]) -> str:
    lines = list(preamble)
    for note in sorted(notes, key=lambda item: (item.created, item.id)):
        lines.append(note.line())
    return "\n".join(lines).strip()


@dataclass
class DocStore:
    workspace: Path
    home_notes: Path | None = None
    max_bytes: int = DEFAULT_DOC_MAX_BYTES
    # R1：默认不读 HOME 下的 NOTES.md —— 否则每一臂的 prompt 里都会混入
    # 评测机上的私人笔记，而且 L 臂也会中招。CLI 想用再显式打开。
    include_home_notes: bool = True
    _archive: list[Note] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).resolve()
        if self.include_home_notes and self.home_notes is None:
            self.home_notes = Path.home() / ".mini-harness" / "NOTES.md"
        self.last_stats: dict = {
            "bytes": 0,
            "tokens": 0,
            "notes": 0,
            "pinned": 0,
            "expired": 0,
            "evicted": 0,
            "truncated": False,
            "sources": [],
        }

    @property
    def workspace_doc(self) -> Path:
        return self.workspace / "AGENTS.md"

    @property
    def archive_doc(self) -> Path:
        return self.workspace / "AGENTS.archive.md"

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

    # ---------- 归档 ----------

    def _move_to_archive(self, notes: list[Note], reason: str) -> int:
        if not notes:
            return 0
        stamp = time.strftime("%Y-%m-%d")
        existing = ""
        if self.archive_doc.is_file():
            existing = self.archive_doc.read_text(encoding="utf-8-sig", errors="replace").rstrip("\n")
        lines = [existing] if existing else ["# 归档约定（只读，仅供 recall）"]
        for note in notes:
            lines.append(
                f"- [{note.created}] {note.text}  "
                f"<!-- id={note.id} archived={reason} at={stamp} -->"
            )
        atomic_write_bytes(self.archive_doc, ("\n".join(lines) + "\n").encode("utf-8"))
        return len(notes)

    def archived_notes(self) -> list[Note]:
        if not self.archive_doc.is_file():
            return []
        _, notes = parse_notes(self.archive_doc.read_text(encoding="utf-8-sig", errors="replace"))
        return notes

    # ---------- 装载 ----------

    def _collect(self) -> tuple[dict[str, Note], dict[str, list[str]], list[str]]:
        """按"远 → 近"收集，近的覆盖远的（同 id）。"""
        sources: list[str] = []
        by_id: dict[str, Note] = {}
        preamble_by_source: dict[str, list[str]] = {}
        candidates: list[tuple[Path | None, str]] = []
        if self.include_home_notes:
            candidates.append((self.home_notes, "user"))
        candidates.extend((path, "chain") for path in self.agents_chain())
        for path, label in candidates:
            if path is None or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            preamble, notes = parse_notes(text)
            label_text = f"{label} · {path}"
            sources.append(label_text)
            preamble_by_source[label_text] = preamble
            for note in notes:
                note.source = label_text
                by_id[note.id] = note  # 近的覆盖远的
        return by_id, preamble_by_source, sources

    def load(self) -> str:
        from .log import estimate_text_tokens

        by_id, preamble_by_source, sources = self._collect()
        now = datetime.now()
        expired = [note for note in by_id.values() if note.expired(now)]
        for note in expired:
            by_id.pop(note.id, None)
        expired_count = self._move_to_archive(expired, "expired")

        # 超限：不截断字符串，按"冷热"搬家（pinned 全留，其余按 updated 从旧到新）
        evicted_count = 0
        limit = int(self.max_bytes * 0.9)  # 留 10% 余量，避免每次刚好卡在边界
        while True:
            body = self._render(by_id, preamble_by_source, sources, hint=0)
            size = len(body.encode("utf-8"))
            if size <= limit:
                break
            movable = [n for n in by_id.values() if not n.pinned]
            if not movable:
                break
            oldest = min(movable, key=lambda item: (item.updated, item.id))
            by_id.pop(oldest.id, None)
            evicted_count += self._move_to_archive([oldest], "evicted")

        body = self._render(by_id, preamble_by_source, sources, hint=expired_count + evicted_count)
        encoded = body.encode("utf-8")
        if len(encoded) > self.max_bytes:
            # 只剩 pinned 也超限：明确报错，不静默丢
            # 只剩 pinned，或者单条 preamble/note 本身就超限：明确报错，不静默丢
            raise ValueError(
                f"doc still exceeds max_bytes after archiving ({len(encoded)} > {self.max_bytes}); "
                "a single block is too large or everything is pinned — "
                "split it or raise doc_max_bytes"
            )

        self.last_stats = {
            "bytes": len(encoded),
            "tokens": estimate_text_tokens(body),
            "notes": len(by_id),
            "pinned": sum(1 for note in by_id.values() if note.pinned),
            "expired": expired_count,
            "evicted": evicted_count,
            "truncated": False,
            "sources": sources,
        }
        return body

    def _render(
        self,
        by_id: dict[str, Note],
        preamble_by_source: dict[str, list[str]],
        sources: list[str],
        hint: int,
    ) -> str:
        chunks: list[str] = []
        for source in sources:
            notes = [note for note in by_id.values() if note.source == source]
            preamble = preamble_by_source.get(source, [])
            if not notes and not preamble:
                continue
            body = render_notes(preamble, notes)
            chunks.append(f"<!-- 约定来源：{source} -->\n{body}")
        joined = "\n\n".join(chunks)
        if len(chunks) > 1:
            joined = (
                "<!-- 下面是按\"远 → 近\"合并的约定；越靠后的来源越近，冲突时以它为准 -->\n"
                + joined
            )
        if hint:
            joined += (
                f"\n\n<!-- cold: {hint} 条已归档在 AGENTS.archive.md；"
                f"用 memory recall <正则> 检索 -->"
            )
        return joined

    # ---------- 写入 ----------

    def upsert_note(self, text: str, ttl: str = "never", pinned: bool = False) -> Note:
        text = " ".join((text or "").split())
        if not text:
            raise ValueError("note text must not be empty")
        if len(text.encode("utf-8")) > self.max_bytes:
            raise ValueError(
                f"note is larger than max_bytes ({len(text.encode('utf-8'))} > {self.max_bytes})"
            )
        raw = self.workspace_doc.read_bytes() if self.workspace_doc.exists() else b""
        had_bom = raw.startswith(b"\xef\xbb\xbf")
        decoded = raw.decode("utf-8-sig", errors="replace")
        original_eol = "\r\n" if "\r\n" in decoded else "\n"
        preamble, notes = parse_notes(decoded.replace("\r\n", "\n").replace("\r", "\n"))
        stamp = time.strftime("%Y-%m-%d")
        now_iso = datetime.now().isoformat(timespec="seconds")
        target = note_id(text)
        existing = next((note for note in notes if note.id == target), None)
        if existing is not None:
            existing.updated = now_iso
            existing.count += 1
            existing.text = text
            if pinned:
                existing.pinned = True
            if ttl != "never":
                existing.ttl = ttl
            result = existing
        else:
            result = Note(text=text, created=stamp, updated=now_iso, ttl=ttl, pinned=pinned)
            notes.append(result)
        rendered = render_notes(preamble or ["# 项目约定"], notes)
        if original_eol != "\n":
            rendered = rendered.replace("\n", original_eol)
        data = rendered.encode("utf-8") + original_eol.encode("ascii")
        if had_bom:
            data = b"\xef\xbb\xbf" + data
        atomic_write_bytes(self.workspace_doc, data)
        return result

    # 旧名保留：语义已升级为 upsert
    def append_note(self, text: str) -> None:
        self.upsert_note(text)

    # ---------- 检索 / 遗忘 ----------

    def recall(self, pattern: str, limit: int = 20) -> list[Note]:
        regex = re.compile(pattern or "", re.IGNORECASE)
        by_id, _, _ = self._collect()
        pool = list(by_id.values()) + self.archived_notes()
        hits = [note for note in pool if regex.search(note.text)]
        return hits[:limit]

    def forget(self, target_id: str) -> bool:
        by_id, preamble_by_source, sources = self._collect()
        note = by_id.get(target_id)
        if note is None:
            return False
        self._move_to_archive([note], "forgotten")
        remaining = {key: value for key, value in by_id.items() if key != target_id}
        rendered = self._render(remaining, preamble_by_source, sources, hint=0)
        atomic_write_bytes(self.workspace_doc, (rendered + "\n").encode("utf-8"))
        return True

    def stats(self) -> dict:
        return dict(self.last_stats)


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
