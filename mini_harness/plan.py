"""卡 35：plan mode。

先出计划、经人确认、再动手。计划状态跨轮，且从日志恢复：
- plan_draft（goal）写进日志；plan_approved 表示人批准了；
- 重启后看到 draft 没 approved → 回到 awaiting。

只读限制不在 loop 里，而在工具管线里（plan mode 下写类工具直接 is_error），
这样 subagent、MCP 工具也一并被拦。
"""

from __future__ import annotations

from dataclasses import dataclass

# P2-3：审批与 plan 门控共用同一个"是否写操作"判据，避免两套规则漂移。
WRITE_TOOLS = {
    "write", "edit", "apply_patch", "bash", "bash_bg", "job_kill", "present",
}

PLAN_MAX_SYSTEM_CHARS = 4_000


@dataclass
class PlanState:
    mode: str = "off"  # off | awaiting | approved
    goal: str = ""
    plan_text: str = ""

    @property
    def active(self) -> bool:
        return self.mode == "awaiting"

    def enter(self, goal: str, log=None) -> None:
        self.mode = "awaiting"
        self.goal = goal.strip()
        self.plan_text = ""
        if log is not None:
            log.append("plan_draft", {"goal": self.goal})

    def approve(self, log=None) -> None:
        self.mode = "approved"
        if log is not None:
            log.append("plan_approved", {})

    def off(self) -> None:
        self.mode = "off"

    def system_text(self) -> str:
        if not self.active:
            return ""
        text = f"Plan mode: 只读阶段。目标：{self.goal}"
        if self.plan_text:
            text += f"\n已产出的计划：\n{self.plan_text}"
        text += "\n先输出完整计划，等用户 /ok 批准后再执行写操作。"
        return text[:PLAN_MAX_SYSTEM_CHARS + 200]


def tool_is_write(tool_name: str, arguments: dict) -> bool:
    """唯一的"是否改变工作区/状态"判据。审批与 plan 都从这里取。"""
    if tool_name in WRITE_TOOLS:
        return True
    if tool_name == "board":
        return (arguments or {}).get("action", "list") not in (None, "list")
    if tool_name == "memory":
        # forget 会把约定搬进 archive，remember 会写进 AGENTS.md，都是写盘（list/recall 只读）
        return (arguments or {}).get("action") in ("forget", "remember")
    return False


def plan_allows(tool_name: str, arguments: dict) -> bool:
    """plan mode 下只放行非写操作（bash/board 写动作都会被拒）。"""
    return not tool_is_write(tool_name, arguments)
