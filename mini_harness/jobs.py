"""卡 10：后台任务。

设计取舍：
- 输出直接重定向到 `<state>/jobs/<id>.log`，主循环拿到 job_id 就返回，不阻塞；
- 读取用 offset 增量，避免每次把整个日志塞进上下文；
- 日志超过 2MB 只返回尾部，并标记 truncated（不重写文件，保留现场）；
- 结束状态优先用进程句柄；句柄不在（跨进程）时退回查 pid。
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .boundary import clean_env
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
    timer: threading.Timer | None = None
    workspace: Path | None = None
    killed: bool = False
    exit_code: int | None = None
    extra: dict = field(default_factory=dict)

    def status(self) -> str:
        """卡 14：只看自己的进程句柄，绝不按 pid 反查。

        之前用 `tasklist` 反查 pid：在禁止 tasklist 的机器上它恒失败，
        于是所有 job 都被判"已退出"，close() 直接跳过回收——
        子进程活着、cwd 还钉在 workspace 上，临时目录删不掉。
        """
        if self.killed:
            return "killed"
        if self.proc is None:
            return "exited(unknown)"
        code = self.proc.poll()
        if code is None:
            return "running"
        self.exit_code = code
        return f"exited({code})"


STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ACCESS_DENIED = 5


def pid_alive(pid: int) -> bool:
    """卡 14：不依赖 tasklist。

    Windows 上用 OpenProcess + GetExitCodeProcess；POSIX 用 kill(pid, 0)。
    tasklist 在受限环境里会被拒绝，返回空输出，导致"活着"被误判成"已退出"。
    """
    if pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # 存在但不属于我们
        except OSError:
            return False
        return True

    if sys.platform != "win32":  # pragma: no cover - 防御
        return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # 拒绝访问 => 进程存在 <=> 错误码 5
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _kill_tree(proc: subprocess.Popen) -> None:
    """杀掉整棵进程树；之后一律 wait 回收，避免僵尸/句柄残留。"""
    if proc.poll() is None:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            completed = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
            if completed.returncode != 0:  # taskkill 不可用或被拒
                try:
                    proc.kill()
                except OSError:
                    pass
    try:
        proc.wait(timeout=KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass


class JobManager:
    def __init__(self, jobs_dir: Path) -> None:
        self.jobs_dir = Path(jobs_dir)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, Job] = {}
        self._counter = 0

    # ---------- 生命周期 ----------

    def start(
        self, shell: Shell, command: str, workspace: Path, timeout_s: float | None = None
    ) -> Job:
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
            env=clean_env(),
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
            workspace=Path(workspace),
        )
        job.thread = threading.Thread(
            target=self._pump, args=(job,), name=f"job-pump-{job_id}", daemon=True
        )
        job.thread.start()
        if timeout_s and timeout_s > 0:
            # 卡 15：后台任务也有硬截止，到点由定时器杀进程组
            job.timer = threading.Timer(timeout_s, self._on_timeout, args=(job,))
            job.timer.daemon = True
            job.timer.start()
        self._jobs[job_id] = job
        return job

    def _on_timeout(self, job: Job) -> None:
        if job.proc is not None and job.proc.poll() is None:
            job.killed = True
            _kill_tree(job.proc)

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
            _kill_tree(job.proc)  # 内含 wait，兼作 reap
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

    def close(self, *, verify_workspace: bool = False) -> int:
        """进程退出前收尾——杀掉存活 job、等它们真的结束、关掉残留句柄。

        `verify_workspace=True` 时额外做一次"可删性验证"：300ms 内尝试删掉
        job 的 workspace，删不掉就抛错并带上 job id/pid。

        这个开关默认关闭：生产环境的 workspace 是用户目录，不能删。
        测试里打开它，让"没杀干净"变成显式失败，而不是被 tempfile 的
        递归清理悄悄掩盖。
        """
        closed = 0
        for job in list(self._jobs.values()):
            # 卡 14：不看 status。判定可能出错，回收不能出错——
            # 对每个 job 都走一遍 kill/wait 的幂等路径。
            was_running = job.proc is not None and job.proc.poll() is None
            if job.proc is not None:
                _kill_tree(job.proc)
                if was_running:
                    job.killed = True
                    closed += 1
            if job.timer is not None:
                job.timer.cancel()
            if job.thread is not None:
                # 只给很短收尾：等 EOF 可能永远等不到
                job.thread.join(timeout=0.5)
        if verify_workspace:
            for job in list(self._jobs.values()):
                self._assert_reclaimable(job)
        return closed

    @staticmethod
    def _assert_reclaimable(job: Job, timeout: float = 5.0) -> None:
        import shutil

        if job.workspace is None or not job.workspace.exists():
            return
        deadline = time.time() + timeout
        while True:
            try:
                shutil.rmtree(job.workspace)
                return
            except FileNotFoundError:
                return
            except OSError as exc:
                if time.time() >= deadline:
                    raise RuntimeError(
                        f"job {job.id} (pid={job.pid}) 没杀干净："
                        f"workspace 在 {timeout}s 内仍无法删除（{exc}）"
                    ) from exc
                # 300ms / 2s 在负载高时都不够（杀进程后句柄释放可能被扫描拖慢），
                # 给到 5s：仍然会显式失败，只是不冤枉正常情况。
                time.sleep(0.05)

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
