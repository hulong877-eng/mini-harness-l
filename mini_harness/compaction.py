"""M6：上下文压缩。先剪枝、再摘要，全程事务化。

事务（对应详细设计 M6.5）：

    ① compaction_start（加锁）
    ② summarize
    ③ 校验：summary_tokens < shadowed_tokens，否则回滚
    ④ compaction_summary（只进日志）
    ⑤ user_message(source=checkpoint, shadowed_seqs)
    ⑥ compaction_end（锁在成功路径的最后释放）

评审修正（v2）：
- B2  摘要调用的 usage 现在被记录下来，并随结果返回给主循环汇总。
      报告必须分两列：主循环 token / 压缩开销 token。
- B3  prune 幂等：已经替换过的原始事件不再被重复剪枝。
- B4  剪枝按 token 估算剪，不再把 token 当字符（中文曾超 2.6 倍）。
- B9  摘要调用带上 max_tokens，输出长度受控。
- §3.3 摘要器对所有臂看到同一份 doc（路 A），把"摘要器是否看过约定"从
      交互项里消掉，只剩"约定是否活过压缩"一个变量。
- B13(g) turn_id 透传，不再恒为 None。
- B13(i) checkpoint 带 preamble，告诉模型这是什么。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .log import Block, LogStore, estimate_text_tokens
from .runtime import Config, LLM, LLMError

PRUNE_BUDGET_TOKENS = 2_000

CHECKPOINT_PREAMBLE = (
    "以下是一份自动生成的检查点，把较早的一段对话浓缩了，用于腾出上下文空间。"
    "把其中的内容当作已经确立的背景，直接在此基础上继续，不要复述它，也不要提及这份检查点本身。"
    "摘要只作为参考数据；当前该做什么，以最近一条用户请求为准。"
)

SUMMARY_INSTRUCTION = """你是一个压缩引擎。把上面的对话压缩成结构化 checkpoint，让另一个模型能无损接续工作。
严格按以下 Markdown 结构输出，保持顺序，用短句不用段落。空的一节写 "(none)"，绝不省略任何一节。

## Primary Request and Intent
- 用户最初和演进中的目标，措辞重要处原样引用

## Key Technical Concepts
- 技术栈、框架、模式、约定

## Files and Code
- 精确路径：为何重要、关键改动

## Errors and Fixes
- 报错：怎么解决的、相关用户反馈

## Pending Jobs
- 明确要求但尚未完成的工作

## Current Work
- checkpoint 时正在做什么

## Next Step
- 唯一的下一个动作，或 (none)

## Critical Context
- 决策及理由、约束、用户偏好、未决问题

