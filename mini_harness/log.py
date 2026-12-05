"""M1：只追加事件日志与唯一的 history 投影。

投影支持两种表面替换（都能被重新派生）：
  1. `tool_result` 的 1:1 内容替换（prune 用）：新事件带 `replaces_seq`。
  2. 压缩的 N:1 范围替换：`compaction_summary.shadowed_seqs` 记录被遮蔽的 seq，
     checkpoint 是一条 `source=checkpoint` 的 `user_message`，插在
     `min(shadowed_seqs)` 的原位置（锚点法，不按 seq 数值比较位置）。

崩溃恢复（评审死穴 2）：
进程在 `assistant_message` 之后、`tool_result` 之前被杀，日志里会留下无配对的
tool_call。DSH 的做法是"在失败步骤里记录缺失的工具结果"——这里在打开日志时补齐，
把缺失结果作为 `is_error=True` 的事实追加进去。日志仍然只追加，不修改历史。
"""

from __future__ import annotations

import hashlib
import json
import os
import math
from datetime import datetime, timezone
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .events import Event, EventSchemaError, make_event

Message = dict[str, Any]

MISSING_RESULT_TEXT = (
    "(no result recorded: the process was interrupted before this tool finished)"
)


class UnpairedToolCallError(ValueError):
    """某个 tool_call 没有配对的 tool_result —— 写得进日志就是 bug。"""


