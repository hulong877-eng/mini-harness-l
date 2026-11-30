"""报告：从 results/ 聚合，不手改数字。

评审 v2 修正：
- P0-2 `convention_ok` 可能是 `None`（任务没有该项检查），分母只数非 None 的记录。
- P0-7 分母用"运行次数"而不是"任务数"；默认过滤 mock 记录。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_RESULTS = ROOT / "results"


def load_records(
    results_root: Path, *, include_mock: bool = False, run_id: str | None = None
) -> list[dict]:
    records = []
    for path in sorted(results_root.glob("*/*/rep*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"[report] skip malformed {path}", file=sys.stderr)
            continue
        if record.get("mock") and not include_mock:
            continue
        if run_id and record.get("run_id") != run_id:
            continue
        records.append(record)
    return records


def _mean(values: list[float]) -> float:
    return round(statistics.fmean(values), 1) if values else 0.0


def summarize(records: list[dict]) -> dict[str, dict]:
    """分子=通过的运行次数，分母=该指标有效的运行次数（None 不计入）。"""
    by_arm: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        by_arm[record["arm"]].append(record)

    table: dict[str, dict] = {}
    for arm, items in by_arm.items():
        convention_items = [item for item in items if item.get("convention_ok") is not None]
        table[arm] = {
            "runs": len(items),
            "tasks": len({item["task_id"] for item in items}),
            "functional": sum(1 for item in items if item.get("functional_ok")),
            "functional_n": len(items),
            "convention": sum(1 for item in convention_items if item["convention_ok"]),
            "convention_n": len(convention_items),
            "tampered": sum(1 for item in items if item.get("tampered")),
            "repaired": sum(1 for item in items if item.get("repaired_calls")),
            "prompt_tokens": _mean([item.get("prompt_tokens", 0) for item in items]),
            "compaction_tokens": _mean(
                [item.get("compaction_prompt_tokens", 0) for item in items]
            ),
            "steps": _mean([item.get("steps", 0) for item in items]),
        }
    return table


def paired(records: list[dict], arm_a: str, arm_b: str, metric: str) -> dict:
    """同一任务、同一 rep 上的配对对比。"""
    index: dict[tuple[str, int], dict[str, dict]] = defaultdict(dict)
    for record in records:
        index[(record["arm"], record["rep"])][record["task_id"]] = record

    only_a = only_b = both = neither = 0
    for rep in {record["rep"] for record in records}:
        left = index.get((arm_a, rep), {})
        right = index.get((arm_b, rep), {})
        for task_id in set(left) & set(right):
            a_ok = left[task_id].get(metric)
            b_ok = right[task_id].get(metric)
            if a_ok is None or b_ok is None:
                continue
            if a_ok and not b_ok:
                only_a += 1
            elif b_ok and not a_ok:
                only_b += 1
            elif a_ok and b_ok:
                both += 1
            else:
                neither += 1
    return {"only_a": only_a, "only_b": only_b, "both": both, "neither": neither}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eval.report")
    parser.add_argument("--results", default=str(DEFAULT_RESULTS))
    parser.add_argument("--metric", default="functional_ok")
    parser.add_argument("--include-mock", action="store_true")
    parser.add_argument("--run-id", default=None)
    args = parser.parse_args(argv)

    records = load_records(
        Path(args.results), include_mock=args.include_mock, run_id=args.run_id
    )
    if not records:
        print("没有结果记录（mock 记录默认被过滤）", file=sys.stderr)
        return 2

    run_ids = {record.get("run_id") for record in records}
    if len(run_ids) > 1:
        print(
            f"[report] 警告：混入了 {len(run_ids)} 个 run_id，建议用 --run-id 指定一次实验",
            file=sys.stderr,
        )

    table = summarize(records)
    print("arm    runs  tasks  func     conv     tamper  repaired  prompt_tok  comp_tok  steps")
    for arm in sorted(table):
        row = table[arm]
        conv = f"{row['convention']}/{row['convention_n']}"
        print(
            f"{arm:5s} {row['runs']:5d} {row['tasks']:6d} "
            f"{row['functional']:3d}/{row['functional_n']:<4d} "
            f"{conv:8s} "
            f"{row['tampered']:6d} {row['repaired']:9d} "
            f"{row['prompt_tokens']:10.1f} {row['compaction_tokens']:9.1f} {row['steps']:6.1f}"
        )

    categories: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for record in records:
        categories[(record["arm"], record["category"])].append(record)

    print("\nby category (func / conv):")
    for arm in sorted(table):
        parts = []
        for category in ("short", "crossfile", "long", "convention"):
            items = categories.get((arm, category), [])
            if not items:
                continue
            func = sum(1 for item in items if item.get("functional_ok"))
            conv_items = [item for item in items if item.get("convention_ok") is not None]
            conv = sum(1 for item in conv_items if item["convention_ok"])
            parts.append(f"{category}={func}/{len(items)}·{conv}/{len(conv_items)}")
        print(f"  {arm:5s} " + "  ".join(parts))

    print("\npaired comparisons（同任务同 rep）")
    for left, right in (("Dp", "Dv"), ("DpC", "DvC"), ("LC", "L"), ("DpC", "Dp")):
        if left in table and right in table:
            stats = paired(records, left, right, args.metric)
            print(
                f"  {left} vs {right} ({args.metric}): "
                f"{left} only={stats['only_a']}  {right} only={stats['only_b']}  "
                f"both={stats['both']}  neither={stats['neither']}"
            )

    print(
        "\n口径：分子=通过次数，分母=该指标有效次数（无该项检查的任务不计入）；"
        "配对比较；只报方向与差值，不做显著性声明（样本量不足）。\n"
        "     prompt_tok 是主循环输入，comp_tok 是压缩调用自身的开销，两列必须分开看。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