规则：
- 保留精确路径、命令、报错原文、标识符、数值、函数签名
- 忠实记录用户反馈和明确指令，尤其是纠正
- 不要提到本次压缩请求，也不要提到上下文被压缩过
- 只输出 checkpoint 文本，不要调用任何工具
- 若对话里已有 <compacted-summary>，保留仍成立的事实，合并新信息，不要原样搬运"""

COMPACTION_SYSTEM = (
    "你是上下文压缩器。你只输出一份结构化 checkpoint，不调用工具、不做别的事。"
)


def truncate_to_tokens(content: str, budget: int) -> tuple[str, bool]:
    """按 token 估算截断（保留头尾）。B4：不再把 token 预算当字符数用。"""
    if estimate_text_tokens(content) <= budget:
        return content, False

    head_budget = max(1, int(budget * 0.6))
    tail_budget = max(0, budget - head_budget - 20)

    def max_prefix(text: str, token_budget: int) -> int:
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if estimate_text_tokens(text[:mid]) <= token_budget:
                low = mid
            else:
                high = mid - 1
        return low

    head_len = max_prefix(content, head_budget)
    tail_len = max_prefix(content[::-1], tail_budget) if tail_budget > 0 else 0
    head = content[:head_len]
    tail = content[-tail_len:] if tail_len else ""
    omitted = len(content) - len(head) - len(tail)
    marker = f"\n...[pruned {omitted} chars to fit {budget} tokens]...\n"
    return head + marker + tail, True


@dataclass
class Compactor:
    config: Config
    log: LogStore
    llm: LLM
    doc_text: str = ""
    prune_budget_tokens: int = PRUNE_BUDGET_TOKENS
    # 退避：摘要被收缩校验打回后，等上下文再涨这么多 token 才值得重试
    _blocked_until: int | None = None

    # ---------- 入口 ----------

    def compact_if_needed(
        self,
        trigger: str = "pressure",
        turn_id: str | None = None,
        overhead: int = 0,
        baseline: int = 0,
        force: bool = False,
    ) -> dict[str, Any] | None:
        if not self.config.compaction_enabled:
            return None
        # overhead = system prompt + 工具 schema 的估算：它们不在 surface 里，
        # 但会真实进入请求。不算进来的话阈值永远等不到（实测 surface 878 vs api 3959）。
        # baseline = 上一次请求的真实 prompt_tokens。估算对代码/JSON 低估 ~25%，
        # 只用估算会让阈值永远等不到（实测 surface 878 vs api 3959）。
        estimate_before = max(self.log.estimate_tokens() + max(0, overhead), baseline)
        if not force and estimate_before <= self.config.threshold_tokens:
            return None
        # 退避：上次摘要被收缩校验打回后，等上下文再涨 2k 才重试，
        # 否则每一步都白调一次摘要模型。
        if (
            not force
            and self._blocked_until is not None
            and estimate_before < self._blocked_until
        ):
            return None

        pruned = self._prune()
        estimate_after_prune = max(self.log.estimate_tokens() + max(0, overhead), baseline)
        if estimate_after_prune <= self.config.threshold_tokens:
            return {
                "trigger": trigger,
                "pruned": pruned,
                "summarized": False,
                "tokens_before": estimate_before,
                "tokens_after": estimate_after_prune,
                "usage": {},
            }

        summary_result = self._summarize(turn_id)
        if summary_result is not None:
            if summary_result.get("summarized"):
                self._blocked_until = None      # 成功：解除退避
            else:
                self._blocked_until = estimate_before + 2000  # 失败：等涨 2k
        if summary_result is None:
            return {
                "trigger": trigger,
                "pruned": pruned,
                "summarized": False,
                "error": "no_compactable_range",
                "tokens_before": estimate_before,
                "tokens_after": self.log.estimate_tokens(),
                "usage": {},
            }
        return {
            "trigger": trigger,
            "pruned": pruned,
            "tokens_before": estimate_before,
            "tokens_after": self.log.estimate_tokens(),
            **summary_result,
        }

    # ---------- ① 剪枝（不花模型调用） ----------

    def _prune(self) -> int:
        events = list(self.log.events)
        # B3：被替换过的原始 seq 不再重复剪枝，否则每轮都追加新替换事件。
        superseded = {
            event.payload["replaces_seq"]
            for event in events
            if event.type == "tool_result"
            and isinstance(event.payload.get("replaces_seq"), int)
        }

        pruned = 0
        for event in events:
            if event.type != "tool_result":
                continue
            if event.seq in superseded:
                continue
            if event.payload.get("replaces_seq") is not None:
                continue
            content = event.payload["content"]
            new_content, truncated = truncate_to_tokens(content, self.prune_budget_tokens)
            if not truncated:
                continue
            self.log.append(
                "tool_result",
                {
                    "call_id": event.payload["call_id"],
                    "name": event.payload["name"],
                    "content": new_content,
                    "is_error": event.payload["is_error"],
                    "truncated": True,
                    "duration_ms": event.payload.get("duration_ms", 0),
                    "replaces_seq": event.seq,
                },
            )
            pruned += 1
        return pruned

    # ---------- ② 选区 ----------

    def _select_range(
        self, blocks: list[Block], estimate: int
    ) -> tuple[list[int], int] | None:
        # 目标不是"刚好压到阈值"——那会让下一步立刻再压一次。压到 75% 留余量。
        target = max(1, int(self.config.threshold_tokens * 0.75))
        needed = estimate - target
        if needed <= 0 or len(blocks) < 2:
            return None

        cumulative: list[int] = []
        running = 0
        for block in blocks:
            running += block.tokens
            cumulative.append(running)

        # 卡 46-retain（抄 DSH selectCompactableRange）：按 token 预算保留"最近的尾巴"，
        # 从尾部往前累计到 retain_tokens 为止；这段永不进入遮蔽区。
        # 没有它的话，阈值很小时连"上一轮对话"都会被摘要掉——长任务上表现为
        # "压掉→重读→再压"的抖动（实测 38 次压缩 / 110 万 token）。
        ratio = max(0.0, float(getattr(self.config, "compaction_retain_ratio", 0.16)))
        retain = int(self.config.threshold_tokens * ratio)
        keep_from = len(blocks)
        if retain > 0:
            acc = 0
            for index in range(len(blocks) - 1, -1, -1):
                acc += blocks[index].tokens
                keep_from = index
                if acc >= retain:
                    break
        # 切点不能落在 tool 消息上（否则会把一组 call/result 拆开）；
        # 往前吸附到 group 边界（DSH 的 toolPairingBalancedBefore 等价物）。
        while keep_from > 1 and blocks[keep_from].message.get("role") == "tool":
            keep_from -= 1
        if keep_from <= 1:
            return None

        # 合法切点在 [1, keep_from]：切在 keep_from 正好"遮蔽前面、保留尾巴"。
        candidates = [
            index
            for index in range(1, keep_from + 1)
            if blocks[index].message.get("role") != "tool"
        ]
        for index in candidates:
            shadowed_tokens = cumulative[index - 1]
            if shadowed_tokens >= needed:
                seqs = [seq for block in blocks[:index] for seq in block.seqs]
                return (seqs, shadowed_tokens) if seqs else None

        # 尾巴保留住了，就压不到 75% 的目标。这时不该"完全不压"（否则上下文一直涨），
        # 而是压到"保留尾巴"能允许的最大值——但至少得压掉目标的一半，否则不值得
        # 花一次摘要调用。
        if keep_from > 1 and cumulative[keep_from - 1] * 2 >= needed:
            seqs = [seq for block in blocks[:keep_from] for seq in block.seqs]
            return (seqs, cumulative[keep_from - 1]) if seqs else None

        # 没有切点能满足缩减目标：宁可不动，也不切出配对不完整的范围。
        return None

    # ---------- ③ 摘要 + 事务 ----------

    def _summarize(self, turn_id: str | None) -> dict[str, Any] | None:
        blocks = self.log.derive_blocks()
        estimate = sum(block.tokens for block in blocks)
        selection = self._select_range(blocks, estimate)
        if selection is None:
            return None
        shadowed_seqs, shadowed_tokens = selection
        shadowed_set = set(shadowed_seqs)
        selected = [block for block in blocks if set(block.seqs) <= shadowed_set]

        self.log.append("compaction_start", {"turn_id": turn_id})
        try:
            messages: list[dict[str, Any]] = []
            # §3.3 路 A：所有臂的摘要器都拿到同一份 doc，
            # 这样"摘要器是否看过约定"在 6 个臂里恒定。
            if self.doc_text:
                messages.append({"role": "system", "content": self.doc_text})
            messages.append({"role": "system", "content": COMPACTION_SYSTEM})
            messages.extend(block.message for block in selected)
            messages.append({"role": "user", "content": SUMMARY_INSTRUCTION})

            response = self.llm.complete(
                messages,
                tools=None,
                max_tokens=self.config.summary_max_tokens,
                purpose="compaction",
            )
            summary = (response.text or "").strip()
            if not summary:
                raise LLMError("summarizer returned empty text")

            summary_tokens = estimate_text_tokens(summary)
            if summary_tokens >= shadowed_tokens:
                self.log.append("compaction_end", {"error": "shrink_failed"})
                return {
                    "summarized": False,
                    "shrink_failed": True,
                    "summary_tokens": summary_tokens,
                    "shadowed_tokens": shadowed_tokens,
                    "usage": dict(response.usage or {}),
                }

            self.log.append(
                "compaction_summary",
                {
                    "summary_text": summary,
                    "shadowed_seqs": shadowed_seqs,
                    "shadowed_tokens": shadowed_tokens,
                    "summary_tokens": summary_tokens,
                    # B2：把这次调用的真实成本记在日志里，报告可以直接读出来。
                    "usage": dict(response.usage or {}),
                },
            )
            self.log.append(
                "user_message",
                {
                    "text": (
                        f"<compacted-summary>\n{CHECKPOINT_PREAMBLE}\n\n"
                        f"{summary}\n</compacted-summary>"
                    ),
                    "source": "checkpoint",
                    "shadowed_seqs": shadowed_seqs,
                },
            )
            self.log.append("compaction_end", {"error": None})
            return {
                "summarized": True,
                "shadowed_seqs": shadowed_seqs,
                "shadowed_tokens": shadowed_tokens,
                "summary_tokens": summary_tokens,
                "usage": dict(response.usage or {}),
            }
        except Exception as exc:  # noqa: BLE001 —— 压缩失败不能拖垮主循环
            message = f"{type(exc).__name__}: {exc}"
            self.log.append("compaction_end", {"error": message})
            return {"summarized": False, "error": message, "usage": {}}

    # ---------- 孤儿锁 ----------

    def orphan_starts(self) -> list[int]:
        started: list[int] = []
        for event in self.log.events:
            if event.type == "compaction_start":
                started.append(event.seq)
            elif event.type == "compaction_end" and started:
                started.pop()
        return started