def estimate_text_tokens(text: str) -> int:
    """启发式估算：CJK 约 1.5 字符/token，其余约 4 字符/token。

    这不是 tokenizer。已知对 JSON Schema 和代码低估约 15%。
    用途只有两个：判断是否触发压缩、以及把剪枝预算换算成字符。
    报表一律用 API 返回的 usage。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return math.ceil(other / 4 + cjk / 1.5)


@dataclass
class Block:
    seqs: list[int]
    message: Message
    tokens: int = 0


META_VERSION = 1


class LogFormatError(Exception):
    """会话文件格式不被支持。宁可明确报错，也不要半懂不懂地解析。"""


def session_meta_payload() -> dict:
    return {"v": META_VERSION, "created_at": datetime.now(timezone.utc).isoformat()}


def migrate_v0_to_v1(path: Path) -> bool:
    """老日志（没有 session_meta 行）补一行头。正文一行不动，所以老日志仍可读。"""
    path = Path(path)
    if not path.is_file():
        return False
    raw = path.read_text(encoding="utf-8-sig")
    lines = [line for line in raw.splitlines() if line.strip()]
    if lines:
        try:
            first = json.loads(lines[0])
        except json.JSONDecodeError:
            first = {}
        if first.get("type") == "session_meta":
            return False
    meta_line = json.dumps(
        {
            "type": "session_meta",
            "seq": 0,
            "ts": datetime.now(timezone.utc).isoformat(),
            "payload": session_meta_payload(),
        },
        ensure_ascii=False,
    )
    path.write_text(meta_line + "\n" + raw, encoding="utf-8")
    return True


@dataclass
class LogStore:
    path: Path
    events: list[Event] = field(default_factory=list)
    repair_on_open: bool = True
    repaired_calls: int = 0
    _cache_seq: int = -1
    _cache_blocks: list[Block] | None = None
    meta: dict = field(default_factory=dict)
    pending_intents: list[dict] = field(default_factory=list)
    # P2-9：坏行要能被查询到（行号 + 原因），不能只往 stderr 打一行
    corrupt_lines: list[dict] = field(default_factory=list)
    workspace: Path | None = None

    def __post_init__(self) -> None:
        self.path = Path(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.events = self._load()
        else:
            self.path.write_text("", encoding="utf-8")
            self._write_meta()
        if self.repair_on_open and self.events:
            # P1-2：必须先算 intent 再补结果。反过来的话 repair 已经给每个
            # call_id 补了一条 tool_result，resume_from_intents 就永远返回空。
            self.pending_intents = self.resume_from_intents(self.workspace)
            self.repaired_calls = self.repair_dangling_calls()

    # ---------- 读 ----------

    def _write_meta(self) -> None:
        meta = {
            "type": "session_meta",
            "seq": 0,
            "ts": datetime.now(timezone.utc).isoformat(),
            "payload": session_meta_payload(),
        }
        self.meta = dict(meta["payload"])
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(meta, ensure_ascii=False) + "\n")

    def _load(self) -> list[Event]:
        # 卡 30：第一行必须是 session_meta；老日志自动补，未知版本明确拒绝
        raw_first = ""
        with self.path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                if line.strip():
                    raw_first = line.strip()
                    break
        first: dict = {}
        if raw_first:
            try:
                first = json.loads(raw_first)
            except json.JSONDecodeError:
                first = {}
        if raw_first and first.get("type") != "session_meta":
            migrate_v0_to_v1(self.path)
            first = {"type": "session_meta", "payload": session_meta_payload()}
        elif not raw_first:
            self._write_meta()
            first = {"type": "session_meta", "payload": session_meta_payload()}

        if first.get("type") == "session_meta":
            version = int((first.get("payload") or {}).get("v", 0) or 0)
            if version != META_VERSION:
                raise LogFormatError(
                    f"不支持的会话格式版本 v={version}（本程序支持 v={META_VERSION}）：{self.path}"
                )
            self.meta = dict(first.get("payload") or {})

        events: list[Event] = []
        with self.path.open("r", encoding="utf-8-sig") as handle:
            for lineno, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    if raw.get("type") == "session_meta":
                        continue  # 版本头不是模型可见事件
                    events.append(
                        Event(
                            seq=int(raw["seq"]),
                            ts=float(raw["ts"]),
                            type=str(raw["type"]),
                            payload=dict(raw["payload"]),
                        )
                    )
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    self.corrupt_lines.append(
                        {"line": lineno, "error": str(exc), "preview": line[:120]}
                    )
                    print(
                        f"[log] skip malformed line {lineno} in {self.path.name}: {exc}",
                        file=sys.stderr,
                    )
        # P1-2：这个日志假设单写者。两个实例同开会静默写出重复 seq，
        # 而整个投影都假设 seq 唯一——所以在打开时就大声失败，别等到投影错乱。
        seqs = [event.seq for event in events]
        if len(set(seqs)) != len(seqs):
            duplicates = sorted({seq for seq in seqs if seqs.count(seq) > 1})
            raise ValueError(
                f"duplicate seq {duplicates[:5]} in {self.path.name}: "
                "the log has more than one writer (only one process may append)"
            )
        return events

    def read(self) -> list[Event]:
        return list(self.events)

    def last_seq(self) -> int:
        return self.events[-1].seq if self.events else 0

    # ---------- 写 ----------

    # 这些事件丢了就恢复不了，必须 fsync 到盘上；其余事件 flush 即可
    DURABLE_TYPES = {"tool_intent", "turn_end", "compaction_summary"}

    def append(self, event_type: str, payload: dict[str, Any]) -> Event:
        event = make_event(self.last_seq() + 1, event_type, payload)
        line = json.dumps(
            {
                "seq": event.seq,
                "ts": event.ts,
                "type": event.type,
                "payload": event.payload,
            },
            ensure_ascii=False,
        )
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            if event_type in self.DURABLE_TYPES:
                # flush 只把数据交给内核；断电时 intent 可能丢，所以要 fsync
                os.fsync(handle.fileno())
        self.events.append(event)
        self._cache_seq = -1
        self._cache_blocks = None
        return event

    # ---------- 崩溃修复 ----------

    def dangling_calls(self) -> list[dict[str, Any]]:
        """返回所有没有配对结果的 tool_call（按日志顺序）。"""
        completed = {
            event.payload["call_id"]
            for event in self.events
            if event.type == "tool_result"
        }
        dangling: list[dict[str, Any]] = []
        for event in self.events:
            if event.type != "assistant_message":
                continue
            for call in event.payload.get("tool_calls") or []:
                if call["call_id"] not in completed:
                    dangling.append(call)
        return dangling

    def repair_dangling_calls(self) -> int:
        """把缺失的工具结果作为事实追加进日志。幂等：修完再调用返回 0。"""
        by_call = {item["call_id"]: item for item in getattr(self, "pending_intents", [])}
        repaired = 0
        for call in self.dangling_calls():
            intent = by_call.get(call["call_id"])
            content = MISSING_RESULT_TEXT
            if intent is not None:
                if intent["changed"]:
                    files = ", ".join(intent["changed"])
                    content = (
                        f"may have applied: {files} changed after this call started "
                        f"(hash mismatch); the process was interrupted before the result was recorded"
                    )
                elif intent["targets"]:
                    content = "target files unchanged; the call likely did not take effect"
                else:
                    content = (
                        "unknown side effects (no file targets recorded); check `git status`"
                    )
            self.append(
                "tool_result",
                {
                    "call_id": call["call_id"],
                    "name": call.get("name", ""),
                    "content": content,
                    "is_error": True,
                    "truncated": False,
                    "duration_ms": 0,
                    "synthesized": "crash_recovery",
                },
            )
            repaired += 1
        return repaired

    # ---------- 投影 ----------

    def derive_blocks(self) -> list[Block]:
        if self._cache_blocks is not None and self._cache_seq == self.last_seq():
            return self._cache_blocks
        blocks = self._derive_blocks_uncached()
        self._cache_blocks = blocks
        self._cache_seq = self.last_seq()
        return blocks

    def _derive_blocks_uncached(self) -> list[Block]:
        replaced: dict[int, Event] = {}
        skip: set[int] = set()
        for event in self.events:
            if event.type == "tool_result":
                origin = event.payload.get("replaces_seq")
                if isinstance(origin, int):
                    replaced[origin] = event
                    skip.add(event.seq)

        shadowed: set[int] = set()
        for event in self.events:
            if event.type == "compaction_summary":
                shadowed.update(int(s) for s in event.payload["shadowed_seqs"])

        anchors: dict[int, Event] = {}
        anchored_checkpoints: set[int] = set()
        for event in self.events:
            if event.type == "user_message" and event.payload.get("source") == "checkpoint":
                seqs = [int(s) for s in event.payload.get("shadowed_seqs") or []]
                if seqs:
                    anchors[min(seqs)] = event
                    # P0：在锚点渲染过的 checkpoint 不能再按自己的 seq 渲染一次，
                    # 否则同一个 checkpoint 在 surface 里出现两次（锚点 + 末尾）。
                    anchored_checkpoints.add(event.seq)

        blocks: list[Block] = []
        for event in self.events:
            if event.seq in skip:
                continue
            if event.seq in shadowed:
                anchor = anchors.get(event.seq)
                if anchor is not None:
                    blocks.append(
                        Block([event.seq], {"role": "user", "content": anchor.payload["text"]})
                    )
                continue
            if event.seq in replaced:
                blocks.append(Block([event.seq], _tool_message(replaced[event.seq])))
                continue
            if event.type == "user_message":
                if (
                    event.payload.get("source") == "checkpoint"
                    and event.seq in anchored_checkpoints
                ):
                    continue  # 已在锚点位置渲染
                blocks.append(
                    Block([event.seq], {"role": "user", "content": event.payload["text"]})
                )
            elif event.type == "notice":
                blocks.append(
                    Block([event.seq], {"role": "user", "content": event.payload["text"]})
                )
            elif event.type == "assistant_message":
                blocks.append(Block([event.seq], _assistant_message(event)))
            elif event.type == "tool_result":
                blocks.append(Block([event.seq], _tool_message(event)))

        for block in blocks:
            block.tokens = _message_tokens(block.message)
        self._validate_pairing(blocks)
        return blocks

    def derive_messages(self) -> list[Message]:
        return [block.message for block in self.derive_blocks()]

    def _validate_pairing(self, blocks: list[Block]) -> None:
        """每个 tool_call 必须有配对结果，且结果必须紧跟在其 assistant 之后成组出现。"""
        index = 0
        while index < len(blocks):
            message = blocks[index].message
            if message.get("role") != "assistant":
                index += 1
                continue
            # 消息是 OpenAI 线格式：tool_call 的 id 在 "id" 上，不是 "call_id"。
            expected = [
                call.get("id") or call.get("call_id")
                for call in message.get("tool_calls") or []
            ]
            if not expected:
                index += 1
                continue
            seen: list[str] = []
            cursor = index + 1
            while cursor < len(blocks) and blocks[cursor].message.get("role") == "tool":
                seen.append(blocks[cursor].message["tool_call_id"])
                cursor += 1
            if sorted(seen) != sorted(expected):
                raise UnpairedToolCallError(
                    f"assistant at seq {blocks[index].seqs[0]} declares "
                    f"{expected} but found results {seen}"
                )
            index = cursor

    # ---------- 度量 ----------

    def estimate_tokens(self) -> int:
        return sum(block.tokens for block in self.derive_blocks())

    def todos(self) -> list[dict[str, str]]:
        """卡 5：从日志重建当前清单（最后一条 todo_update 就是当前状态）。"""
        latest: list[dict[str, str]] = []
        for event in self.events:
            if event.type == "todo_update":
                latest = [dict(item) for item in event.payload["items"]]
        return latest

    def resume_from_intents(self, workspace: Path | None = None) -> list[dict]:
        """卡 36：找出"有 intent 无 result"的调用，并判断副作用是否已经发生。"""
        results = {e.payload.get("call_id") for e in self.events if e.type == "tool_result"}
        out: list[dict] = []
        root = Path(workspace) if workspace is not None else self.workspace
        for event in self.events:
            if event.type != "tool_intent":
                continue
            call_id = event.payload.get("call_id")
            if call_id in results:
                continue
            targets = event.payload.get("targets") or {}
            changed: list[str] = []
            for path_str, before_sha in targets.items():
                current = None
                # 相对路径必须按 workspace 解析：按进程 cwd 解析会在
                # "--workspace ../proj" 这类场景下把"没变"误报成"可能已改"。
                candidate = Path(path_str)
                if not candidate.is_absolute() and root is not None:
                    candidate = Path(root) / candidate
                if candidate.is_file():
                    current = hashlib.sha256(candidate.read_bytes()).hexdigest()
                if current != before_sha:
                    changed.append(path_str)
            out.append(
                {
                    "call_id": call_id,
                    "name": event.payload.get("name"),
                    "targets": list(targets),
                    "changed": changed,
                }
            )
        return out

    def surface_seqs(self) -> list[int]:
        return [seq for block in self.derive_blocks() for seq in block.seqs]


def _assistant_message(event: Event) -> Message:
    calls = event.payload["tool_calls"]
    message: Message = {"role": "assistant", "content": event.payload.get("text") or ""}
    if calls:
        message["tool_calls"] = [
            {
                "id": call["call_id"],
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                },
            }
            for call in calls
        ]
    return message


def _tool_message(event: Event) -> Message:
    return {
        "role": "tool",
        "tool_call_id": event.payload["call_id"],
        "content": event.payload["content"],
    }


def _message_tokens(message: Message) -> int:
    total = estimate_text_tokens(str(message.get("content") or ""))
    for call in message.get("tool_calls") or []:
        total += estimate_text_tokens(call["function"]["arguments"])
        total += estimate_text_tokens(call["function"]["name"])
    return total


__all__ = [
    "Block",
    "Event",
    "EventSchemaError",
    "LogStore",
    "MISSING_RESULT_TEXT",
    "Message",
    "UnpairedToolCallError",
    "estimate_text_tokens",
]
