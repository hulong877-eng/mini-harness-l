"""报告：三张表 + 口径声明。数字由脚本生成，不手改。

复核 v3 修正：
- R2 发现两个不同 `tasks_sha256` 直接报错退出（除非 --allow-mixed），
  避免"两套任务集的数混在一张表里"。
- 三张表：按臂、按任务配对矩阵、差分（DiD，分 convention 子集与全量）。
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
CONVENTION_GROUP = ("Dv", "Dp", "DvC", "DpC")


def load_records(
    results_root: Path, *, include_mock: bool = False, run_id: str | None = None,
    batch_id: str | None = None,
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
        if batch_id and (record.get("env") or {}).get("batch_id") != batch_id:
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
            "max_steps": sum(1 for item in items if item.get("reason") == "max_steps"),
        }
    return table


def _rate(records: list[dict], arm: str, metric: str, tasks: set[str] | None = None) -> float | None:
    values = [
        bool(record[metric])
        for record in records
        if record["arm"] == arm
        and record.get(metric) is not None
        and (tasks is None or record["task_id"] in tasks)
    ]
    return statistics.fmean(values) if values else None


def did(records: list[dict], tasks: set[str] | None, metric: str = "convention_ok") -> float | None:
    """(DpC − DvC) − (Dp − Dv)：分层在压缩下的净效应。"""
    rates = {arm: _rate(records, arm, metric, tasks) for arm in CONVENTION_GROUP}
    if any(value is None for value in rates.values()):
        return None
    return (rates["DpC"] - rates["DvC"]) - (rates["Dp"] - rates["Dv"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eval.report")
    parser.add_argument("--results", default=str(DEFAULT_RESULTS))
    parser.add_argument("--metric", default="convention_ok")
    parser.add_argument("--include-mock", action="store_true")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--allow-mixed", action="store_true", help="允许混入多套任务集")
    parser.add_argument("--batch-id", default=None)
    args = parser.parse_args(argv)

    records = load_records(
        Path(args.results),
        include_mock=args.include_mock,
        run_id=args.run_id,
        batch_id=args.batch_id,
    )
    if not records:
        print("没有结果记录（mock 记录默认被过滤）", file=sys.stderr)
        return 2

    # R2：任务集指纹必须唯一，否则这张表没有意义。
    fingerprints = {
        (record.get("env") or {}).get("tasks_sha256") for record in records
    }
    if len(fingerprints) > 1 and not args.allow_mixed:
        print(
            f"[report] 混入了 {len(fingerprints)} 套任务集："
            f"{sorted(str(f)[:12] for f in fingerprints)}\n"
            "         这些数据不能放在一张表里。用 --run-id 指定一次实验，"
            "或显式 --allow-mixed。",
            file=sys.stderr,
        )
        return 3

    batches = {(record.get("env") or {}).get("batch_id") for record in records}
    if len(batches) > 1:
        print(
            f"[report] 警告：混入 {len(batches)} 个批次，建议 --batch-id 指定一次运行",
            file=sys.stderr,
        )

    table = summarize(records)

    print("表 1 · 按臂")
    print("arm    runs  tasks  func      conv      tamper  repaired  max_steps  prompt_tok  comp_tok  steps")
    for arm in sorted(table):
        row = table[arm]
        print(
            f"{arm:5s} {row['runs']:5d} {row['tasks']:6d} "
            f"{row['functional']:3d}/{row['functional_n']:<5d} "
            f"{row['convention']:3d}/{row['convention_n']:<5d} "
            f"{row['tampered']:6d} {row['repaired']:9d} {row['max_steps']:10d} "
            f"{row['prompt_tokens']:10.1f} {row['compaction_tokens']:9.1f} {row['steps']:6.1f}"
        )

    print("\n表 2 · 按任务配对矩阵（convention_ok；· 表示无该项检查）")
    task_ids = sorted({record["task_id"] for record in records})
    arms = sorted(table)
    header = "task          " + "  ".join(f"{arm:>5s}" for arm in arms)
    print(header)
    for task_id in task_ids:
        cells = []
        for arm in arms:
            values = [
                record["convention_ok"]
                for record in records
                if record["task_id"] == task_id
                and record["arm"] == arm
                and record.get("convention_ok") is not None
            ]
            if not values:
                cells.append("    ·")
            else:
                cells.append(f"{sum(values)}/{len(values):<3d}")
        print(f"{task_id:13s} " + "  ".join(cells))

    convention_tasks = {
        record["task_id"]
        for record in records
        if record["category"] == "convention"
    }
    print("\n表 3 · 差分（DiD = (DpC − DvC) − (Dp − Dv)）")
    for label, scope in (("convention 子集", convention_tasks), ("全部任务", None)):
        value = did(records, scope, args.metric)
        if value is None:
            print(f"  {label:16s} 缺数据，无法计算")
        else:
            print(f"  {label:16s} {value:+.3f}")
    print(
        f"  配对样本：convention {len(convention_tasks)} 个任务 × "
        f"{max(1, len([r for r in records if r['arm'] == 'L']))} 次"
    )

    print(
        "\n口径：分子=通过次数，分母=该指标有效次数；配对比较；"
        "只报方向与差值，不做显著性声明（样本量不足）。\n"
        "     prompt_tok 是主循环输入，comp_tok 是压缩调用自身开销，两列必须分开看。\n"
        f"     tasks_sha256={sorted(str(f)[:12] for f in fingerprints)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
