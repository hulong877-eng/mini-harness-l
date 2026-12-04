"""卡 34：board 工具（一个工具 + action 枚举，不再一动作一工具）。"""

from __future__ import annotations

from typing import Any

from ..core import ToolContext, ToolError, ToolSpec


def _store(ctx: ToolContext):
    store = ctx.services.board
    if store is None:
        raise ToolError("board is not available")
    return store


def _board(args: dict[str, Any], ctx: ToolContext) -> str:
    store = _store(ctx)
    action = args.get("action")
    task_id = args.get("task_id")
    try:
        if action == "create":
            task = store.create(
                args.get("title") or "",
                args.get("depends_on") or [],
                args.get("notes") or "",
            )
            return f"created {task.id} (pending): {task.title}"
        if action == "list":
            tasks = store.list()
            if not tasks:
                return "no tasks"
            lines = [f"{task.id} [{task.status}] {task.title}" for task in tasks]
            done, total, blocked = store.progress()
            return f"{done}/{total} done, {blocked} blocked:\n" + "\n".join(lines)
        if action == "claim":
            task = store.claim(task_id or "", owner="agent")
            return f"claimed {task.id}: {task.title}"
        if action == "done":
            task = store.done(task_id or "", args.get("result") or "")
            return f"done {task.id}: {task.title}"
        if action == "update":
            task = store.update(
                task_id or "",
                title=args.get("title"),
                status=args.get("status"),
                depends_on=args.get("depends_on"),
                notes=args.get("notes"),
            )
            return f"updated {task.id}: status={task.status}"
        raise ToolError("action must be one of create/list/claim/done/update")
    except Exception as exc:  # noqa: BLE001 —— TaskError/ConflictError 转成工具错误
        from ...tasks import TaskError

        if isinstance(exc, TaskError):
            raise ToolError(str(exc)) from None
        raise


def register(registry, shell_name: str) -> None:
    registry.register(
        ToolSpec(
            name="board",
            description=(
                "Persistent task board for long multi-step work (unlike todo, which "
                "is per-turn). action: create/list/claim/done/update. Tasks can have "
                "dependencies; claim requires all deps done. Non-list actions write "
                "task files and therefore require approval."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["create", "list", "claim", "done", "update"],
                    },
                    "task_id": {"type": "string"},
                    "title": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "result": {"type": "string"},
                    "status": {"type": "string", "enum": ["pending", "doing", "done", "blocked"]},
                    "notes": {"type": "string"},
                },
                "required": ["action"],
            },
            risk="read",
            handler=_board,
        )
    )
