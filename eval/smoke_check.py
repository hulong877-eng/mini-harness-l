"""阶段 A 冒烟体检：只看管道健康度，不看结论。

四条指标对应"这批数据能不能用来做实验"：
  [1] reason != completed 的比例     —— 任务描述 / max_steps 是否合适
  [2] 压缩臂里 compactions > 0 的比例 —— 压缩没触发，H1 无从谈起
  [3] convention 任务上 DpC vs L 的差 —— 约定没被读到，就别跑 B 阶段
  [4] prompt_tokens 真实量级          —— 用它重算正式实验预算

任何一条 FAIL，退出码 1。
"""

from __future__ import annotations


from mini_harness.console import ensure_utf8_stdout
import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_RESULTS = ROOT / "results"
COMPACTION_ARMS = ("LC", "DvC", "DpC")


def load_records(
    results_root: Path, run_id: str | None = None, batch_id: str | None = None
) -> list[dict]:
    records = []
    for path in sorted(results_root.glob("*/*/rep*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if record.get("mock"):
            continue
        if run_id and record.get("run_id") != run_id:
            continue
        if batch_id and (record.get("env") or {}).get("batch_id") != batch_id:
            continue
        records.append(record)
    return records


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def check_reason(records: list[dict]) -> tuple[str, str]:
    bad = [r for r in records if r.get("reason") != "completed"]
    ratio = len(bad) / len(records)
    detail = f"{len(bad)}/{len(records)} 未正常收尾（{_pct(ratio)}）"
    if ratio > 0.2:
        reasons = defaultdict(int)
        for record in bad:
            reasons[record.get("reason")] += 1
        return "FAIL", detail + f" → {dict(reasons)}；任务太难或 max_steps 太小"
    if ratio > 0.05:
        return "WARN", detail
    return "PASS", detail


def check_compaction(records: list[dict]) -> tuple[str, str]:
    scoped = [r for r in records if r["arm"] in COMPACTION_ARMS]
    if not scoped:
        return "FAIL", "没有压缩臂的数据"
    fired = [r for r in scoped if r.get("compactions", 0) > 0]
    ratio = len(fired) / len(scoped)
    detail = f"{len(fired)}/{len(scoped)} 的压缩臂触发了压缩（{_pct(ratio)}）"
    if ratio == 0:
        return "FAIL", detail + " → 阈值对这批任务太高，H1 无从谈起"
    if ratio < 0.1:
        return "WARN", detail + " → 触发太少，长任务的压缩信号会很弱"
    return "PASS", detail


def check_convention_signal(records: list[dict]) -> tuple[str, str]:
    convention_tasks = {r["task_id"] for r in records if r.get("category") == "convention"}
    if not convention_tasks:
        return "FAIL", "没有 convention 类任务"

    def passed(arm: str) -> tuple[int, int]:
        values = [
            r["convention_ok"]
            for r in records
            if r["arm"] == arm
            and r["task_id"] in convention_tasks
            and r.get("convention_ok") is not None
        ]
        return sum(values), len(values)

    dpc, dpc_n = passed("DpC")
    baseline, baseline_n = passed("L")
    detail = f"DpC {dpc}/{dpc_n} vs L {baseline}/{baseline_n}（{len(convention_tasks)} 个约定任务）"
    if dpc_n == 0 or baseline_n == 0:
        return "FAIL", detail + " → 缺数据"
    if dpc <= baseline:
        return "FAIL", detail + " → 约定没被读到，先修注入再跑 B 阶段"
    return "PASS", detail


def check_token_scale(records: list[dict]) -> tuple[str, str]:
    tokens = sorted(r.get("prompt_tokens", 0) for r in records)
    nonzero = [value for value in tokens if value > 0]
    if not nonzero:
        return "FAIL", "所有 prompt_tokens 都是 0 —— 计量断了"
    median = statistics.median(nonzero)
    p90 = nonzero[int(len(nonzero) * 0.9) - 1] if len(nonzero) > 1 else nonzero[0]
    total = sum(nonzero)
    projected = total * 2  # reps=2
    detail = (
        f"中位 {median:.0f} · p90 {p90} · 本次合计 {total:,} · "
        f"reps=2 预计 {projected:,} prompt token"
    )
    return "PASS", detail


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(prog="eval.smoke_check")
    parser.add_argument("--results", default=str(DEFAULT_RESULTS))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--batch-id", default=None)
    args = parser.parse_args(argv)

    records = load_records(Path(args.results), args.run_id, args.batch_id)
    if not records:
        print("没有真实记录（mock 被过滤）", file=sys.stderr)
        return 2

    checks = [
        ("[1] 正常收尾率", check_reason),
        ("[2] 压缩触发率", check_compaction),
        ("[3] 约定被读到", check_convention_signal),
        ("[4] token 量级", check_token_scale),
    ]

    print(f"阶段 A 体检 · {len(records)} 条记录")
    blocking = 0
    for name, fn in checks:
        state, detail = fn(records)
        print(f"  [{state}] {name}：{detail}")
        if state == "FAIL":
            blocking += 1

    print()
    if blocking:
        print(f"{blocking} 项 FAIL —— 不要跑 B 阶段，先修。", file=sys.stderr)
        return 1
    print("管道健康，可以跑正式实验（B 阶段）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
