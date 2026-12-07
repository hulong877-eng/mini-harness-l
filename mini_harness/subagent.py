"""卡 20：subagent。

子 agent 是一个**全新的**循环：自己的日志、自己的工作区视图、自己的步数预算。
它不继承父会话的历史，也不把日志合并回父日志——父进程只拿到一段最终文本。

这样做的理由：
- 子任务跑偏不会污染父上下文；
- 子 agent 的日志可以单独回放、单独删；
- 父上下文只增加一条 tool_result，token 成本可控。
"""

from __future__ import annotations

import dataclasses
import itertools
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_counter = itertools.count(1)

# 子 agent 默认只有读类工具：能看、能搜，不能改、不能执行
READONLY_TOOLS = ("read", "grep", "glob", "ls")


@dataclass
class SubagentResult:
    id: str
    text: str
    steps: int
    reason: str
    prompt_tokens: int
    completion_tokens: int
    truncated: bool
    error: str | None = None
    log_path: str | None = None

    def as_trace(self) -> dict:
        return {
            "id": self.id,
            "steps": self.steps,
            "reason": self.reason,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "truncated": self.truncated,
        }


def run_subagent(
    *,
    config,
    llm,
    base_dir: Path,
    workspace: Path,
    task: str,
    max_steps: int = 12,
    shell=None,
    cancel: "threading.Event | None" = None,
) -> SubagentResult:
    # 延迟导入：__init__ 会 import 本模块，顶层导入会成环
    from . import build_agent
    from .approval import AutoApprove

    sub_id = f"{int(time.time())}-{next(_counter)}"
    # 卡 47：深度预算。子 agent 只拿只读工具，本身已无法再委派；
    # 这里再显式挡一次，防止有人改工具集后把递归放回来（DSH depth.ts 的等价物）。
    depth = int(getattr(config, "subagent_depth", 0)) + 1
    max_depth = int(getattr(config, "subagent_max_depth", 1))
    if depth > max_depth:
        return SubagentResult(
            id=sub_id,
            text="",
            steps=0,
            reason="error",
            prompt_tokens=0,
            completion_tokens=0,
            truncated=False,
            error=f"delegation depth {depth} exceeds max_depth {max_depth}",
        )
    state = Path(base_dir) / "subagents" / sub_id
    # arm="L" = 不注入约定文件：子 agent 不背父会话的上下文
    child_config = dataclasses.replace(
        config,
        max_steps=max_steps,
        arm="L",
        subagent_depth=depth,
        disabled_prompt_sections=("skills", "workspace_rules"),
    )

    try:
        agent = build_agent(
            child_config,
            llm=llm,
            answerer=AutoApprove(),
            state_dir=state,  # session_id=None 时 state 就是这个目录：<base>/subagents/<id>
            session_id=None,
        )
    except Exception as exc:  # noqa: BLE001 —— 子 agent 起不来不该炸父进程
        return SubagentResult(
            id=sub_id,
            text="",
            steps=0,
            reason="error",
            prompt_tokens=0,
            completion_tokens=0,
            truncated=False,
            error=f"{type(exc).__name__}: {exc}",
        )

    try:
        # 父取消传导（对齐 DSH manager.interrupt）：父的 cancel 置位时，
        # 子 agent 在下一个 step 边界收尾，而不是等它自己跑完。
        stop = threading.Event()

        def _watch_parent_cancel() -> None:
            if cancel is None:
                return
            while not stop.is_set():
                if cancel.is_set():
                    agent.cancel()
                    return
                stop.wait(0.1)

        watcher = (
            threading.Thread(target=_watch_parent_cancel, daemon=True)
            if cancel is not None
            else None
        )
        if watcher is not None:
            watcher.start()
            if cancel.is_set():
                agent.cancel()  # 起跑前父就已取消

        result = agent.run_turn(task)
        return SubagentResult(
            id=sub_id,
            text=result.final_text or "",
            steps=result.steps,
            reason=result.reason,
            prompt_tokens=getattr(result, "prompt_tokens", 0),
            completion_tokens=getattr(result, "completion_tokens", 0),
            truncated=result.reason in {"max_steps", "timeout", "budget"},
            log_path=str(agent.log.path),
        )
    except Exception as exc:  # noqa: BLE001
        return SubagentResult(
            id=sub_id,
            text="",
            steps=0,
            reason="error",
            prompt_tokens=0,
            completion_tokens=0,
            truncated=False,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        stop.set()  # 收掉传导线程，不留后台 watcher
        agent.close()
