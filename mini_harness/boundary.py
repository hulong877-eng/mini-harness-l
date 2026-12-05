"""卡 21：执行边界（sandbox-lite）。

**这不是沙箱。** 没有进程隔离、没有文件系统隔离、没有网络隔离。
它只做三件事：

1. 按策略档位拒绝一批明显危险/越界的命令（启发式，可被绕过）；
2. 把子进程的 cwd 固定在工作区；
3. 从子进程环境里剔除 `*_KEY` / `*_TOKEN` / `*_SECRET` / `*_PASSWORD`。

真正的隔离要靠操作系统（bwrap / Seatbelt / 受限令牌），本项目不做。
风险由审批承担——这一点必须写在 README 里，不能含糊。
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex

# 只读档允许的程序（看、不改）
READONLY_ALLOW = (
    "ls", "dir", "cat", "type", "head", "tail", "wc", "grep", "rg", "find",
    "git status", "git diff", "git log", "git show", "git branch",
    "python --version", "python3 --version", "node --version", "pwd", "echo",
    "Get-ChildItem", "Get-Content", "Select-String",
)

# 默认拒绝：网络与外发
NETWORK_DENY = (
    "curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "sftp", "rsync",
    "Invoke-WebRequest", "Invoke-RestMethod", "Start-BitsTransfer",
)

# 默认拒绝：明显破坏性
DANGER_DENY = (
    "rm -rf /", "rm -rf ~", "git push", "git reset --hard", "shutdown",
    "mkfs", "dd if=", ":(){", "Remove-Item -Recurse -Force C:\\",
)

SECRET_ENV = re.compile(r"(_KEY|_TOKEN|_SECRET|_PASSWORD|_PASSWD)$", re.IGNORECASE)

# 绝对路径写入的启发式：> /tmp/x、>> C:\x、tee /etc/x
_ABS_WRITE = re.compile(r"(>>?|tee\s+)\s*(/|\\\\|[A-Za-z]:[\\\\/])")


def clean_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """剔除密钥类环境变量。子进程不该继承它们。"""
    source = dict(os.environ if base is None else base)
    return {key: value for key, value in source.items() if not SECRET_ENV.search(key)}


def _first_word(command: str) -> str:
    try:
        parts = shlex.split(command, posix=os.name == "posix")
    except ValueError:
        parts = command.split()
    return parts[0] if parts else ""


_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\||\n")
_WRAPPER = re.compile(
    r"\b(?:sh|bash|zsh|dash|cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh(?:\.exe)?)\b"
    r"[^;|&\n]*?\s-c\s+(?P<quote>['\"])(?P<inner>.*?)(?P=quote)",
    re.IGNORECASE | re.DOTALL,
)


def _normalize(command: str) -> str:
    return " ".join((command or "").split())


def _variants(command: str, depth: int = 0) -> list[str]:
    """把一条命令拆成"可能被执行的内容"清单：原文、各段、以及 sh -c 里的内层命令。

    黑名单如果只看原文，`rm  -rf  /`（多空格）或 `sh -c '...'` 就能绕过去。
    """
    text = command or ""
    out = [text, _normalize(text)]
    for segment in _SEGMENT_SPLIT.split(text):
        segment = segment.strip()
        if segment:
            out.append(segment)
            out.append(_normalize(segment))
    if depth < 2:
        for match in _WRAPPER.finditer(text):
            inner = match.group("inner")
            if inner:
                out.extend(_variants(inner, depth + 1))
    return [item for item in dict.fromkeys(out) if item]


def check_command(
    command: str,
    *,
    policy: str = "workspace",
    allow: tuple[str, ...] = (),
    deny: tuple[str, ...] = (),
) -> tuple[str | None, str]:
    """返回 (拒绝原因 | None, 说明)。None 表示放行。"""
    text = (command or "").strip()
    if not text:
        return "empty command", "empty"

    variants = _variants(text)
    for pattern in deny:
        normalized = _normalize(pattern)
        for candidate in variants:
            if fnmatch.fnmatch(candidate, pattern) or _normalize(candidate) == normalized:
                return f"matches deny rule {pattern!r}", "deny-rule"
    for pattern in allow:
        if fnmatch.fnmatch(text, pattern) or _normalize(text) == _normalize(pattern):
            return None, "allow-rule"

    # full 档关掉内置清单（显式 deny 仍然生效），否则它名不副实
    if policy == "full":
        return None, "full"

    # 归一化空白后再匹配：`rm  -rf   /` 曾被放行
    for candidate in variants:
        lowered = candidate.lower()
        for bad in DANGER_DENY:
            if bad.lower() in lowered:
                return f"command matches builtin danger list: {bad!r}", "danger"

    head = _first_word(text)
    if any(head == word or text.startswith(word + " ") for word in NETWORK_DENY):
        return f"network command {head!r} is not allowed in {policy} mode", "network"

    if policy == "readonly":
        for allowed in READONLY_ALLOW:
            if text.startswith(allowed):
                return None, "readonly-allow"
        return f"{policy} mode only allows read-only commands", "readonly"

    # workspace：禁绝对路径写
    if _ABS_WRITE.search(text):
        return "writing to an absolute path is not allowed in workspace mode", "abs-write"
    return None, "workspace"


def describe(policy: str) -> str:
    if policy == "readonly":
        return "readonly: only whitelisted read-only commands"
    if policy == "full":
        return "full: no command filtering (still approval-gated)"
    return "workspace: no network, no absolute-path writes"
