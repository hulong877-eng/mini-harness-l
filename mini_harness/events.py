"""M1：事件词汇与载荷校验。

设计依据见 `mini-harness-详细设计.md` M1.2。

关键约束：
- `tool_call` 不单独成事件，它内嵌在 `assistant_message.tool_calls` 中（单一真相）。
- 每种事件的 payload 由 pydantic 模型定义：**键必须在，值可以为 None**（`str | None` 无默认值即"必填且可空"）。
- 未知事件类型一律拒绝，不做静默丢弃。
- `extra="allow"`：事件允许携带模型定义之外的附加字段（例如 `tool_intent.targets`），
  这样加字段不需要改 schema；但**已声明的字段类型会被校验**。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

# 18 个事件类型（`tool_call` 有意缺席）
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


class EventSchemaError(ValueError):
    """载荷不符合事件契约。"""


class _Payload(BaseModel):
    """所有事件载荷的基类：允许附加字段，禁止静默改类型。"""

    model_config = ConfigDict(extra="allow")


class SessionAttribute(_Payload):
    # key 是 title/pinned/archived，value 是新值（注意别和日志头 session_meta 重名）
    key: str
    value: Any


class TurnStart(_Payload):
    turn_id: str
    input_source: str


class TurnEnd(_Payload):
    turn_id: str
    reason: str
    steps: int


class UserMessage(_Payload):
    text: str
    source: str


class AssistantMessage(_Payload):
    text: str | None
    tool_calls: list[dict]

    @model_validator(mode="after")
    def _each_call_has_identity(self) -> "AssistantMessage":
        for call in self.tool_calls:
            if not isinstance(call, dict) or "call_id" not in call or "name" not in call:
                raise ValueError("each tool_call needs call_id and name")
        return self


class ToolResult(_Payload):
    call_id: str
    name: str
    content: str | None
    is_error: bool


class ApprovalAsked(_Payload):
    request_id: str
    tool_name: str
    call_id: str
    # 契约是"键必须在、值可为 None"：审批原因可能为空
    reason: str | None


ApprovalOutcome = Literal["allowed-once", "rejected", "cancelled", "unavailable"]


class ApprovalDecided(_Payload):
    request_id: str
    outcome: ApprovalOutcome
    decided_by: str


class CompactionStart(_Payload):
    turn_id: str | None


class CompactionSummary(_Payload):
    summary_text: str
    shadowed_seqs: list[int]
    shadowed_tokens: int
    summary_tokens: int


class CompactionEnd(_Payload):
    error: str | None


class Notice(_Payload):
    text: str
    kind: str


class TodoUpdate(_Payload):
    # 卡 5：清单写进事件日志，可回放；不是 item 级 diff，是一次完整快照
    items: list[dict]


class SessionMeta(_Payload):
    # 卡 30：会话格式版本，永远在文件第一行
    v: int


class Deliverable(_Payload):
    files: list[str]
    note: str | None


class PlanDraft(_Payload):
    goal: str


class PlanApproved(_Payload):
    pass


class ToolIntent(_Payload):
    call_id: str
    name: str


PAYLOADS: dict[str, type[_Payload]] = {
    "session_attribute": SessionAttribute,
    "turn_start": TurnStart,
    "turn_end": TurnEnd,
    "user_message": UserMessage,
    "assistant_message": AssistantMessage,
    "tool_result": ToolResult,
    "approval_asked": ApprovalAsked,
    "approval_decided": ApprovalDecided,
    "compaction_start": CompactionStart,
    "compaction_summary": CompactionSummary,
    "compaction_end": CompactionEnd,
    "notice": Notice,
    "todo_update": TodoUpdate,
    "session_meta": SessionMeta,
    "deliverable": Deliverable,
    "plan_draft": PlanDraft,
    "plan_approved": PlanApproved,
    "tool_intent": ToolIntent,
}

# 兼容旧代码：按事件类型列出必填键（由模型推导，不再手写）
REQUIRED: dict[str, tuple[str, ...]] = {
    name: tuple(model.model_fields) for name, model in PAYLOADS.items()
}


@dataclass(frozen=True)
class Event:
    seq: int
    ts: float
    type: str
    payload: dict[str, Any]


def validate_payload(event_type: str, payload: dict[str, Any]) -> None:
    model = PAYLOADS.get(event_type)
    if model is None:
        raise EventSchemaError(f"unknown event type: {event_type!r}")
    if not isinstance(payload, dict):
        raise EventSchemaError(f"{event_type}: payload must be a dict")
    try:
        model.model_validate(payload)
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '<root>'}: {error['msg']}"
            for error in exc.errors()
        )
        raise EventSchemaError(f"{event_type}: {detail}") from exc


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
