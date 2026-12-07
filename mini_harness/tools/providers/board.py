"""卡 34：board 工具（一个工具 + action 枚举，不再一动作一工具）。

参数模型用 pydantic（卡 45-args）：schema 与校验一体，`model_json_schema()`
直接生成工具 schema，`_execute_one` 里先校验再执行。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..core import ToolContext, ToolError, ToolSpec


class BoardArgs(BaseModel):
    model_config = ConfigDict(extra="allow")

    action: Literal["create", "list", "claim", "done", "update", "log"]
    task_id: str | None = None
    title: str | None = None
    depends_on: list[str] | None = None
    result: str | None = None
    status: Literal["pending", "doing", "done", "blocked"] | None = None
    notes: str | None = None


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
            done_ids = {task.id for task in tasks if task.status == "done"}
            lines = []
            for task in tasks:
                deps = ""
                if task.depends_on:
                    marks = [f"{dep}{'✓' if dep in done_ids else '…'}" for dep in task.depends_on]
                    deps = f"  deps: {', '.join(marks)}"
                owner = f"  owner: {task.owner}" if task.owner else ""
                lines.append(f"{task.id} [{task.status}] {task.title}{deps}{owner}")
            done, total, blocked = store.progress()
            return f"{done}/{total} done, {blocked} blocked:\n" + "\n".join(lines)
        if action == "log":
            rows = store.journal(limit=int(args.get("limit") or 20))
            if not rows:
                return "no board events yet"
            return "\n".join(
                f"{row.get('ts')} {row.get('event')} {row.get('task_id')} "
                f"[{row.get('status')}] v{row.get('version')}"
                + (f" deps={row.get('depends_on')}" if row.get("depends_on") else "")
                for row in rows
            )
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
        raise ToolError("action must be one of create/list/claim/done/update/log")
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
                "is per-turn). action: create/list/claim/done/update/log. Tasks can have "
                "dependencies; claim requires all deps done; every mutation is appended to "
                "journal.jsonl and log returns the recent ones. Non-list actions write "
                "task files and therefore require approval."
            ),
            risk="read",
            handler=_board,
            args_model=BoardArgs,
        )
    )
