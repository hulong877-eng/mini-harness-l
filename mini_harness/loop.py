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

import json
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .approval import Approval
from .compaction import Compactor
from .guard import RepeatGuard
from .log import LogStore, estimate_text_tokens
from .changes import capture, diff, render_for_system
from .hooks import notices as hook_notices, run_hooks
from .services import Services
from .goal import GoalResult, GoalState
from .context import MentionTooLarge, render_attachments, resolve_mentions, write_snapshot
from .memory import MemoryManager
from .prompt import IDENTITY, SystemPrompt
from .runtime import Config, LLM, LLMError, Tracer
from .tools import SUBAGENT_TOOLS, ToolPipeline, ToolRegistry, render_todos

DOC_SOURCE_MARKER = "约定文件来源"

# 卡 17：正文搬到 prompt.py 的分区组装器里，这里保留别名以免破坏外部引用
BASE_SYSTEM_PROMPT = IDENTITY


@dataclass
class TurnResult:
    turn_id: str
    steps: int
    reason: str  # completed | max_steps | timeout | budget | cancelled | no_progress | error | aborted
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
    def __init__(self, services: "Services", agent_key: str = "agent", on_text=None) -> None:
        self.services = services
        self.config = services.config
        self.log = services.log
        self.llm = services.model
        self.registry = services.registry
        # 卡 47：子 agent 只拿只读工具（read/grep/glob/ls）——工具描述承诺什么，
        # 代码就只给什么；没有 task/team，递归委派天然不可能发生。
        if int(getattr(self.config, "subagent_depth", 0)) > 0:
            self.registry.restrict(SUBAGENT_TOOLS)
        self.pipeline = services.pipeline
        self.approval = services.approval
        self.memory = services.memory
        self.compactor = services.compactor
        self.tracer = services.tracer
        self.guard = services.guard or RepeatGuard()
        self.agent_key = agent_key
        self.on_text = on_text if on_text is not None else services.on_text
        self.skills = services.skills
        self.system_prompt = SystemPrompt(
            disabled=tuple(self.config.disabled_prompt_sections)
        )
        self._turn_counter = 0
        self._cancel = threading.Event()
        # 每轮只允许一次"超限 -> 压缩 -> 重试"，避免死循环
        self._overflow_retry: list[bool] = [False]
        # 工具层要能感知取消（bash 长命令不必等超时）
        self.pipeline.context.cancel = self._cancel
        self._doc_logged = any(
            event.type == "user_message" and event.payload.get("source") == "doc"
            for event in self.log.read()
        )
        self._recover_plan()
        self._resume_intents()

    def _resume_intents(self) -> None:
        """卡 36：崩溃前有 intent 没 result 的调用，明确列出"可能已生效"。"""
        # 阶段 0：__post_init__ 已经算过并缓存，这里只读；不再重复调
        # resume_from_intents()（无 workspace 参数会退回 cwd 解析）。
        corrupt = getattr(self.log, "corrupt_lines", []) or []
        if corrupt:
            detail = "; ".join(
                f"第 {item['line']} 行：{item['error']}" for item in corrupt[:5]
            )
            self.log.append(
                "notice",
                {
                    "text": f"日志有 {len(corrupt)} 行损坏已跳过（{detail}）。"
                    "如行为异常，运行 `python -m mini_harness repair` 查看并修复。",
                    "kind": "corrupt_log",
                },
            )
        pending = list(getattr(self.log, "pending_intents", []) or [])
        if not pending:
            return
        lines = []
        for item in pending:
            if item["changed"]:
                lines.append(f"{item['name']}({item['call_id']}) 可能已修改: {', '.join(item['changed'])}")
            elif item["targets"]:
                lines.append(f"{item['name']}({item['call_id']}) 目标文件未变")
            else:
                lines.append(f"{item['name']}({item['call_id']}) 无法确认，建议 git status")
        self.log.append(
            "notice",
            {"text": "崩溃前有未完成的工具调用:\n" + "\n".join(lines), "kind": "resume_intents"},
        )

    def _recover_plan(self) -> None:
        """卡 35：日志里 draft 没有 approved -> 回到 awaiting（重启后仍然只读）。"""
        plan = getattr(self.services, "plan", None)
        if plan is None:
            return
        draft: str | None = None
        approved = False
        for event in self.log.read():
            if event.type == "plan_draft":
                draft = str(event.payload.get("goal", ""))
                approved = False
            elif event.type == "plan_approved":
                approved = True
        if draft is not None and not approved:
            plan.mode = "awaiting"
            plan.goal = draft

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
        self._turn_attachments = ""
        self.services.skills_loaded.clear()
        self.services.subagents_run.clear()
        # 卡 29：轮首快照，轮末对比
        self._before = capture(self.config.workspace)
        self._run_session_hooks("session_start")
        try:
            attachments = resolve_mentions(user_input, self.config.workspace)
        except MentionTooLarge as exc:
            self.log.append("notice", {"text": str(exc), "kind": "mention_too_large"})
            return TurnResult(
                turn_id=turn_id, steps=0, reason="error", final_text=str(exc)
            )

        payload = {"text": user_input, "source": "user"}
        if attachments:
            # 卡 16：日志里只记快照信息，正文落盘；下一轮不会重新进上下文
            snapshot = write_snapshot(
                attachments, self.log.path.parent / "attachments" / f"{turn_id}.json"
            )
            payload["attachments"] = [item.as_log() for item in attachments]
            payload["attachment_snapshot"] = str(snapshot)
            self._turn_attachments = render_attachments(attachments)
        self.log.append("user_message", payload)
        # 用户插话改变上下文：跨用户消息的重复不算循环。
        self.guard.reset(self.agent_key)
        self._overflow_retry = [False]

        started = time.perf_counter()
        self._turn_started = started
        self._turn_sections = {"system": 0, "doc": 0, "history": 0, "tools": 0}
        compactions: list[dict[str, Any]] = []
        main_prompt_tokens = 0
        main_completion_tokens = 0
        main_cached_tokens = 0
        steps = 0

        deadline = started + self.config.max_turn_seconds
        while steps < self.config.max_steps:
            if self._cancel.is_set():
                return self._abort(
                    turn_id, steps, compactions, main_prompt_tokens,
                    main_completion_tokens, main_cached_tokens, started,
                    reason="cancelled",
                )
            if time.perf_counter() > deadline:
                self.log.append(
                    "notice",
                    {
                        "text": f"本轮超过 {self.config.max_turn_seconds:.0f}s 预算，收尾",
                        "kind": "timeout",
                    },
                )
                return self._close(
                    turn_id, steps, "timeout", None, compactions,
                    main_prompt_tokens, main_completion_tokens,
                    main_cached_tokens, started,
                )
            # 累计 token 预算：重复守卫按"工具+参数"去重，抓不到"参数每次都不同的
            # 长命令循环"（实测一次 80 步 bash 烧了 1500 万 token）。这里给硬上限。
            # 卡 47：子 agent 的 token 也算进来——否则 team 跑 8 个，账单在预算外。
            spent = main_prompt_tokens + main_completion_tokens + self._subagent_tokens()
            if self.config.max_turn_tokens > 0 and spent >= self.config.max_turn_tokens:
                self.log.append(
                    "notice",
                    {
                        "text": (
                            f"本轮累计 {spent:,} token 超过预算 "
                            f"{self.config.max_turn_tokens:,}，收尾"
                        ),
                        "kind": "budget",
                    },
                )
                return self._close(
                    turn_id, steps, "budget", None, compactions,
                    main_prompt_tokens, main_completion_tokens,
                    main_cached_tokens, started,
                )
            steps += 1
            # 注入决策的唯一来源（P1：原先 loop 自己判 doc_mode，
            # 导致 MemoryManager.doc_text_for_system 成了没人调用的死代码）
            system_doc = self.memory.doc_text_for_system(doc_text)
            # 让【服务端前缀缓存】生效（我们没有实现任何缓存）：system 只放稳定分区
            # （identity/rules/skills/tool_notes）；changes/board/plan/time 每步都在变，
            # 放进 system 会让提供商的前缀缓存整段失效
            # （实测命中率 0.9%），所以改由 render_state() 挂到历史末尾。
            changes_text = render_for_system(getattr(self, "_last_changes", {}))
            board_text = (
                self.services.board.board_summary() if self.services.board else ""
            )
            plan_text = (
                self.services.plan.system_text() if self.services.plan else ""
            )
            system = self.system_prompt.render(
                rules=system_doc,
                skills=self.skills.summary_line() if self.skills else "",
                include_volatile=False,
            )
            state = self.system_prompt.render_state(
                changes=changes_text,
                board=board_text,
                plan=plan_text,
                elapsed_s=time.perf_counter() - started,
            )
            tools = self.registry.schemas()
            # 卡 38 修：压缩阈值必须把 system + tools 算进去，否则 surface 估算
            # 永远碰不到阈值（实测 878 vs 真实请求 3959）。
            overhead = (
                estimate_text_tokens(system)
                + estimate_text_tokens(state)
                + estimate_text_tokens(json.dumps(tools, ensure_ascii=False))
            )
            compaction = self.compactor.compact_if_needed(
                "pressure",
                turn_id=turn_id,
                overhead=overhead,
                baseline=getattr(self, "_last_prompt_tokens", 0),
            )
            if compaction:
                compactions.append(compaction)
                # baseline 是"上一次请求"的数字；压缩改写了 surface 后就过期了。
                # 清空它，保证两次 API 调用之间最多压缩一次。
                self._last_prompt_tokens = 0

            messages = [{"role": "system", "content": system}, *self.log.derive_messages()]
            # 卡 16：附件只挂在本轮，不写进日志派生历史
            if self._turn_attachments:
                messages.append({"role": "user", "content": self._turn_attachments})
            # 卡 19：load 过的 skill 正文只在本轮后续步骤可见
            if self.services.skills_loaded:
                messages.append(
                    {"role": "user", "content": "\n\n".join(self.services.skills_loaded)}
                )
            # 卡 5：把当前清单挂在历史末尾，模型每步都能看到最新状态
            current_todos = self.log.todos()
            if current_todos:
                messages.append(
                    {"role": "user", "content": "当前任务清单：\n" + render_todos(current_todos)}
                )
            # 会变的状态（changes/board/plan/时间）放最后：前面 system+历史 才能命中服务端前缀缓存。
            if state:
                messages.append({"role": "user", "content": state})
            recorded_prompt = self.log.estimate_tokens()
            step_seq_mark = self.log.last_seq()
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
                    overflow_retry=self._overflow_retry,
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
            # 卡 38：上一次请求的真实 prompt_tokens，作为压缩阈值的基线
            self._last_prompt_tokens = prompt_tokens
            main_completion_tokens += completion_tokens
            main_cached_tokens += _cached_tokens(response.usage)
            llm_ms = int((time.perf_counter() - request_started) * 1000)
            # 非流式下没有"首片"概念，用 llm_ms 估算（字段说明里注明）
            ttft_ms = (
                int((first_chunk[0] - request_started) * 1000) if first_chunk else llm_ms
            )

            if not response.tool_calls:
                self.log.append(
                    "assistant_message", {"text": response.text, "tool_calls": []}
                )
                self._trace_step(
                    turn_id=turn_id,
                    step=steps,
                    system=system,
                    tools_schema=tools,
                    recorded_prompt=recorded_prompt,
                    response=response,
                    compaction=compaction,
                    ttft_ms=ttft_ms,
                    llm_ms=llm_ms,
                    tool_results=[],
                    approvals=self._approvals_since(step_seq_mark),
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
                if self._cancel.is_set():
                    return self._abort(
                        turn_id, steps, compactions, main_prompt_tokens,
                        main_completion_tokens, main_cached_tokens, started,
                        reason="cancelled",
                    )
                results = self.pipeline.execute_batch(response.tool_calls, self.agent_key)
            except KeyboardInterrupt:
                return self._abort(
                    turn_id, steps, compactions,
                    main_prompt_tokens, main_completion_tokens, main_cached_tokens, started,
                )
            for result in results:
                self.log.append("tool_result", result.as_payload())

            self._trace_step(
                turn_id=turn_id,
                step=steps,
                system=system,
                tools_schema=tools,
                recorded_prompt=recorded_prompt,
                response=response,
                compaction=compaction,
                ttft_ms=ttft_ms,
                llm_ms=llm_ms,
                tool_results=results,
                approvals=self._approvals_since(step_seq_mark),
            )

            for call, result in zip(response.tool_calls, results):
                reminder = self.guard.observe(
                    self.agent_key,
                    call.name,
                    call.arguments,
                    is_error=result.is_error,
                )
                if reminder:
                    self.log.append("notice", {"text": reminder, "kind": "repeat_reminder"})
                if self.guard.hard_stop:
                    # 无进展熔断：同一调用重复到上限，继续跑只会烧 token。
                    # _abort 会写一条 kind=no_progress 的 notice，这里不重复写。
                    return self._abort(
                        turn_id, steps, compactions, main_prompt_tokens,
                        main_completion_tokens, main_cached_tokens, started,
                        reason="no_progress",
                    )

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

    @staticmethod
    def _is_context_overflow(exc: Exception) -> bool:
        text = str(exc).lower()
        if "400" not in text and "context" not in text:
            return False
        return any(word in text for word in ("context", "maximum", "too long", "length"))

    def _complete_with_retry(
        self,
        messages: list[dict],
        tools: list[dict],
        max_tokens: int | None = None,
        on_text=None,
        overflow_retry: list[bool] | None = None,
    ):
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                return self.llm.complete(
                    messages, tools, max_tokens=max_tokens, purpose="main", on_text=on_text
                )
            except LLMError as exc:
                # 上下文超限：强制压缩一次，再用新上下文重试一次
                if (
                    overflow_retry is not None
                    and not overflow_retry[0]
                    and self._is_context_overflow(exc)
                    and self.config.compaction_enabled
                ):
                    overflow_retry[0] = True
                    forced = self.compactor.compact_if_needed(
                        "overflow", turn_id=None, force=True
                    )
                    self.log.append(
                        "notice",
                        {
                            "text": f"上下文超限（{exc}）；已强制压缩一次并重试",
                            "kind": "context_overflow",
                        },
                    )
                    continue
                last_error = exc
                # B6：确定性失败不重试。
                if not exc.retryable or attempt >= self.config.max_retries:
                    break
                backoff = self.config.retry_backoff_s
                delay = backoff[min(attempt, len(backoff) - 1)] if backoff else 0.0
                if delay > 0 and self.config.retry_jitter > 0:
                    # 对称抖动：delay * uniform(1-jitter, 1+jitter)
                    delay *= (
                        1 - self.config.retry_jitter
                        + 2 * self.config.retry_jitter * random.random()
                    )
                print(f"[loop] retry {attempt + 1} after {delay:.1f}s: {exc}")
                time.sleep(delay)
        # P1-7：原样抛出，保留 status 与异常链，日志里 401 和 500 才不会长得一样。
        raise last_error if last_error else LLMError("unknown llm failure")

    def _approvals_since(self, mark: int) -> list[dict[str, Any]]:
        """本轮 step 之后发生的审批，带工具名（decided 事件本身不记 tool_name）。"""
        asked: dict[str, str] = {
            event.payload["request_id"]: event.payload["tool_name"]
            for event in self.log.read()
            if event.type == "approval_asked"
        }
        out: list[dict[str, Any]] = []
        for event in self.log.read():
            if event.type != "approval_decided" or event.seq <= mark:
                continue
            out.append(
                {
                    "tool": asked.get(event.payload["request_id"], "?"),
                    "outcome": event.payload["outcome"],
                    "decided_by": event.payload["decided_by"],
                }
            )
        return out

    def _trace_step(
        self,
        *,
        turn_id: str,
        step: int,
        system: str,
        tools_schema: list[dict],
        recorded_prompt: int,
        response: Any,
        compaction: dict[str, Any] | None,
        ttft_ms: int | None,
        llm_ms: int,
        tool_results: list[Any],
        approvals: list[dict[str, Any]],
    ) -> None:
        usage = getattr(response, "usage", {}) or {}
        doc_tokens_available = self.memory.doc.stats().get("tokens", 0)
        doc_still_visible = any(
            DOC_SOURCE_MARKER in str(message.get("content") or "")
            for message in self.log.derive_messages()
        )
        injected = 0
        if self.config.doc_mode == "persistent":
            injected = doc_tokens_available
        elif self.config.doc_mode == "volatile" and doc_still_visible:
            injected = doc_tokens_available

        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        cached = _cached_tokens(usage)
        system_tokens = estimate_text_tokens(system)
        tools_tokens = estimate_text_tokens(json.dumps(tools_schema, ensure_ascii=False))

        self._turn_sections["system"] += system_tokens
        self._turn_sections["doc"] += injected
        self._turn_sections["history"] += recorded_prompt
        self._turn_sections["tools"] += tools_tokens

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
                "llm_ms": llm_ms,
                "turn_elapsed_s": round(
                    time.perf_counter() - self._turn_started, 3
                ),
                # 卡 7：token 分区（估算，标注在字段名里）
                "tokens": {
                    "system_estimated": system_tokens,
                    "doc_estimated": injected,
                    "history_estimated": recorded_prompt,
                    "tools_estimated": tools_tokens,
                },
                "cache": {
                    "hit": cached,
                    "miss": max(0, prompt_tokens - cached) if prompt_tokens else 0,
                },
                "subagents": list(self.services.subagents_run),
                "tools": [
                    {
                        "name": result.name,
                        "ms": result.duration_ms,
                        "ok": not result.is_error,
                        "truncated": result.truncated,
                    }
                    for result in tool_results
                ],
                "approvals": approvals,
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

    def _run_session_hooks(self, name: str) -> None:
        """卡 31：session_start / session_end。失败只记 notice，不影响主流程。"""
        hooks = self.services.hooks or {}
        commands = hooks.get(name) or []
        if not commands or name in getattr(self, "_session_hooks_done", set()):
            return
        self._session_hooks_done = getattr(self, "_session_hooks_done", set()) | {name}
        outcomes = run_hooks(
            commands,
            {"event": name, "workspace": str(self.config.workspace)},
            cwd=self.config.workspace,
        )
        for text in hook_notices(outcomes):
            self.log.append("notice", {"text": text, "kind": "hook"})

    def close(self, *, verify_workspace: bool = False) -> int:
        """卡 11/22/25：收尾。杀掉存活的后台 job，关闭 MCP 子进程。

        verify_workspace 只给测试用：删掉 job 的 workspace 来证明进程真的没了。
        """
        self._run_session_hooks("session_end")
        if self.services.mcp is not None:
            self.services.mcp.close()
        if self.services.jobs is None:
            return 0
        return self.services.jobs.close(verify_workspace=verify_workspace)

    def _subagent_tokens(self) -> int:
        """本轮已花的子 agent token（卡 47：计入父轮预算）。"""
        total = 0
        for item in getattr(self.services, "subagents_run", []) or []:
            total += int(item.get("prompt_tokens", 0)) + int(
                item.get("completion_tokens", 0)
            )
        return total

    def cancel(self) -> None:
        """请求取消：subprocess 类工具执行中即可生效（读循环轮询，通常 < 1s）；
        纯 Python 工具不可抢占，在工具边界生效。"""
        self._cancel.set()

    def _abort(
        self,
        turn_id: str,
        steps: int,
        compactions: list[dict[str, Any]],
        main_prompt_tokens: int,
        main_completion_tokens: int,
        main_cached_tokens: int,
        started: float,
        reason: str = "aborted",
    ) -> TurnResult:
        """中断/取消：补齐未完成的工具结果，写 turn_end(reason)，重启后不需要再 repair。"""
        repaired = self.log.repair_dangling_calls()
        label = {
            "cancelled": "任务被取消",
            "no_progress": "无进展熔断（同一调用重复到上限）",
        }.get(reason, "用户中断（Ctrl+C）")
        self.log.append(
            "notice",
            {"text": f"{label}，补齐 {repaired} 条缺失的工具结果", "kind": reason},
        )
        return self._close(
            turn_id, steps, reason, None, compactions,
            main_prompt_tokens, main_completion_tokens, main_cached_tokens, started,
        )

    # ---------- 卡 39：goal loop ----------

    def _default_goal_met(self) -> bool:
        goal = getattr(self.services, "goal", None)
        if goal is not None and getattr(goal, "completed", False):
            return True
        board = getattr(self.services, "board", None)
        return bool(board is not None and board.all_done())

    def run_goal(self, goal: GoalState | str, evaluator=None, progress=None) -> GoalResult:
        """反复 run_turn 直到达成/超预算/停滞。evaluator 可选，默认看任务板。"""
        state = goal if isinstance(goal, GoalState) else GoalState(objective=str(goal))
        self.services.goal = state
        result = GoalResult(goal=state)
        no_change = 0
        warned = False
        while True:
            turn = self.run_turn(state.objective)
            state.rounds += 1
            state.add_usage(turn.prompt_tokens + turn.completion_tokens)
            result.turns.append(turn)

            met = evaluator(turn) if evaluator is not None else self._default_goal_met()
            changes = getattr(self, "_last_changes", {}) or {}
            if changes.get("files"):
                no_change = 0
            else:
                no_change += 1

            if met:
                state.reason = "goal_met"
                return result
            if state.rounds >= state.max_rounds or state.used_tokens >= state.token_budget:
                state.reason = "budget"
                return result
            # stalled 先降级为提醒：只读目标（比如"分析这个仓库"）靠结论收尾，
            # 不该在 2 轮时就被判死；连续 4 轮无变化才终止。
            if no_change == 2 and not warned:
                warned = True
                self.log.append(
                    "notice",
                    {
                        "text": "连续 2 轮 workspace 无变化：请给出计划或结论；"
                        "若本轮确实没有文件改动，用 goal_complete 显式声明完成。",
                        "kind": "goal_stalled_hint",
                    },
                )
            if no_change >= 4:
                state.reason = "stalled"
                return result
            if progress is not None:
                progress(state)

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

        plan = getattr(self.services, "plan", None)
        if plan is not None and plan.active and text:
            # 计划阶段的模型输出就是计划本身：落到 plan.md，下一轮注入 system
            plan.plan_text = text
            try:
                (self.log.path.parent / "plan.md").write_text(text, encoding="utf-8")
            except OSError:
                pass
        changes = diff(getattr(self, "_before", None) or capture(self.config.workspace),
                       capture(self.config.workspace))
        self._last_changes = changes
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
                "cache_hit": main_cached_tokens,
                "cache_miss": max(0, main_prompt_tokens - main_cached_tokens),
                "tokens_by_section": dict(getattr(self, "_turn_sections", {})),
                "changes": changes,
                "compaction_prompt_tokens": compaction_prompt_tokens,
                "compaction_completion_tokens": compaction_completion_tokens,
                "doc_tokens_injected": self._doc_injected_now(),
                "repaired_calls": self.log.repaired_calls,
                "surface_tokens": self.log.estimate_tokens(),
                "wall_ms": int((time.perf_counter() - started) * 1000) if started else 0,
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
