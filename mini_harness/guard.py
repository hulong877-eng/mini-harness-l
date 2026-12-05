"""M7：守卫。重复调用检测（observe-and-enrich, never veto）。

两条通道（评审 B11）：
  1. 连续链：连续 N 次同 key 就提醒（DSH 的做法，抄对了）。
  2. 窗口：最近 8 次里同一 key 出现 3 次也提醒——覆盖 A→B→A→B 的读文件循环，
     真实 Agent 卡死最常见的就是这种形态，连续链永远断链。

仍然只计数、不拦截：注入提醒让模型自己发现。
检测用的 key 永远用完整参数；只有注入给模型的预览文本才截断。
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from typing import Any

GENTLE_REMINDER = (
    "你在用完全相同的参数重复调用同一个工具。"
    "再调用之前先仔细分析上一次的结果：如果任务还没完成，"
    "换一种做法或换参数，不要重复这次调用。"
)

WINDOW_REMINDER = (
    "最近几次调用里，同一个工具配上完全相同的参数出现了 3 次。"
    "这通常意味着在两种做法之间来回打转。停下来看一遍最近的结果，"
    "判断是否已经拿到足够信息，换一个更直接的动作。"
)


def detailed_reminder(tool_name: str, count: int, arguments_preview: str) -> str:
    return (
        "检测到重复调用：\n"
        f"- tool: {tool_name}\n"
        f"- consecutive_calls: {count}\n"
        f"- arguments: {arguments_preview}\n"
        "这些重复调用没有推进任务。不要再用完全相同的参数调用它。"
        "检查最近一次结果，换一个动作、换参数，或如果证据足够就结束任务。"
    )


def canonicalize(arguments: Any) -> str:
    """深键序归一：否则 {"a":1,"b":2} 与 {"b":2,"a":1} 会被当成两次不同调用。"""
    return json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass
class _Chain:
    key: str
    count: int


class RepeatGuard:
    def __init__(
        self,
        thresholds: tuple[int, ...] = (3, 5, 8),
        hard_limit: int = 8,
        # 只豁免"轮询"类工具：它们本来就该被反复调用。
        # bash 必须**不**豁免——实测过一次 148 次重复 bash 把上下文撑到 14M token。
        restart_after: tuple[str, ...] = ("job_output", "job_list", "job_wait"),
        preview_chars: int = 500,
        window_size: int = 8,
        window_threshold: int = 3,
    ) -> None:
        if not thresholds:
            raise ValueError("thresholds must not be empty")
        if hard_limit < max(thresholds):
            raise ValueError("hard_limit must be >= max(thresholds)")
        for value in thresholds:
            if not isinstance(value, int) or value < 2:
                raise ValueError(f"invalid threshold {value}: must be int >= 2")
        if len(set(thresholds)) != len(thresholds):
            raise ValueError("thresholds must not contain duplicates")
        if preview_chars < 1:
            raise ValueError("preview_chars must be >= 1")
        if window_size < 2 or window_threshold < 2 or window_threshold > window_size:
            raise ValueError("invalid window configuration")
        self.thresholds = tuple(sorted(thresholds))
        self.hard_limit = hard_limit
        # 达到 hard_limit 时置位；循环据此中止本轮（"无进展熔断"）
        self.hard_stop: str | None = None
        self.restart_after = set(restart_after)
        self.preview_chars = preview_chars
        self.window_size = window_size
        self.window_threshold = window_threshold
        self._chains: dict[str, _Chain] = {}
        self._windows: dict[str, deque[str]] = {}
        self.events: list[dict[str, Any]] = []

    def reset(self, agent_key: str) -> None:
        self._chains.pop(agent_key, None)
        self._windows.pop(agent_key, None)

    def observe(
        self,
        agent_key: str,
        tool_name: str,
        arguments: Any,
        is_error: bool,
    ) -> str | None:
        # 观测型工具（等一等再看）成功后重置：它们本来就该被反复调用。
        if not is_error and tool_name in self.restart_after:
            self.reset(agent_key)
            return None

        canonical = canonicalize(arguments)
        key = json.dumps([tool_name, canonical], ensure_ascii=False)

        chain = self._chains.get(agent_key)
        count = chain.count + 1 if chain and chain.key == key else 1
        self._chains[agent_key] = _Chain(key=key, count=count)

        window = self._windows.setdefault(agent_key, deque(maxlen=self.window_size))
        window.append(key)
        window_count = sum(1 for item in window if item == key)

        if count >= self.hard_limit and self.hard_stop is None:
            self.hard_stop = (
                f"连续 {count} 次调用同一个 {tool_name}（参数完全相同），判定为无进展。"
            )
        if count in self.thresholds:
            self.events.append({"tool": tool_name, "count": count, "channel": "consecutive"})
            if count == self.thresholds[0]:
                return GENTLE_REMINDER
            return detailed_reminder(tool_name, count, self._preview(canonical))

        # 只在恰好等于阈值时触发一次，避免每条调用都刷提醒。
        if window_count == self.window_threshold and count < self.window_threshold:
            self.events.append(
                {"tool": tool_name, "count": window_count, "channel": "window"}
            )
            return WINDOW_REMINDER
        return None

    def _preview(self, canonical: str) -> str:
        if len(canonical) <= self.preview_chars:
            return canonical
        omitted = len(canonical) - self.preview_chars
        return f"{canonical[: self.preview_chars]}… (+{omitted} more chars)"
