"""shell 与后台任务工具：bash/bash_bg/job_*。"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ...boundary import clean_env
from .. import args as a
from ..core import ToolError, ToolContext, ToolSpec
from ...shell import shell_hint


def _sandbox_argv(shell_argv: list[str]) -> list[str]:
    """网络隔离：Linux 用 `unshare -n` 起一个无网络的命名空间。

    不支持/失败时**明确报错**，绝不静默放行——否则"沙箱"就成了谎言。
    """
    if os.name != "posix":
        raise ToolError("sandbox_network is only supported on Linux (unshare -n)")
    probe = subprocess.run(
        ["unshare", "-n", "true"], capture_output=True, timeout=10
    )
    if probe.returncode != 0:
        raise ToolError(
            "sandbox_network requires 'unshare -n' (user namespaces enabled): "
            + probe.stderr.decode("utf-8", "replace").strip()
        )
    return ["unshare", "-n", *shell_argv]

def _decode_output(raw: bytes | str | None) -> str:
    """子进程输出解码：先 utf-8，再 gbk（中文 Windows 的 cmd 输出），最后兜底。"""
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _kill_tree(proc: subprocess.Popen) -> None:
    """杀掉整个进程组——只杀父进程会留下孙子进程。"""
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

def _jobs(ctx: ToolContext):
    manager = ctx.services.jobs
    if manager is None:
        raise ToolError("background jobs are not available in this workspace")
    return manager


def _bash_bg(args: dict[str, Any], ctx: ToolContext) -> str:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string")
    shell = ctx.shell
    if shell is None:
        raise ToolError("no shell configured for this workspace")
    hint = shell_hint(shell, command)
    if hint is not None:
        raise ToolError(hint)
    if getattr(ctx.services.config, "sandbox_network", False):
        raise ToolError("sandbox_network is not supported for background jobs yet")
    timeout_s = float(ctx.services.tool_timeout_s or 120.0)
    job = _jobs(ctx).start(shell, command, ctx.workspace, timeout_s=timeout_s)
    return f"started {job.id} pid={job.pid} log=jobs/{job.log_path.name}"


def _job_output(args: dict[str, Any], ctx: ToolContext) -> str:
    job_id = str(args.get("job_id") or "")
    if not job_id:
        raise ToolError("job_id is required")
    offset = int(args.get("offset", 0) or 0)
    result = _jobs(ctx).output(job_id, offset)
    if not result.get("ok"):
        raise ToolError(result.get("error", "job not found"))
    header = f"[{result['status']}] next_offset={result['next_offset']}"
    if result.get("truncated"):
        header += " (truncated to last 2MB)"
    text = result.get("text") or ""
    return header + ("\n" + text if text else "\n(no new output)")


def _job_list(args: dict[str, Any], ctx: ToolContext) -> str:
    rows = _jobs(ctx).listing()
    if not rows:
        return "no background jobs"
    return "\n".join(
        f"{row['id']}  {row['status']:14s} pid={row['pid']:<7d} {row['elapsed_s']:6.1f}s  {row['command']}"
        for row in rows
    )


def _job_kill(args: dict[str, Any], ctx: ToolContext) -> str:
    job_id = str(args.get("job_id") or "")
    if not job_id:
        raise ToolError("job_id is required")
    ok, detail = _jobs(ctx).kill(job_id)
    if not ok:
        raise ToolError(f"could not kill {detail}")
    return detail

class _PipeReader:
    """后台读线程：把管道读进缓冲区。

    关键点：主流程**不等 EOF**。kill 之后如果孙进程还握着管道，
    EOF 可能永远不来——这就是原来 communicate() 卡死的原因。
    """

    def __init__(self, stream) -> None:
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self.stream = stream
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        try:
            while True:
                chunk = self.stream.read1(65536) if hasattr(self.stream, "read1") else self.stream.read(65536)
                if not chunk:
                    break
                with self._lock:
                    self._buffer.extend(chunk)
        except (ValueError, OSError):
            pass

    def snapshot(self) -> bytes:
        with self._lock:
            return bytes(self._buffer)

    def join(self, timeout: float) -> None:
        self.thread.join(timeout)


def _bash(args: dict[str, Any], ctx: ToolContext) -> str:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must be a non-empty string")
    shell = ctx.shell
    if shell is None:
        raise ToolError("no shell configured for this workspace")
    hint = shell_hint(shell, command)
    if hint is not None:
        raise ToolError(hint)

    # 卡 15/25：硬截止来自配置，模型给的 timeout_ms 只能往小调
    ceiling = float(ctx.services.tool_timeout_s or 120.0)
    timeout_ms = min(int(args.get("timeout_ms") or ceiling * 1000), int(ceiling * 1000))
    timeout_s = max(0.1, timeout_ms / 1000.0)

    popen_kwargs: dict[str, Any] = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(
        shell.wrap(command) if not getattr(ctx.services.config, "sandbox_network", False)
        else _sandbox_argv(shell.wrap(command)),
        cwd=str(ctx.workspace),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=clean_env(),  # 卡 21：子进程不该继承 *_KEY / *_TOKEN
        **popen_kwargs,
    )
    out_reader = _PipeReader(proc.stdout)
    err_reader = _PipeReader(proc.stderr)
    timed_out = False
    cancelled = False
    cancel = getattr(ctx, "cancel", None)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            proc.wait(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                # 用户点了停止：立刻杀掉进程组，不必等工具超时
                cancelled = True
                _kill_tree(proc)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_tree(proc)
                break

    # 只给读线程很短的收尾时间：拖下去就是在等一个可能永远不来的 EOF
    out_reader.join(0.3)
    err_reader.join(0.3)
    stdout = _decode_output(out_reader.snapshot())
    stderr = _decode_output(err_reader.snapshot())
    if cancelled:
        raise ToolError("cancelled")
    if timed_out:
        partial = (stdout + stderr).strip()
        raise ToolError(
            f"command timed out after {timeout_ms}ms (process group killed); "
            f"partial output:\n{partial or '(none)'}"
        )
    parts = []
    if stdout:
        parts.append(stdout.rstrip("\n"))
    if stderr:
        parts.append(f"[stderr]\n{stderr.rstrip(chr(10))}")
    body = "\n".join(parts) if parts else "(no output)"
    if proc.returncode != 0:
        raise ToolError(f"exit code {proc.returncode}\n{body}")
    return body


def register(registry, shell_name: str) -> None:
    registry.register(
        ToolSpec(
            name="bash_bg",
            description=(
                f"Run a command through {shell_name} in the background and return a job id. "
                "Use job_output to read incremental output, job_kill to stop it."
            ),
            risk="danger",
            handler=_bash_bg,
            args_model=a.BashBgArgs,
        )
    )
    registry.register(
        ToolSpec(
            name="job_output",
            description="Read new output from a background job. Pass the previous next_offset.",
            risk="read",
            handler=_job_output,
            args_model=a.JobOutputArgs,
        )
    )
    registry.register(
        ToolSpec(
            name="job_list",
            description="List background jobs with status, pid and elapsed time.",
            risk="read",
            handler=_job_list,
            args_model=a.JobListArgs,
        )
    )
    registry.register(
        ToolSpec(
            name="job_kill",
            description="Kill a background job and its child processes.",
            risk="danger",
            handler=_job_kill,
            args_model=a.JobKillArgs,
        )
    )
    registry.register(
        ToolSpec(
            name="bash",
            description=(
                f"Run a command through {shell_name} on this host. "
                "Use for tests and git. Prefer ls/glob/read over shell listing. "
                f"If {shell_name} is PowerShell, merge stderr+stdout with `*>&1 | ...`, "
                "not `2>&1 | ...` (2>&1 turns stderr into a NativeCommandError record)."
            ),
            risk="danger",
            handler=_bash,
            args_model=a.BashArgs,
        )
    )
