"""todo / ask_user / skill / task / team 工具。"""
from __future__ import annotations

from typing import Any

from ..core import ToolError, ToolContext, ToolSpec

TODO_STATUSES = ("pending", "doing", "done")


def render_todos(items: list[dict[str, Any]]) -> str:
    marks = {"pending": "[ ]", "doing": "[~]", "done": "[x]"}
    lines = [f"{marks.get(item['status'], '[?]')} {item['text']}" for item in items]
    done = sum(1 for item in items if item["status"] == "done")
    return "\n".join(lines) + f"\n({done}/{len(items)} done)"

def _team(args: dict[str, Any], ctx: ToolContext) -> str:
    """并发跑多个子 agent，按输入顺序汇总。"""
    raw = args.get("tasks")
    if not isinstance(raw, list) or not raw:
        raise ToolError("tasks must be a non-empty list of descriptions")
    descriptions: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            descriptions.append(item.strip())
        elif isinstance(item, dict) and str(item.get("description") or "").strip():
            descriptions.append(str(item["description"]).strip())
        else:
            raise ToolError("each task must be a string or {description}")
    if len(descriptions) > 8:
        raise ToolError("at most 8 tasks at a time; split them into batches")

    factory = ctx.services.team
    if factory is None:
        raise ToolError("team execution is not available in this workspace")
    max_steps = int(args.get("max_steps") or 12)
    max_steps = max(1, min(max_steps, 40))

    results = factory(descriptions, max_steps)
    sink = ctx.services.subagent_sink

    blocks: list[str] = []
    failed = 0
    for index, result in enumerate(results, start=1):
        if isinstance(result, Exception):  # 池里抛出来的
            failed += 1
            blocks.append(f"[{index}] failed: {type(result).__name__}: {result}")
            continue
        if sink is not None:
            sink(result)
        if result.error:
            failed += 1
        status = "error" if result.error else ("truncated" if result.truncated else "ok")
        body = (result.text or "").strip() or "(no text)"
        blocks.append(
            f"[{index}] subagent {result.id} · {result.steps} steps · {status}\n{body}"
        )
    header = f"ran {len(results)} subagents in parallel ({failed} failed)"
    return header + "\n\n" + "\n\n".join(blocks)


