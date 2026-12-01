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
import threading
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
    # 卡 11：记录父进程这份句柄。Popen 之后立刻交给子进程继承并关闭，
    # 但字段保留，close() 时可以做幂等收尾（避免重复关闭报错）。
    handle: object | None = None
    thread: threading.Thread | None = None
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
        popen_kwargs: dict = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        else:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        # 关键：不把文件句柄交给子进程，而是接管道、由父进程的泵线程落盘。
        # 交给子进程的话，kill 之后它（或它的孙进程）仍持有文件，
        # Windows 上临时目录清理必然报 WinError 32。
        proc = subprocess.Popen(
            shell.wrap(command),
            cwd=str(workspace),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            **popen_kwargs,
        )
        job = Job(
            id=job_id,
            pid=proc.pid,
            command=command,
            log_path=log_path,
            started_at=time.time(),
            proc=proc,
            handle=proc.stdout,
        )
        job.thread = threading.Thread(
            target=self._pump, args=(job,), name=f"job-pump-{job_id}", daemon=True
        )
        job.thread.start()
        self._jobs[job_id] = job
        return job

    def _pump(self, job: Job) -> None:
        """把子进程输出泵进日志文件，超过 2MB 后继续排空但不再写。"""
        stream = job.handle
        written = 0
        try:
            while True:
                # read1 有多少返回多少；read(n) 会等满 n 字节，增量输出就废了
                chunk = stream.read1(4096) if stream is not None else b""
                if not chunk:
                    break
                if written >= MAX_LOG_BYTES:
                    continue  # 排空管道，避免子进程阻塞
                piece = chunk[: MAX_LOG_BYTES - written]
                with job.log_path.open("ab") as handle:
                    handle.write(piece)
                written += len(piece)
        except (ValueError, OSError):
            pass
        finally:
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
            job.handle = None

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
            # 必须 reap：不 wait 的话子进程会变僵尸，os.kill(pid, 0) 对僵尸仍返回成功，
            # 于是"杀掉了"会被误判成"还活着"（CI 上就是这么挂的）。
            try:
                job.proc.wait(timeout=KILL_WAIT_S)
            except subprocess.TimeoutExpired:
                pass
            alive = job.proc.poll() is None
        else:
            try:
                os.kill(job.pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.time() + KILL_WAIT_S
            while time.time() < deadline and pid_alive(job.pid):
                time.sleep(0.05)
            alive = pid_alive(job.pid)
        job.killed = True
        job.exit_code = job.proc.returncode if job.proc is not None else None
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

    def close(self) -> int:
        """卡 11：进程退出前收尾——杀掉存活 job、等它们真的结束、关掉残留句柄。

        这是 Windows 上 PermissionError 的根因：被 kill 的子进程仍短暂持有日志文件，
        临时目录清理就会失败。
        """
        closed = 0
        for job in list(self._jobs.values()):
            if job.status().startswith("running"):
                if job.proc is not None:
                    _kill_tree(job.proc)
                try:
                    if job.proc is not None:
                        job.proc.wait(timeout=KILL_WAIT_S)
                except (subprocess.TimeoutExpired, OSError):
                    pass
                job.killed = True
                closed += 1
            if job.thread is not None:
                job.thread.join(timeout=KILL_WAIT_S)
        return closed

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
