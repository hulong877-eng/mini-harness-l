"""卡 39：goal loop。

给一个目标，自动续跑到达成或超预算。判停三条件：
- goal_met：evaluator 判定完成（默认看任务板 all_done）
- budget：轮数或 token 用尽
- stalled：连续 2 轮 workspace 无变化

依赖卡 34 的 board.all_done()/progress()；没有任务板时只能靠 budget/stalled 停。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class GoalState:
    objective: str
    max_rounds: int = 5
    token_budget: int = 100_000
    rounds: int = 0
    used_tokens: int = 0
    reason: str = ""
    # 模型主动声明完成（没有任务板时唯一的干净收尾方式）
    completed: bool = False
    completed_summary: str = ""

    def add_usage(self, tokens: int) -> None:
        self.used_tokens += max(0, int(tokens or 0))

    def exhausted(self) -> bool:
        return self.rounds >= self.max_rounds or self.used_tokens >= self.token_budget


@dataclass
class GoalResult:
    goal: GoalState
    turns: list = field(default_factory=list)

    @property
    def reason(self) -> str:
        return self.goal.reason

    def summary(self) -> str:
        goal = self.goal
        return (
            f"goal={goal.reason} rounds={goal.rounds} "
            f"tokens={goal.used_tokens}/{goal.token_budget}"
        )
