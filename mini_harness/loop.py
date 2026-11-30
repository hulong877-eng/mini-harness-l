"""M2：主循环。turn/step 状态机 + 上下文组装 + 工具批次调度。

评审修正（v2）：
- B1  compactions / prunes / tokens_saved 现在真的会计数（收集整轮，不再只看当前 step）
- B2  压缩开销单独汇总，报告能分出"主循环 token"和"压缩 token"
- B6  重试分类：不可重试的 4xx 立即收敛
- B8  turn_id 带 run_id，跨进程唯一
- B13(f) max_steps 收尾时把原因作为 final_text 返回，CLI 不再什么都不打印
- B13(g) doc 在 run_turn 入口赋值一次，第一步不再是空串
- B13(m) doc 成本拆成 available / injected 两列，不再把没付出的成本写成已付出
- §3.2 六臂：doc_mode = none / volatile（首条 user 消息，可被压缩）/ persistent（system）
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from .approval import Approval
from .compaction import Compactor
from .guard import RepeatGuard
from .log import LogStore
from .memory import MemoryManager
from .runtime import Config, LLM, LLMError, Tracer
from .tools import ToolPipeline, ToolRegistry

DOC_SOURCE_MARKER = "约定文件来源"

BASE_SYSTEM_PROMPT = (
    "You are a coding agent running in a local workspace.\n"
    "Use the provided tools to inspect and modify files. Prefer reading before editing.\n"
    "When a tool fails, inspect the error before retrying with the same arguments.\n"
    "Finish by stating what you changed."
)


@dataclass
class TurnResult:
    turn_id: str
    steps: int
    reason: str  # completed | max_steps | error | aborted
    final_text: str | None = None
    compactions: int = 0
    prunes: int = 0
    # 卡 4：一屏内看到本轮成本
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    compaction_tokens: int = 0
    wall_ms: int = 0


def _usage_tokens(usage: dict[str, Any] | None) -> tuple[int, int]:
    usage = usage or {}
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def _cached_tokens(usage: dict[str, Any] | None) -> int:
    usage = usage or {}
    direct = usage.get("prompt_cache_hit_tokens")
    if direct is not None:
        return int(direct)
    details = usage.get("prompt_tokens_details") or {}
    return int(details.get("cached_tokens") or 0)


class AgentLoop:
    def __init__(
        self,
        config: Config,
        log: LogStore,
        llm: LLM,
        registry: ToolRegistry,
        pipeline: ToolPipeline,
        approval: Approval,
        memory: MemoryManager,
        compactor: Compactor,
        tracer: Tracer,
        guard: RepeatGuard | None = None,
        agent_key: str = "agent",
        on_text: "Callable[[str], None] | None" = None,
    ) -> None:
        self.config = config
        self.log = log
        self.llm = llm
        self.registry = registry
        self.pipeline = pipeline
        self.approval = approval
        self.memory = memory
        self.compactor = compactor
        self.tracer = tracer
        self.guard = guard or RepeatGuard()
        self.agent_key = agent_key
        self.on_text = on_text
        self._turn_counter = 0
        self._doc_logged = any(
            event.type == "user_message" and event.payload.get("source") == "doc"
            for event in log.read()
        )

    # ---------- 对外 ----------

    def run_turn(self, user_input: str) -> TurnResult:
        if not isinstance(user_input, str) or not user_input.strip():
            raise ValueError("user_input must be a non-empty string")

        self._turn_counter += 1
        # B8：run_id 让 turn_id 跨进程唯一，按 turn 聚合的指标不会串。
        turn_id = f"{self.config.run_id}-t{self._turn_counter}"

        doc_text = self.memory.doc_text()
        self.compactor.doc_text = doc_text

        self.log.append("turn_start", {"turn_id": turn_id, "input_source": "user"})
        if self.config.doc_mode == "volatile" and doc_text and not self._doc_logged:
            # 易失臂：约定作为首条 user 消息进 history，因此压缩可以把它摘掉。
            self.log.append("user_message", {"text": doc_text, "source": "doc"})
            self._doc_logged = True
        self.log.append("user_message", {"text": user_input, "source": "user"})
        # 用户插话改变上下文：跨用户消息的重复不算循环。
        self.guard.reset(self.agent_key)

        started = time.perf_counter()
        compactions: list[dict[str, Any]] = []
        main_prompt_tokens = 0
        main_completion_tokens = 0
        main_cached_tokens = 0
        steps = 0

        while steps < self.config.max_steps:
            steps += 1
            compaction = self.compactor.compact_if_needed("pressure", turn_id=turn_id)
            if compaction:
                compactions.append(compaction)

            # 注入决策的唯一来源（P1：原先 loop 自己判 doc_mode，
            # 导致 MemoryManager.doc_text_for_system 成了没人调用的死代码）
            system_doc = self.memory.doc_text_for_system(doc_text)
            system = (
                f"{system_doc}\n\n{BASE_SYSTEM_PROMPT}" if system_doc else BASE_SYSTEM_PROMPT
            )

            messages = [{"role": "system", "content": system}, *self.log.derive_messages()]
            tools = self.registry.schemas()
            recorded_prompt = self.log.estimate_tokens()
            request_started = time.perf_counter()
            first_chunk: list[float] = []

            def _on_text(piece: str) -> None:
                if not first_chunk:
                    first_chunk.append(time.perf_counter())
                if self.on_text is not None:
                    self.on_text(piece)

            stream_callback = _on_text if self.config.stream else None

            try:
                response = self._complete_with_retry(
                    messages,
                    tools,
                    max_tokens=self.config.max_output_tokens,
                    on_text=stream_callback,
                )
            except KeyboardInterrupt:
                return self._abort(
                    turn_id, steps, compactions,
                    main_prompt_tokens, main_completion_tokens, main_cached_tokens, started,
                )
            except LLMError as exc:
                self.log.append(
                    "notice",
                    {"text": f"model error: {exc}", "kind": "llm_error"},
                )
                return self._close(
                    turn_id, steps, "error", None, compactions,
                    main_prompt_tokens, main_completion_tokens,
                    main_cached_tokens, started,
                )

            prompt_tokens, completion_tokens = _usage_tokens(response.usage)
            main_prompt_tokens += prompt_tokens
            main_completion_tokens += completion_tokens
            main_cached_tokens += _cached_tokens(response.usage)
            ttft_ms = (
                int((first_chunk[0] - request_started) * 1000) if first_chunk else None
            )
            self._trace_step(
                turn_id, steps, recorded_prompt, response, compaction, doc_text, ttft_ms
            )

            if not response.tool_calls:
                self.log.append(
                    "assistant_message", {"text": response.text, "tool_calls": []}
                )
                return self._close(
                    turn_id, steps, "completed", response.text, compactions,
                    main_prompt_tokens, main_completion_tokens,
                    main_cached_tokens, started,
                )

            self.log.append(
                "assistant_message",
                {
                    "text": response.text,
                    "tool_calls": [
                        {
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                        }
                        for call in response.tool_calls
                    ],
                },
            )

            try:
                results = self.pipeline.execute_batch(response.tool_calls, self.agent_key)
            except KeyboardInterrupt:
                return self._abort(
                    turn_id, steps, compactions,
                    main_prompt_tokens, main_completion_tokens, main_cached_tokens, started,
                )
            for result in results:
                self.log.append("tool_result", result.as_payload())

            for call, result in zip(response.tool_calls, results):
                reminder = self.guard.observe(
                    self.agent_key,
                    call.name,
                    call.arguments,
                    is_error=result.is_error,
                )
                if reminder:
                    self.log.append("notice", {"text": reminder, "kind": "repeat_reminder"})

        notice = (
            f"达到最大步数（{self.config.max_steps}），本轮未完成。"
            "请总结已完成的部分并说明下一步。"
        )
        self.log.append("notice", {"text": notice, "kind": "max_steps"})
        return self._close(
            turn_id, steps, "max_steps", notice, compactions,
            main_prompt_tokens, main_completion_tokens,
            main_cached_tokens, started,
        )

    # ---------- 内部 ----------

    def _complete_with_retry(
        self,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int | None = None,
        on_text=None,
    ):
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                return self.llm.complete(
                    messages, tools, max_tokens=max_tokens, purpose="main", on_text=on_text
                )
            except LLMError as exc:
                last_error = exc
                # B6：确定性失败不重试。
                if not exc.retryable or attempt >= self.config.max_retries:
                    break
                backoff = self.config.retry_backoff_s
                delay = backoff[min(attempt, len(backoff) - 1)] if backoff else 0.0
                print(f"[loop] retry {attempt + 1} after {delay}s: {exc}")
                time.sleep(delay)
        # P1-7：原样抛出，保留 status 与异常链，日志里 401 和 500 才不会长得一样。
        raise last_error if last_error else LLMError("unknown llm failure")

    def _trace_step(
        self,
        turn_id: str,
        step: int,
        recorded_prompt: int,
        response: Any,
        compaction: dict[str, Any] | None,
        doc_text: str,
        ttft_ms: int | None = None,
    ) -> None:
        usage = getattr(response, "usage", {}) or {}
        doc_tokens_available = self.memory.doc.stats().get("tokens", 0)
        # P1-1：不能拿 seq 判断"还在不在 surface"——锚点法会把 checkpoint 放在
        # doc 的原 seq 上，seq 还在但内容已经被替换掉了。必须看内容。
        doc_still_visible = any(
            DOC_SOURCE_MARKER in str(message.get("content") or "")
            for message in self.log.derive_messages()
        )
        injected = 0
        if self.config.doc_mode == "persistent":
            injected = doc_tokens_available
        elif self.config.doc_mode == "volatile" and doc_still_visible:
            injected = doc_tokens_available

        self.tracer.step(
            {
                "kind": "step",
                "turn": turn_id,
                "step": step,
                "arm": self.config.arm,
                "doc_mode": self.config.doc_mode,
                "prompt_tokens_api": usage.get("prompt_tokens"),
                "completion_tokens_api": usage.get("completion_tokens"),
                "prompt_tokens_estimated": recorded_prompt,
                "ttft_ms": ttft_ms,
                # B13(m)：区分"真正注入的成本"和"如果有 doc 会是多少"
                "doc_tokens_injected": injected,
                "doc_tokens_available": doc_tokens_available,
                "tool_calls": [call.name for call in response.tool_calls],
                "compaction": compaction,
            }
        )

    def _doc_injected_now(self) -> int:
        """本轮收尾时，doc 到底还在不在上下文里（persistent 恒在，volatile 可能被压掉）。"""
        if self.config.doc_mode == "persistent":
            return self.memory.doc.stats().get("tokens", 0)
        if self.config.doc_mode == "volatile":
            visible = any(
                DOC_SOURCE_MARKER in str(message.get("content") or "")
                for message in self.log.derive_messages()
            )
            return self.memory.doc.stats().get("tokens", 0) if visible else 0
        return 0

    def _abort(
        self,
        turn_id: str,
        steps: int,
        compactions: list[dict[str, Any]],
        main_prompt_tokens: int,
        main_completion_tokens: int,
        main_cached_tokens: int,
        started: float,
    ) -> TurnResult:
        """Ctrl+C：补齐未完成的工具结果，写 turn_end(aborted)，重启后不需要再 repair。"""
        repaired = self.log.repair_dangling_calls()
        self.log.append(
            "notice",
            {"text": f"用户中断（Ctrl+C），补齐 {repaired} 条缺失的工具结果", "kind": "aborted"},
        )
        return self._close(
            turn_id, steps, "aborted", None, compactions,
            main_prompt_tokens, main_completion_tokens, main_cached_tokens, started,
        )

    def _close(
        self,
        turn_id: str,
        steps: int,
        reason: str,
        text: str | None,
        compactions: list[dict[str, Any]],
        main_prompt_tokens: int,
        main_completion_tokens: int,
        main_cached_tokens: int = 0,
        started: float = 0.0,
    ) -> TurnResult:
        compaction_prompt_tokens = 0
        compaction_completion_tokens = 0
        for item in compactions:
            prompt, completion = _usage_tokens(item.get("usage"))
            compaction_prompt_tokens += prompt
            compaction_completion_tokens += completion

        summarized = sum(1 for item in compactions if item.get("summarized"))
        pruned = sum(int(item.get("pruned") or 0) for item in compactions)
        tokens_saved = sum(
            int(item.get("tokens_before") or 0) - int(item.get("tokens_after") or 0)
            for item in compactions
        )

        self.log.append("turn_end", {"turn_id": turn_id, "reason": reason, "steps": steps})
        self.tracer.summary(
            {
                "kind": "summary",
                "turn": turn_id,
                "steps": steps,
                "reason": reason,
                "arm": self.config.arm,
                "doc_mode": self.config.doc_mode,
                "compactions": summarized,
                "compaction_attempts": len(compactions),
                "prunes": pruned,
                "tokens_saved": tokens_saved,
                "prompt_tokens": main_prompt_tokens,
                "completion_tokens": main_completion_tokens,
                # B2：压缩开销独立成列，否则"省了多少"没有意义。
                "compaction_prompt_tokens": compaction_prompt_tokens,
                "compaction_completion_tokens": compaction_completion_tokens,
                "doc_tokens_injected": self._doc_injected_now(),
                "repaired_calls": self.log.repaired_calls,
                "surface_tokens": self.log.estimate_tokens(),
            }
        )
        return TurnResult(
            turn_id=turn_id,
            steps=steps,
            reason=reason,
            final_text=text,
            compactions=summarized,
            prunes=pruned,
            prompt_tokens=main_prompt_tokens,
            completion_tokens=main_completion_tokens,
            cached_tokens=main_cached_tokens,
            compaction_tokens=compaction_prompt_tokens + compaction_completion_tokens,
            wall_ms=int((time.perf_counter() - started) * 1000) if started else 0,
        )
