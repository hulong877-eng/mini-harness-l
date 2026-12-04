"""Shell 探测：优先 pwsh，回退 cmd（Windows）/ sh（POSIX）。

卡 1 的要求：bash 工具不再用 `shell=True`，而是拿到明确的 (shell_name, argv)，
并把当前 shell 名字写进工具描述——否则模型会一直敲 `ls -la` 然后拿到一堆
"不是内部或外部命令"。
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass

# cmd.exe 上没有这些命令；模型敲了就给它一句人话，而不是让它自己猜
UNIX_ONLY_COMMANDS = {
    "ls", "cat", "grep", "rm", "cp", "mv", "touch", "which", "head", "tail",
    "wc", "find", "sed", "awk", "chmod", "export", "source", "ps", "kill",
}


@dataclass(frozen=True)
class Shell:
    name: str
    argv: list[str]

    def wrap(self, command: str) -> list[str]:
        if self.name in {"pwsh", "powershell"}:
            # NativeCommandError 会把 stderr 变成错误记录并吞掉真实退出码；
            # 显式取最后一条原生命令的退出码。只对单条命令追加，别包整段脚本。
            command = f"{command}\n; exit $LASTEXITCODE"
        return [*self.argv, command]

    @property
    def is_cmd(self) -> bool:
        return self.name in {"cmd", "cmd.exe"}


def detect_shell(platform: str | None = None) -> Shell:
    platform = platform or os.name
    if os.name == "posix" or platform == "posix":
        for candidate in ("bash", "sh"):
            found = shutil.which(candidate)
            if found:
                return Shell(name=candidate, argv=[found, "-c"])
        return Shell(name="sh", argv=["/bin/sh", "-c"])

    for candidate in ("pwsh", "powershell"):
        found = shutil.which(candidate)
        if found:
            return Shell(name=candidate, argv=[found, "-NoProfile", "-Command"])
    comspec = os.environ.get("COMSPEC") or shutil.which("cmd") or "cmd.exe"
    return Shell(name="cmd", argv=[comspec, "/c"])


_POSIX_SHORT_FLAG = re.compile(r"^-[a-zA-Z]{1,3}$")


def shell_hint(shell: "Shell", command: str) -> str | None:
    """在 Windows shell 上敲了 POSIX 写法时，给一句能直接照做的提示。"""
    tokens = command.strip().split()
    if not tokens:
        return None
    first = tokens[0].lower()
    if shell.is_cmd:
        if first not in UNIX_ONLY_COMMANDS:
            return None
        return (
            f"this is cmd.exe; `{first}` is not available. "
            "use `dir` for listing, `type` for reading, or the `ls` / `read` / `glob` tools"
        )
    if shell.name in {"powershell", "pwsh"}:
        flags = [token for token in tokens[1:] if _POSIX_SHORT_FLAG.match(token)]
        if first in UNIX_ONLY_COMMANDS and flags:
            return (
                f"this is {shell.name}; `{first} {' '.join(flags)}` is not valid there "
                f"(short POSIX flags are not parameters). Use `{first}` without flags, "
                "or the `ls` / `read` / `glob` tools"
            )
    return None
