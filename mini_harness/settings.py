"""审批持久化：`~/.mini-harness/settings.json`。

匹配顺序 **deny > allow > ask**（卡 3）：
  deny 命中 → 直接拒绝（decided_by="settings"）
  allow 命中 → 直接放行，不再询问
  都不命中 → 交给后面的应答者（通常是交互式提问）

规则形状：
  {"allow": [{"tool": "bash", "match": "^python -m unittest"}], "deny": [...]}
`match` 是正则，匹配"主体"——bash 是命令，write/edit/read 是路径。
"""

from __future__ import annotations

import json
import sys
import re

from . import boundary
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path.home() / ".mini-harness" / "settings.json"


@dataclass
class Rule:
    tool: str
    match: str

    def hits(self, tool: str, subject: str) -> bool:
        if self.tool not in {"*", tool}:
            return False
        try:
            return re.search(self.match, subject or "") is not None
        except re.error:
            return False


@dataclass
class Settings:
    last_refusal: dict | None = None

    path: Path = DEFAULT_PATH
    allow: list[Rule] = field(default_factory=list)
    deny: list[Rule] = field(default_factory=list)
    # 卡 23：单价（元/百万 token）——不配置就不算成本，别编数字
    pricing: dict | None = None
    # 卡 21：执行边界。readonly / workspace / full（默认 workspace）
    bash_policy: str = "workspace"
    bash_allow: list[str] = field(default_factory=list)
    bash_deny: list[str] = field(default_factory=list)
    # 卡 31：四个时机的 hook 命令
    hooks: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | str | None = None) -> "Settings":
        target = Path(path) if path is not None else DEFAULT_PATH
        if not target.is_file():
            return cls(path=target)
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            # fail-closed：配置文件读坏了绝不能静默变成"没有任何规则"。
            print(
                f"[settings] {target} 解析失败（{exc}）；降级为 bash_policy=readonly",
                file=sys.stderr,
            )
            return cls(path=target, bash_policy="readonly")
        if not isinstance(raw, dict):
            print(
                f"[settings] {target} 顶层不是对象；降级为 bash_policy=readonly",
                file=sys.stderr,
            )
            return cls(path=target, bash_policy="readonly")
        return cls(
            path=target,
            allow=[Rule(**item) for item in raw.get("allow", []) if _valid(item)],
            deny=[Rule(**item) for item in raw.get("deny", []) if _valid(item)],
            pricing=raw.get("pricing") if isinstance(raw.get("pricing"), dict) else None,
            bash_policy=str(raw.get("bash_policy") or "workspace"),
            bash_allow=[str(item) for item in raw.get("bash_allow", [])],
            bash_deny=[str(item) for item in raw.get("bash_deny", [])],
            hooks={
                str(key): [str(item) for item in value]
                for key, value in (raw.get("hooks") or {}).items()
                if isinstance(value, list)
            },
        )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "allow": [{"tool": rule.tool, "match": rule.match} for rule in self.allow],
            "deny": [{"tool": rule.tool, "match": rule.match} for rule in self.deny],
        }
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="",
        )

    # ---------- 判定 ----------

    def decide(self, tool: str, subject: str) -> str | None:
        """返回 'deny' / 'allow' / None，顺序固定 deny 优先。"""
        if tool in {"bash", "bash_bg"}:
            reason, why = boundary.check_command(
                subject,
                policy=self.bash_policy,
                allow=tuple(self.bash_allow),
                deny=tuple(self.bash_deny),
            )
            if reason is not None:
                self.last_refusal = {"reason": reason, "rule": why}
                return "deny"
            if why in {"allow-rule", "readonly-allow"}:
                return "allow"
        for rule in self.deny:
            if rule.hits(tool, subject):
                return "deny"
        for rule in self.allow:
            if rule.hits(tool, subject):
                return "allow"
        return None

    def allow_exact(self, tool: str, subject: str) -> None:
        """把一条精确规则写进白名单（用户按 a 时调用）。"""
        pattern = "^" + re.escape(subject) + "$"
        if any(rule.tool == tool and rule.match == pattern for rule in self.allow):
            return
        self.allow.append(Rule(tool=tool, match=pattern))
        self.save()


def _valid(item: Any) -> bool:
    return isinstance(item, dict) and isinstance(item.get("tool"), str) and isinstance(
        item.get("match"), str
    )


def subject_of(tool: str, arguments: dict[str, Any]) -> str:
    """规则匹配用的"主体"：bash 看命令，其余看路径。"""
    if tool == "bash":
        return str(arguments.get("command") or "")
    return str(arguments.get("path") or "")
