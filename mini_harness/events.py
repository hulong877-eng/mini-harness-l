"""M1：事件词汇与载荷校验。

设计依据见 `mini-harness-详细设计.md` M1.2。

关键约束：
- `tool_call` 不单独成事件，它内嵌在 `assistant_message.tool_calls` 中（单一真相）。
- `payload` 的必填键必须存在——值可以是 None，但键不能缺。
- 未知事件类型一律拒绝，不做静默丢弃。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any


# 12 个事件类型（`tool_call` 有意缺席）
EVENT_TYPES: tuple[str, ...] = (
    "turn_start",
    "turn_end",
    "user_message",
    "assistant_message",
    "tool_result",
    "session_attribute",
    "approval_asked",
    "approval_decided",
    "compaction_start",
    "compaction_summary",
    "compaction_end",
    "notice",
    "todo_update",
    "session_meta",
    "deliverable",
    "plan_draft",
    "plan_approved",
    "tool_intent",
)

# 每种类型的必填键。键必须在，值可为 None。
REQUIRED: dict[str, tuple[str, ...]] = {
    # key 是 title/pinned/archived，value 是新值（注意别和日志头 session_meta 重名）
    "session_attribute": ("key", "value"),
    "turn_start": ("turn_id", "input_source"),
    "turn_end": ("turn_id", "reason", "steps"),
    "user_message": ("text", "source"),
    "assistant_message": ("text", "tool_calls"),
    "tool_result": ("call_id", "name", "content", "is_error"),
    "approval_asked": ("request_id", "tool_name", "call_id", "reason"),
    "approval_decided": ("request_id", "outcome", "decided_by"),
    "compaction_start": ("turn_id",),
    "compaction_summary": (
        "summary_text",
        "shadowed_seqs",
        "shadowed_tokens",
        "summary_tokens",
    ),
    "compaction_end": ("error",),
    "notice": ("text", "kind"),
    # 卡 5：清单写进事件日志，可回放；不是 item 级 diff，是一次完整快照
    "todo_update": ("items",),
    # 卡 30：会话格式版本，永远在文件第一行
    "session_meta": ("v",),
    "deliverable": ("files", "note"),
    "plan_draft": ("goal",),
    "plan_approved": (),
    "tool_intent": ("call_id", "name"),
}


class EventSchemaError(ValueError):
    """载荷不符合事件契约。"""


@dataclass(frozen=True)
class Event:
    seq: int
    ts: float
    type: str
    payload: dict[str, Any]


def validate_payload(event_type: str, payload: dict[str, Any]) -> None:
    if event_type not in REQUIRED:
        raise EventSchemaError(f"unknown event type: {event_type!r}")
    if not isinstance(payload, dict):
        raise EventSchemaError(f"{event_type}: payload must be a dict")
    missing = [key for key in REQUIRED[event_type] if key not in payload]
    if missing:
        raise EventSchemaError(
            f"{event_type}: missing required payload keys {missing}"
        )
    if event_type == "assistant_message":
        calls = payload["tool_calls"]
        if not isinstance(calls, list):
            raise EventSchemaError("assistant_message: tool_calls must be a list")
        for call in calls:
            if not isinstance(call, dict) or "call_id" not in call or "name" not in call:
                raise EventSchemaError(
                    "assistant_message: each tool_call needs call_id and name"
                )
    if event_type == "tool_result" and not isinstance(payload["is_error"], bool):
        raise EventSchemaError("tool_result: is_error must be a bool")
    if event_type == "approval_decided":
        allowed = {"allowed-once", "rejected", "cancelled", "unavailable"}
        if payload["outcome"] not in allowed:
            raise EventSchemaError(
                f"approval_decided: outcome must be one of {sorted(allowed)}"
            )


def make_event(
    seq: int,
    event_type: str,
    payload: dict[str, Any],
    ts: float | None = None,
) -> Event:
    validate_payload(event_type, payload)
    return Event(
        seq=seq,
        ts=time.time() if ts is None else ts,
        type=event_type,
        payload=dict(payload),
    )
