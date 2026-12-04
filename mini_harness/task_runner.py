"""卡 43：同一进程内的多任务并发。

- 队列按 (priority, seq) 出队，priority 越小越先跑；
- 每个任务独立 state 目录（tasks/<id>/），日志互不串；
- 写工具共用一把全局锁（在 tools.core 的 WRITE_LOCK），只读工具仍并行；
- 取消靠 AgentLoop.cancel()，在下一次 step 边界生效。

刻意不用 asyncio：子 agent 内部是同步阻塞调用，线程模型和它天然匹配。
"""

from __future__ import annotations

import heapq
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

MAX_WORKERS = 4


@dataclass
class TaskHandle:
    id: str
    prompt: str
    priority: int = 0
    status: str = "queued"  # queued | running | done | failed | cancelled
    cancel: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: str | None = None
    state_dir: Path | None = None
    started_at: float | None = None
    finished_at: float | None = None
    seq: int = 0

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "priority": self.priority,
            "prompt": self.prompt[:120],
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class TaskRunner:
    def __init__(
        self,
        config,
        *,
        workers: int = 2,
        state_root: Path | None = None,
        llm_factory: Callable[[], Any] | None = None,
        on_text: Callable | None = None,
    ) -> None:
        if workers < 1:
            raise ValueError("workers must be >= 1")
        self.config = config
        self.workers = min(int(workers), MAX_WORKERS)
        self.workspace = Path(config.workspace)
        self.state_root = Path(state_root) if state_root else self.workspace / ".mini-harness" / "tasks"
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.scheduler_log = self.state_root.parent / "scheduler.jsonl"
        self.llm_factory = llm_factory
        self.on_text = on_text

        self._heap: list[tuple[int, int, TaskHandle]] = []
        self._tasks: dict[str, TaskHandle] = {}
        self._seq = 0
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---------- 对外 ----------

    def submit(self, prompt: str, priority: int = 0) -> TaskHandle:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be non-empty")
        self._seq += 1
        handle = TaskHandle(
            id=f"task-{uuid.uuid4().hex[:6]}",
            prompt=prompt,
            priority=int(priority),
            seq=self._seq,
        )
        handle.state_dir = self.state_root / handle.id
        handle.state_dir.mkdir(parents=True, exist_ok=True)
        with self._cond:
            self._tasks[handle.id] = handle
            heapq.heappush(self._heap, (handle.priority, handle.seq, handle))
            self._cond.notify()
        self._log("submit", handle)
        self._ensure_workers()
        return handle

    def list(self) -> list[TaskHandle]:
        with self._cond:
            return sorted(self._tasks.values(), key=lambda h: h.seq)

    def get(self, task_id: str) -> TaskHandle | None:
        with self._cond:
            return self._tasks.get(task_id)

    def cancel(self, task_id: str) -> bool:
        handle = self.get(task_id)
        if handle is None:
            return False
        handle.cancel.set()
        with self._cond:
            if handle.status == "queued":
                handle.status = "cancelled"
                handle.finished_at = time.time()
        self._log("cancel", handle)
        return True

    def wait(self, task_id: str, timeout: float | None = None) -> TaskHandle | None:
        handle = self.get(task_id)
        if handle is None:
            return None
        deadline = None if timeout is None else time.time() + timeout
        while handle.status in {"queued", "running"}:
            if deadline is not None and time.time() > deadline:
                break
            time.sleep(0.02)
        return handle

    def shutdown(self, timeout: float = 5.0) -> None:
        self._stop.set()
        with self._cond:
            for handle in self._tasks.values():
                if handle.status in {"queued", "running"}:
                    handle.cancel.set()
            self._cond.notify_all()
        for thread in list(self._threads):
            thread.join(timeout=timeout)
        self._threads.clear()

    # ---------- 内部 ----------

    def _log(self, kind: str, handle: TaskHandle) -> None:
        try:
            with self.scheduler_log.open("a", encoding="utf-8") as feed:
                feed.write(
                    json.dumps(
                        {"ts": time.time(), "event": kind, **handle.as_dict()},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except OSError:
            pass

    def _ensure_workers(self) -> None:
        alive = [t for t in self._threads if t.is_alive()]
        self._threads = alive
        while len(self._threads) < self.workers:
            index = len(self._threads) + 1
            thread = threading.Thread(
                target=self._worker, name=f"mh-task-{index}", daemon=True
            )
            self._threads.append(thread)
            thread.start()

    def _take(self) -> TaskHandle | None:
        with self._cond:
            while True:
                if self._stop.is_set():
                    return None
                while self._heap:
                    _, _, handle = heapq.heappop(self._heap)
                    if handle.status != "queued" or handle.cancel.is_set():
                        continue  # 已取消/已处理
                    handle.status = "running"
                    handle.started_at = time.time()
                    return handle
                self._cond.wait(timeout=0.2)

    def _worker(self) -> None:
        from . import build_agent

        while True:
            handle = self._take()
            if handle is None:
                return
            self._log("start", handle)
            agent = None
            try:
                llm = self.llm_factory() if self.llm_factory else None
                agent = build_agent(
                    self.config,
                    llm=llm,
                    state_dir=handle.state_dir,
                    session_id=None,
                    on_text=self.on_text,
                )
                agent.services.task_id = handle.id
                if handle.cancel.is_set():
                    agent.cancel()
                result = agent.run_turn(handle.prompt)
                handle.result = result
                if result.reason == "cancelled" or handle.cancel.is_set():
                    handle.status = "cancelled"
                else:
                    handle.status = "done"
            except Exception as exc:  # noqa: BLE001 —— 单任务失败不能拖垮 runner
                handle.status = "failed"
                handle.error = f"{type(exc).__name__}: {exc}"
            finally:
                if agent is not None:
                    try:
                        agent.close()
                    except Exception:  # noqa: BLE001
                        pass
                handle.finished_at = time.time()
                self._log("finish", handle)
                with self._cond:
                    self._cond.notify_all()
