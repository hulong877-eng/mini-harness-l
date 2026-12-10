"""工具参数模型（pydantic）。

设计文档 `概要设计.md:328`：pydantic 做 schema 与事件校验。这里把 23 个工具的
参数各定义一个 `BaseModel`：`model_json_schema()` 直接生成工具 schema，
`_execute_one` 里 `model_validate` 校验并做类型收敛，schema 与校验一体。

`extra="allow"`：允许模型多传字段而不炸（与 events 同策略）；已声明的字段
类型仍会被校验。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Args(BaseModel):
    model_config = ConfigDict(extra="allow")


# ---- fs 工具 ----


class LsArgs(_Args):
    path: str = "."
    ignore: list[str] | None = None
    depth: int = 3
    limit: int = 200


class GlobArgs(_Args):
    pattern: str
    path: str = "."
    limit: int = 200


class ReadArgs(_Args):
    path: str
    offset: int = 1
    limit: int = 2000


class WriteArgs(_Args):
    path: str
    content: str


class EditArgs(_Args):
    path: str
    old_string: str
    new_string: str
    replace_all: bool = False


class GrepArgs(_Args):
    pattern: str
    path: str = "."
    include: str | None = None
    limit: int = 250


class PresentArgs(_Args):
    files: list[str]
    note: str | None = None


class ApplyPatchArgs(_Args):
    patch: str


# ---- shell 工具 ----


class BashArgs(_Args):
    command: str
    timeout_ms: int = 60000


class BashBgArgs(_Args):
    command: str


class JobOutputArgs(_Args):
    job_id: str
    offset: int = 0


class JobListArgs(_Args):
    pass


class JobKillArgs(_Args):
    job_id: str


# ---- meta 工具 ----


class TodoItem(_Args):
    text: str
    status: Literal["pending", "doing", "done"]


class TodoArgs(_Args):
    items: list[TodoItem]


class MemoryArgs(_Args):
    action: Literal["list", "recall", "forget", "remember"]
    query: str | None = None
    id: str | None = None
    note: str | None = None
    ttl: str | None = None
    pinned: bool | None = None


class GoalCompleteArgs(_Args):
    summary: str | None = None


class TaskArgs(_Args):
    description: str
    max_steps: int = 12


class TeamArgs(_Args):
    tasks: list[str]
    max_steps: int = 12


class SkillArgs(_Args):
    action: Literal["list", "load"]
    name: str | None = None


class AskUserArgs(_Args):
    question: str
    options: list[str] | None = None


# ---- web 工具 ----


class WebSearchArgs(_Args):
    queries: list[str]
    count: int = 5


class WebFetchArgs(_Args):
    url: str
