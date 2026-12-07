"""卡 34：跨轮持久任务板（TaskStore）。

比 todo 高一个量级：任务带依赖、可 claim、有版本号、落盘、跨进程恢复。
todo 是"本轮临时清单"，board 是"长任务骨架"。

并发 claim 用 CAS：读到的 version 必须等于写回前的 version，否则冲突。
配合每任务一个 .lock 文件（O_EXCL）保证跨进程也只有一个 winner。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

TASK_ID_RE = re.compile(r"t-[0-9a-f]{8}")
LOCK_STALE_S = 90.0   # 没有心跳这么久才算陈旧
LOCK_HEARTBEAT_S = 10.0  # 持有者每隔这么久刷新一次锁的 mtime

STATUSES = ("pending", "doing", "done", "blocked")


class TaskError(RuntimeError):
    pass


class ConflictError(TaskError):
    pass


@dataclass
class Task:
    id: str
    title: str
    status: str = "pending"
    depends_on: list[str] = field(default_factory=list)
    owner: str | None = None
    version: int = 1
    created_at: str = ""
    updated_at: str = ""
    result: str | None = None
    notes: str = ""

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "depends_on": list(self.depends_on),
            "owner": self.owner,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "result": self.result,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Task":
        return cls(
            id=str(data["id"]),
            title=str(data.get("title", "")),
            status=str(data.get("status", "pending")),
            depends_on=[str(item) for item in data.get("depends_on", [])],
            owner=data.get("owner"),
            version=int(data.get("version", 1)),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            result=data.get("result"),
            notes=str(data.get("notes", "")),
        )


class TaskStore:
    def __init__(
        self,
        root: Path,
        *,
        stale_s: float = LOCK_STALE_S,
        heartbeat_s: float = LOCK_HEARTBEAT_S,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # 可注入：测试用小阈值，不用真等 90 秒
        self._stale_s = float(stale_s)
        self._heartbeat_s = float(heartbeat_s)
        self.journal_path = self.root / "journal.jsonl"

    # ---------- IO ----------

    def _path(self, task_id: str) -> Path:
        # P2-1：id 只允许自己生成的形状；否则 "a/b" 会炸 FileNotFoundError、
        # 300 字符会炸 OSError，模型看到的是原生异常噪声而不是 TaskError。
        if not TASK_ID_RE.fullmatch(task_id or ""):
            raise TaskError(f"invalid task id: {task_id!r}")
        return self.root / f"{task_id}.json"

    def _read(self, task_id: str) -> Task | None:
        path = self._path(task_id)
        if not path.is_file():
            return None
        try:
            return Task.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, KeyError, ValueError):
            return None  # 被改坏的任务当作不存在，由 list() 单独 warning

    def _atomic_write(self, task: Task) -> None:
        task.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        path = self._path(task.id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(task.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)  # 原子替换

    def _append_event(self, event: str, task: Task, actor: str | None = None) -> None:
        """卡 48：任务变更的只追加日志（对齐 DSH agent-team 的 journal）。

        任务文件是"当前状态"，journal 是"怎么变成这个状态"——
        出问题能回放，不用靠任务文件反推。
        """
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "event": event,
            "task_id": task.id,
            "status": task.status,
            "version": task.version,
            "depends_on": list(task.depends_on),
            "owner": task.owner,
            "actor": actor,
        }
        try:
            with self.journal_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            # 日志写不进去不该让任务操作失败
            pass

    def journal(self, limit: int = 20) -> list[dict]:
        """最近 limit 条任务变更（新的在后）。"""
        if not self.journal_path.is_file():
            return []
        rows: list[dict] = []
        try:
            for line in self.journal_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError:
            return []
        return rows[-max(1, int(limit)):]

    def _lock(self, task_id: str):
        """每任务一个 .lock 文件，跨进程互斥；持有者死了或过期可接管。

        P1-1：只有 O_EXCL 的话，agent 在 claim 中途被杀就留下永久锁，
        任务再也 claim 不了（"re-list" 当然没用）。
        """
        self._path(task_id)  # 顺带校验 id
        lock_path = self.root / f"{task_id}.lock"
        for _ in range(2):  # 一次正常抢锁 + 一次接管后重试
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = self._read_lock(lock_path)
                if holder is not None:
                    pid, stamp = holder
                    if self._holder_alive(pid) and (time.time() - stamp) < self._stale_s:
                        raise ConflictError(
                            f"conflict: {task_id} is being modified by pid={pid}; re-list"
                        ) from None
                # 持有者已死 / 锁过期 / 锁文件损坏 -> 接管
                try:
                    os.unlink(lock_path)
                except OSError:
                    pass
                continue
            os.write(fd, f"{os.getpid()}".encode("ascii"))
            return _LockHandle(fd, lock_path, stale_check_s=self._stale_s)
        raise ConflictError(f"conflict: {task_id} lock is contended; retry later")

    @staticmethod
    def _read_lock(lock_path: Path) -> tuple[int, float] | None:
        """pid 在文件内容里，时间戳用 mtime——心跳只是 os.utime，不需要重写内容。"""
        try:
            raw = lock_path.read_text(encoding="ascii", errors="replace").split()
            pid = int(raw[0])
            return pid, lock_path.stat().st_mtime
        except (OSError, ValueError, IndexError):
            return None

    @staticmethod
    def _holder_alive(pid: int) -> bool:
        from .jobs import pid_alive

        return pid_alive(pid)

    # ---------- 依赖 ----------

    def _dep_map(self) -> dict[str, set[str]]:
        graph: dict[str, set[str]] = {}
        for task in self.list():
            graph[task.id] = set(task.depends_on)
        return graph

    def _detect_cycle(self, graph: dict[str, set[str]]) -> bool:
        WHITE, GRAY, BLACK = 0, 1, 2
        color: dict[str, int] = {}

        def visit(node: str) -> bool:
            color[node] = GRAY
            for child in graph.get(node, ()):
                if color.get(child, WHITE) == GRAY:
                    return True
                if color.get(child, WHITE) == WHITE and visit(child):
                    return True
            color[node] = BLACK
            return False

        for node in list(graph):
            if color.get(node, WHITE) == WHITE and visit(node):
                return True
        return False

    def _incomplete_dependencies(self, task: Task) -> list[str]:
        missing = []
        for dep_id in task.depends_on:
            dep = self._read(dep_id)
            if dep is None or dep.status != "done":
                missing.append(dep_id)
        return missing

    # ---------- 操作 ----------

    def create(self, title: str, depends_on: list[str] | None = None, notes: str = "") -> Task:
        title = (title or "").strip()
        if not title:
            raise TaskError("title must be non-empty")
        depends_on = list(dict.fromkeys(depends_on or []))  # 去重
        missing = [dep for dep in depends_on if self._read(dep) is None]
        if missing:
            raise TaskError(f"depends_on references missing task(s): {', '.join(missing)}")

        task = Task(
            id=f"t-{uuid.uuid4().hex[:8]}",
            title=title,
            depends_on=depends_on,
            status="pending",
            version=1,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            notes=notes,
        )
        # 依赖图 + 新节点；成环直接拒，不落盘
        graph = self._dep_map()
        graph[task.id] = set(task.depends_on)
        if self._detect_cycle(graph):
            raise TaskError(f"dependencies would form a cycle involving {task.id}")
        self._atomic_write(task)
        self._append_event("created", task)
        return task

    def list(self) -> list[Task]:
        tasks = []
        for path in sorted(self.root.glob("*.json")):
            try:
                task = Task.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, KeyError, ValueError):
                print(f"[board] warning: skipping corrupt task file {path.name}", file=__import__("sys").stderr)
                continue
            tasks.append(task)
        return tasks

    def get(self, task_id: str) -> Task | None:
        return self._read(task_id)

    def claim(self, task_id: str, owner: str = "agent") -> Task:
        with self._lock(task_id):
            task = self._read(task_id)
            if task is None:
                raise TaskError(f"unknown task: {task_id}")
            if task.status == "blocked":
                raise TaskError(f"task {task_id} is blocked")
            if task.status == "doing":
                raise TaskError(f"task {task_id} is already claimed by {task.owner or 'another agent'}")
            if task.status == "done":
                raise TaskError(f"task {task_id} is already done")
            missing = self._incomplete_dependencies(task)
            if missing:
                raise TaskError(f"task {task_id} still depends on: {', '.join(missing)}")
            task.status = "doing"
            task.owner = owner
            task.version += 1
            self._atomic_write(task)
            self._append_event("claimed", task, actor=owner)
            return task

    def done(self, task_id: str, result: str = "") -> Task:
        with self._lock(task_id):
            task = self._read(task_id)
            if task is None:
                raise TaskError(f"unknown task: {task_id}")
            if task.status == "done":
                return task  # 幂等：终态不报错、不 bump version
            task.status = "done"
            task.result = result or ""
            task.owner = None
            task.version += 1
            self._atomic_write(task)
            self._append_event("done", task)
            return task

    def update(self, task_id: str, *, title: str | None = None, status: str | None = None,
               depends_on: list[str] | None = None, notes: str | None = None) -> Task:
        with self._lock(task_id):
            task = self._read(task_id)
            if task is None:
                raise TaskError(f"unknown task: {task_id}")
            if title is not None:
                task.title = title.strip() or task.title
            if status is not None:
                if status not in STATUSES:
                    raise TaskError(f"status must be one of {STATUSES}")
                task.status = status
            if notes is not None:
                task.notes = notes
            if depends_on is not None:
                deps = list(dict.fromkeys(depends_on))
                missing = [dep for dep in deps if dep != task_id and self._read(dep) is None]
                if missing:
                    raise TaskError(f"depends_on references missing task(s): {', '.join(missing)}")
                graph = self._dep_map()
                graph[task_id] = set(deps)
                if self._detect_cycle(graph):
                    raise TaskError(f"dependencies would form a cycle involving {task_id}")
                task.depends_on = deps
            task.version += 1
            self._atomic_write(task)
            self._append_event("updated", task)
            return task

    # ---------- 卡 39 留接口 ----------

    def all_done(self) -> bool:
        tasks = self.list()
        return bool(tasks) and all(task.status == "done" for task in tasks)

    def progress(self) -> tuple[int, int, int]:
        tasks = self.list()
        done = sum(1 for task in tasks if task.status == "done")
        blocked = sum(1 for task in tasks if task.status == "blocked")
        return done, len(tasks), blocked

    # ---------- system 注入 ----------

    def board_summary(self, max_lines: int = 20) -> str:
        tasks = [task for task in self.list() if task.status != "done"]
        if not tasks:
            return ""
        done_ids = {task.id for task in self.list() if task.status == "done"}
        lines = []
        for task in tasks[:max_lines]:
            deps = []
            for dep in task.depends_on:
                deps.append(f"{dep}{'✓' if dep in done_ids else ''}")
            deps_text = f"  deps: {', '.join(deps)}" if deps else ""
            title = " ".join(str(task.title).split())[:120]  # P2-2：不把换行/超长塞进 system
            lines.append(f"[{task.status}] {task.id}  {title}{deps_text}")
        done, total, blocked = self.progress()
        header = f"未完成 {total - done} / 共 {total}；阻塞 {blocked}"
        if len(tasks) > max_lines:
            header += f"（还有 {len(tasks) - max_lines} 个未显示）"
        return header + "\n" + "\n".join(lines)


class _LockHandle:
    """锁句柄：持锁期间每 heartbeat_s 刷新一次 mtime（心跳）。

    心跳的意义：区分"持有者活着且在干活"和"持有者还活着但卡死了"。
    没有心跳，90 秒后的锁就无法判断该不该接管；有心跳，卡死会自然变陈旧。
    """

    def __init__(self, fd: int, path: Path, *, stale_check_s: float = LOCK_STALE_S) -> None:
        self._fd = fd
        self._path = path
        self._stop = threading.Event()
        self._interval = max(0.01, stale_check_s / 9.0)
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                os.utime(self._path)  # 只刷新 mtime，不重写内容
            except OSError:
                return

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self._stop.set()
        try:
            self._thread.join(timeout=1.0)
        except RuntimeError:
            pass
        os.close(self._fd)
        try:
            os.unlink(self._path)
        except OSError:
            pass
