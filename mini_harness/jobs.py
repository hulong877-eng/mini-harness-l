"""卡 10：后台任务。

设计取舍：
- 输出直接重定向到 `<state>/jobs/<id>.log`，主循环拿到 job_id 就返回，不阻塞；
- 读取用 offset 增量，避免每次把整个日志塞进上下文；
- 日志超过 2MB 只返回尾部，并标记 truncated（不重写文件，保留现场）；
- 结束状态优先用进程句柄；句柄不在（跨进程）时退回查 pid。
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .shell import Shell

MAX_LOG_BYTES = 2 * 1024 * 1024
KILL_WAIT_S = 2.0


@dataclass
class Job:
    id: str
    pid: int
    command: str
    log_path: Path
    started_at: float
    proc: subprocess.Popen | None = None
    killed: bool = False
    exit_code: int | None = None
    extra: dict = field(default_factory=dict)

    def status(self) -> str:
        if self.killed:
            return "killed"
        if self.proc is not None:
            code = self.proc.poll()
            if code is None:
                return "running"
            self.exit_code = code
            return f"exited({code})"
        # 跨进程：没有句柄，只能看 pid 还在不在
        return "running" if pid_alive(self.pid) else "exited(unknown)"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "posix":
            os.kill(pid, 0)
        else:
            completed = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,
                text=True,
                errors="replace",
            )
            return str(pid) in (completed.stdout or "")
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
    except (ProcessLookupError, OSError):
        proc.kill()


class JobManager:
    def __init__(self, jobs_dir: Path) -> None:
        self.jobs_dir = Path(jobs_dir)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, Job] = {}
        self._counter = 0

    # ---------- 生命周期 ----------

    def start(self, shell: Shell, command: str, workspace: Path) -> Job:
        self._counter += 1
        job_id = f"job-{int(time.time())}-{self._counter}"
        log_path = self.jobs_dir / f"{job_id}.log"
        handle = open(log_path, "ab")
        popen_kwargs: dict = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        else:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            proc = subprocess.Popen(
                shell.wrap(command),
                cwd=str(workspace),
                stdout=handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                **popen_kwargs,
            )
        finally:
            # 子进程已经继承了句柄，父进程这边可以关掉
            handle.close()

        job = Job(
            id=job_id,
            pid=proc.pid,
            command=command,
            log_path=log_path,
            started_at=time.time(),
            proc=proc,
        )
        self._jobs[job_id] = job
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def kill(self, job_id: str) -> tuple[bool, str]:
        job = self._jobs.get(job_id)
        if job is None:
            return False, f"unknown job {job_id}"
        if job.status().startswith("exited"):
            return True, f"{job_id} already {job.status()}"
        if job.proc is not None:
            _kill_tree(job.proc)
        else:
            try:
                os.kill(job.pid, signal.SIGKILL)
            except OSError:
                pass
        job.killed = True

        deadline = time.time() + KILL_WAIT_S
        while time.time() < deadline and pid_alive(job.pid):
            time.sleep(0.05)
        alive = pid_alive(job.pid)
        return (not alive), f"{job_id} pid={job.pid} alive={alive}"

    # ---------- 读取 ----------

    def output(self, job_id: str, offset: int = 0) -> dict:
        job = self._jobs.get(job_id)
        if job is None:
            return {"ok": False, "error": f"unknown job {job_id}"}
        if not job.log_path.is_file():
            return {"ok": True, "text": "", "next_offset": offset, "status": job.status()}

        size = job.log_path.stat().st_size
        start = max(0, offset)
        truncated = False
        if size - start > MAX_LOG_BYTES:
            start = size - MAX_LOG_BYTES
            truncated = True
        with job.log_path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read()
        return {
            "ok": True,
            "text": chunk.decode("utf-8", errors="replace"),
            "next_offset": start + len(chunk),
            "status": job.status(),
            "truncated": truncated,
        }

    def listing(self) -> list[dict]:
        out = []
        now = time.time()
        for job in self._jobs.values():
            out.append(
                {
                    "id": job.id,
                    "pid": job.pid,
                    "status": job.status(),
                    "elapsed_s": round(now - job.started_at, 1),
                    "command": job.command[:80],
                }
            )
        return sorted(out, key=lambda item: item["id"])
