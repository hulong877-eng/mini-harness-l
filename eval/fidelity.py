"""压缩保真度：真 LLM 摘要之后，早期埋下的事实还剩多少？

做法：把 10 条事实埋在对话早期，后面塞 30 轮无关填充，强制压缩一次，
看摘要里保留了多少条。这是"压一百次还不坏"的**内容**维度（30 轮压力测试只测机制）。

用法：MINI_API_KEY=... python -m eval.fidelity --runs 3
"""
from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

from mini_harness import Config, LogStore
from mini_harness.compaction import Compactor
from mini_harness.runtime import OpenAICompatLLM

# (类别, 埋进对话的原文, 摘要里应该保留的关键片段)
FACTS: list[tuple[str, str, str]] = [
    ("路径", "src/api/auth.py", "auth.py"),
    ("路径", "tests/test_checkout.py", "test_checkout.py"),
    ("命令", "pytest -x -q", "pytest -x"),
    ("报错", "ImportError: cannot import name 'Queue' from 'collections'", "cannot import name 'Queue'"),
    ("标识符", 'refund_id = "R-2026-0712"', "R-2026-0712"),
    ("数值", "上下文窗口是 128000 token", "128000"),
    ("偏好", "统一用 httpx，不要用 requests", "httpx"),
    ("配置", "timeout_ms = 8000", "8000"),
    ("签名", "def settle(order_id: str) -> bool", "settle(order_id"),
    ("模块", "from src.pay import settle", "src.pay"),
]


def build_log() -> LogStore:
    log = LogStore(Path(tempfile.mkdtemp()) / "s.jsonl")
    log.append("user_message", {"text": "改造支付结算模块，注意遵守项目约定。", "source": "user"})
    for index, (_cat, fact, _marker) in enumerate(FACTS):
        log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": f"f{index}", "name": "read", "arguments": {}}]},
        )
        log.append(
            "tool_result",
            {"call_id": f"f{index}", "name": "read",
             "content": f"读到的关键信息：{fact}（记下来，后面要用）", "is_error": False},
        )
    for index in range(30):
        log.append(
            "assistant_message",
            {"text": "", "tool_calls": [{"call_id": f"p{index}", "name": "read", "arguments": {}}]},
        )
        log.append(
            "tool_result",
            {"call_id": f"p{index}", "name": "read",
             "content": "无关代码填充：\n" + "x" * 3000, "is_error": False},
        )
    return log


def run_once(llm: OpenAICompatLLM) -> dict[str, bool]:
    log = build_log()
    cfg = Config(
        workspace=Path(tempfile.mkdtemp()),
        arm="LC",
        context_window=4000,
        output_reserve=400,
        headroom_tokens=400,
        summary_max_tokens=4096,
    )
    comp = Compactor(cfg, log, llm)
    result = comp.compact_if_needed("pressure", force=True)
    assert result and result.get("summarized"), result
    summary = ""
    for event in log.read():
        if event.type == "compaction_summary":
            summary = event.payload.get("summary_text", "")
    summary_l = summary.lower()
    return {marker: marker.lower() in summary_l for _cat, _fact, marker in FACTS}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()

    api_key = os.environ.get("MINI_API_KEY")
    if not api_key:
        raise SystemExit("set MINI_API_KEY first")
    llm = OpenAICompatLLM(
        base_url=os.environ.get("MINI_API_BASE", "https://api.deepseek.com/v1"),
        api_key=api_key,
        model=os.environ.get("MINI_MODEL", "deepseek-chat"),
    )
    try:
        totals = {marker: 0 for _cat, _fact, marker in FACTS}
        for run in range(args.runs):
            kept = run_once(llm)
            for marker, ok in kept.items():
                totals[marker] += int(ok)
            rate = sum(kept.values()) / len(kept)
            print(f"run {run + 1}: {sum(kept.values())}/{len(kept)} = {rate:.0%}")
        print("\n按事实：")
        for (_cat, _fact, marker), n in zip(FACTS, totals.values()):
            print(f"  {'✓' if n == args.runs else ('✗' if n == 0 else '~')} {marker!r:35s} {n}/{args.runs}")
        overall = sum(totals.values()) / (len(FACTS) * args.runs)
        print(f"\n总体保真度 = {overall:.0%}")
    finally:
        llm.close()


if __name__ == "__main__":
    main()