def _task(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 20：把一段任务丢给子 agent，只拿回最终文本。"""
    description = args.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ToolError("description must be a non-empty string")
    factory = ctx.services.subagent
    if factory is None:
        raise ToolError("subagents are not available in this workspace")
    max_steps = int(args.get("max_steps") or 12)
    max_steps = max(1, min(max_steps, 40))

    result = factory(description, max_steps)
    sink = ctx.services.subagent_sink
    if sink is not None:
        sink(result)
    if result.error:
        raise ToolError(f"subagent {result.id} failed: {result.error}")
    text = (result.text or "").strip() or "(subagent returned no text)"
    if result.truncated:
        text += f"\n[truncated: subagent hit its {max_steps}-step budget]"
    return f"[subagent {result.id} · {result.steps} steps · {result.reason}]\n{text}"


def _skill(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 19：list 只给 name+description；load 交给本轮上下文（不进历史）。"""
    index = ctx.services.skills
    if index is None:
        raise ToolError("skills are not available in this workspace")
    action = str(args.get("action") or "list")
    if action == "list":
        skills = index.list()
        if not skills:
            return "no skills available"
        return "\n".join(f"{item.name}: {item.description}" for item in skills)
    if action != "load":
        raise ToolError("action must be list or load")
    name = str(args.get("name") or "")
    if not name:
        raise ToolError("name is required for load")
    try:
        body = index.load(name)
    except KeyError:
        available = ", ".join(item.name for item in index.list()) or "(none)"
        raise ToolError(f"unknown skill {name!r}; available: {available}") from None
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    sink = ctx.services.skill_sink
    if sink is not None:
        sink(name, body)
    return f"loaded skill {name} ({len(body)} chars); its content is now in context"


def _ask_user(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 13：向人提问。没有交互通道时明确返回 unavailable，让模型自己继续。"""
    question = args.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ToolError("question must be a non-empty string")
    options = args.get("options") or []
    if not isinstance(options, list):
        raise ToolError("options must be a list of strings")
    asker = ctx.services.asker
    if asker is None:
        return (
            "unavailable: no interactive channel in this mode "
            "(non-interactive run); proceed with your best judgement"
        )
    try:
        answer = asker(question, [str(option) for option in options])
    except Exception as exc:  # noqa: BLE001 —— 提问失败不该炸掉主循环
        return f"unavailable: {type(exc).__name__}: {exc}"
    if answer is None:
        return "unavailable: the user did not answer"
    return f"user answered: {answer}"

def _memory(args: dict[str, Any], ctx: ToolContext) -> str:
    """卡 44：list / recall / forget。只读 active + archive。"""
    store = ctx.services.doc
    if store is None:
        raise ToolError("memory is not available")
    action = str(args.get("action") or "list")
    if action == "list":
        store.load()
        stats = store.stats()
        return (
            f"notes={stats['notes']} pinned={stats['pinned']} "
            f"expired={stats['expired']} evicted={stats['evicted']} "
            f"bytes={stats['bytes']}"
        )
    if action == "recall":
        query = str(args.get("query") or "")
        if not query:
            raise ToolError("query is required for recall")
        hits = store.recall(query)
        if not hits:
            return "no matches"
        return "\n".join(f"{note.id} [{note.created}] {note.text}" for note in hits)
    if action == "forget":
        target = str(args.get("id") or "")
        if not target:
            raise ToolError("id is required for forget")
        return "forgotten (moved to archive)" if store.forget(target) else "unknown id"
    raise ToolError("action must be list/recall/forget")


def _goal_complete(args: dict[str, Any], ctx: ToolContext) -> str:
    """模型主动声明目标完成：没有任务板时也能干净收尾。"""
    goal = ctx.services.goal
    if goal is None:
        raise ToolError("no active goal")
    summary = str(args.get("summary") or "").strip()
    goal.completed = True
    goal.completed_summary = summary
    return f"goal marked complete: {summary or '(no summary)'}"


def _todo(args: dict[str, Any], ctx: ToolContext) -> str:
    raw = args.get("items")
    if not isinstance(raw, list) or not raw:
        raise ToolError("items must be a non-empty list of {text, status}")
    items: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ToolError("each item must be an object with text and status")
        text_value = str(entry.get("text") or "").strip()
        status = str(entry.get("status") or "").strip()
        if not text_value:
            raise ToolError("item text must be non-empty")
        if status not in TODO_STATUSES:
            raise ToolError(f"status must be one of {TODO_STATUSES}, got {status!r}")
        items.append({"text": text_value, "status": status})
    sink = ctx.services.todo_sink
    if sink is None:
        raise ToolError("todo is not available in this workspace")
    sink(items)  # 写进事件日志，回放时能重建
    return render_todos(items)


def register(registry, shell_name: str) -> None:
    registry.register(
        ToolSpec(
            name="todo",
            description=(
                "Replace the current task list. Pass every item each time. "
                "status is pending | doing | done. Use it to plan multi-step work "
                "and keep it updated as you go."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "status": {"type": "string", "enum": list(TODO_STATUSES)},
                            },
                            "required": ["text", "status"],
                        },
                    }
                },
                "required": ["items"],
            },
            risk="read",
            handler=_todo,
        )
    )
    registry.register(
        ToolSpec(
            name="memory",
            description=(
                "Inspect or search the AGENTS.md notes. action=list returns counts, "
                "action=recall runs a regex over active + archived notes, "
                "action=forget moves a note to the archive."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "recall", "forget"]},
                    "query": {"type": "string"},
                    "id": {"type": "string"},
                },
                "required": ["action"],
            },
            risk="read",
            handler=_memory,
        )
    )
    registry.register(
        ToolSpec(
            name="goal_complete",
            description=(
                "Declare the current goal finished. Use it when the goal is met but "
                "there is no task board, or when no further file changes are needed."
            ),
            parameters={
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": [],
            },
            risk="read",
            handler=_goal_complete,
        )
    )
    registry.register(
        ToolSpec(
            name="task",
            description=(
                "Delegate a self-contained subtask to a subagent with a fresh context. "
                "The subagent only has read/grep/glob/ls. Returns its final text only."
            ),
            parameters={
                "type": "object",
                "properties": {"description": {"type": "string"}, "max_steps": {"type": "integer", "default": 12}},
                "required": ["description"],
            },
            risk="read",
            handler=_task,
        )
    )
    registry.register(
        ToolSpec(
            name="team",
            description=(
                "Run several subagents concurrently (bounded pool) and collect their "
                "final texts in input order. Use it when subtasks are independent."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tasks": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                    "max_steps": {"type": "integer", "default": 12},
                },
                "required": ["tasks"],
            },
            risk="read",
            handler=_team,
        )
    )
    registry.register(
        ToolSpec(
            name="skill",
            description=(
                "List or load reusable skill instructions. "
                "action=list returns names and descriptions; action=load brings the body "
                "into this turn's context (single skill, max 32KB)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "load"]},
                    "name": {"type": "string"},
                },
                "required": ["action"],
            },
            risk="read",
            handler=_skill,
        )
    )
    registry.register(
        ToolSpec(
            name="ask_user",
            description=(
                "Ask the human a question when you are genuinely blocked on a decision. "
                "Provide options when the answer is a choice. In non-interactive runs "
                "this returns unavailable and you must decide yourself."
            ),
            parameters={
                "type": "object",
                "properties": {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}},
                "required": ["question"],
            },
            risk="read",
            handler=_ask_user,
        )
    )
