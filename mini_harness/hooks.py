"""卡 31：hooks。

settings.json 里可以挂四个时机的外部命令：

    {"hooks": {"pre_tool": ["..."], "post_tool": ["..."],
               "session_start": ["..."], "session_end": ["..."]}}

每个 hook 从 stdin 收一条 JSON 事件，退出码非 0 视为拒绝（仅 pre_tool 生效）。
单条超时 5s 强制终止——超时不阻塞主流程，只记一条 notice。

hook 崩了不能拖垮 agent：这里的每个入口都吞异常，把结果变成一次记录。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

HOOK_TIMEOUT_S = 5.0


@dataclass
class HookOutcome:
    command: str
    code: int | None
    output: str
    timed_out: bool = False
    error: str | None = None

    @property
    def allowed(self) -> bool:
        # 超时按"放行 + 记录"处理：HOOK 是增强，不该变成死锁
        return self.timed_out or self.error is not None or self.code == 0

    def reason(self) -> str:
        if self.timed_out:
            return f"hook {self.command!r} timed out after {HOOK_TIMEOUT_S:.0f}s (ignored)"
        if self.error:
            return f"hook {self.command!r} failed: {self.error}"
        return f"hook {self.command!r} exited {self.code}: {self.output.strip()[:500]}"


def run_hooks(commands: list[str], event: dict, cwd: Path | None = None) -> list[HookOutcome]:
    outcomes: list[HookOutcome] = []
    payload = json.dumps(event, ensure_ascii=False)
    for command in commands or []:
        try:
            proc = subprocess.Popen(
                command,
                shell=True,
                cwd=str(cwd) if cwd else None,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            outcomes.append(HookOutcome(command=command, code=None, output="", error=str(exc)))
            continue
        try:
            output, _ = proc.communicate(payload, timeout=HOOK_TIMEOUT_S)
            outcomes.append(HookOutcome(command=command, code=proc.returncode, output=output or ""))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.communicate(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            outcomes.append(HookOutcome(command=command, code=None, output="", timed_out=True))
    return outcomes


def blocking_reason(outcomes: list[HookOutcome]) -> str | None:
    """pre_tool 里第一个明确拒绝的 hook；超时/异常不算拒绝。"""
    for outcome in outcomes:
        if outcome.code not in (None, 0):
            return outcome.reason()
    return None


def notices(outcomes: list[HookOutcome]) -> list[str]:
    """需要写进日志的异常（超时、启动失败、post 阶段失败）。"""
    return [outcome.reason() for outcome in outcomes if outcome.code not in (0,) ]
