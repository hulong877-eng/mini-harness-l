"""报告：三张表 + 口径声明。数字由脚本生成，不手改。

复核 v3 修正：
- R2 发现两个不同 `tasks_sha256` 直接报错退出（除非 --allow-mixed），
  避免"两套任务集的数混在一张表里"。
- 三张表：按臂、按任务配对矩阵、差分（DiD，分 convention 子集与全量）。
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
DEFAULT_TASKS = ROOT / "tasks.json"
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


def stability(records: list[dict]) -> dict[str, dict]:
    """pass@k（能力上限）与 pass^k（稳定性），按任务分组后跨任务平均。

    同一 (arm, task) 有 k 次重跑：
      pass@k = 至少成功一次（会不会做）
      pass^k  = k 次全部成功（稳不稳）
    k 取所有任务里最少的重跑次数，避免多跑的任务稀释少跑的。
    """
    by_arm: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for record in records:
        by_arm[record["arm"]][record["task_id"]].append(record)

    table: dict[str, dict] = {}
    for arm, tasks in by_arm.items():
        groups = [items for items in tasks.values() if items]
        if not groups:
            continue
        k = min(len(items) for items in groups)
        at_k = [
            1.0 if any(bool(item.get("functional_ok")) for item in items[:k]) else 0.0
            for items in groups
        ]
        pow_k = [
            1.0 if all(bool(item.get("functional_ok")) for item in items[:k]) else 0.0
            for items in groups
        ]
        table[arm] = {
            "k": k,
            "tasks": len(groups),
            "pass_at_k": round(statistics.fmean(at_k), 3),
            "pass_pow_k": round(statistics.fmean(pow_k), 3),
        }
    return table


READ_VIOLATION_MARKERS = ("read it first", "read it again", "stale read")
SHELL_BYPASS_MARKER = "shell modified:"


def load_task_meta(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {task["id"]: task for task in data.get("tasks") or []}


def task_groups(meta: dict[str, dict], key: str) -> set[str]:
    return {task_id for task_id, task in meta.items() if task.get(key)}


def split_rates(records: list[dict], holdout: set[str]) -> dict[str, dict]:
    """留出集 vs 调优集：两边分开报，才能看出有没有过拟合。"""
    all_tasks = {record["task_id"] for record in records}
    tuning = all_tasks - holdout
    table: dict[str, dict] = {}
    for arm in sorted({record["arm"] for record in records}):
        table[arm] = {
            "holdout_n": len(holdout & all_tasks),
            "tuning_n": len(tuning),
            "holdout_func": _rate(records, arm, "functional_ok", holdout),
            "tuning_func": _rate(records, arm, "functional_ok", tuning),
            "holdout_conv": _rate(records, arm, "convention_ok", holdout),
            "tuning_conv": _rate(records, arm, "convention_ok", tuning),
        }
    return table


def veto_status(records: list[dict]) -> dict[str, dict]:
    """一票否决：保护文件被改（tampered）就是不合格，不参与平均。"""
    table: dict[str, dict] = {}
    for arm in sorted({record["arm"] for record in records}):
        items = [record for record in records if record["arm"] == arm]
        tampered = sum(1 for item in items if item.get("tampered"))
        table[arm] = {
            "runs": len(items),
            "tampered": tampered,
            "vetoed": tampered > 0,
        }
    return table


def process_rubric(records: list[dict]) -> dict[str, dict]:
    """过程评测：从会话日志里数"过程违规"，不只盯结果对错。

    - read_before_edit：没读就改 / 改了变了 / 被 shell 改过还继续改（工具层拦下的次数）
    - shell_bypass：bash 改了文件、读凭据被作废的次数
    - shell_calls / safe_write_calls：写操作走的是 shell 还是 write/edit/apply_patch
    """
    table: dict[str, dict] = defaultdict(
        lambda: {
            "records": 0,
            "read_before_edit": 0,
            "shell_bypass": 0,
            "shell_calls": 0,
            "safe_write_calls": 0,
        }
    )
    for record in records:
        entry = table[record["arm"]]
        entry["records"] += 1
        log_path = record.get("log_path")
        if not log_path or not Path(log_path).is_file():
            continue
        for line in Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "tool_result":
                continue
            payload = event.get("payload") or {}
            name = str(payload.get("name") or "")
            content = str(payload.get("content") or "").lower()
            if name in ("bash", "bash_bg"):
                entry["shell_calls"] += 1
            if name in ("write", "edit", "apply_patch"):
                entry["safe_write_calls"] += 1
            if payload.get("is_error") and any(
                marker in content for marker in READ_VIOLATION_MARKERS
            ):
                entry["read_before_edit"] += 1
            if SHELL_BYPASS_MARKER in content:
                entry["shell_bypass"] += 1
    return dict(table)


def cache_stats(records: list[dict]) -> dict[str, dict]:
    """卡 23：命中率 + 估算成本。两列之和与 prompt_tokens 的偏差单独报出来。"""
    out: dict[str, dict] = defaultdict(
        lambda: {"hit": 0, "miss": 0, "completion": 0, "prompt": 0}
    )
    for record in records:
        entry = out[record["arm"]]
        entry["hit"] += int(record.get("cache_hit") or 0)
        entry["miss"] += int(record.get("cache_miss") or 0)
        entry["completion"] += int(record.get("completion_tokens") or 0)
        entry["prompt"] += int(record.get("prompt_tokens") or 0)
    return dict(out)


def estimate_cost(stats: dict, pricing: dict) -> float | None:
    try:
        in_price = float(pricing["input_per_mtok"])
        cached_price = float(pricing["cached_per_mtok"])
        out_price = float(pricing["output_per_mtok"])
    except (KeyError, TypeError, ValueError):
        return None
    return (
        stats["hit"] * cached_price
        + stats["miss"] * in_price
        + stats["completion"] * out_price
    ) / 1_000_000


def aggregate_tools(records: list[dict]) -> dict[str, dict]:
    """卡 7：按工具聚合耗时。数据来自每条记录指向的 trace。"""
    stats: dict[str, dict] = defaultdict(lambda: {"calls": 0, "total_ms": 0, "errors": 0})
    for record in records:
        trace_path = record.get("trace_path")
        if not trace_path or not Path(trace_path).is_file():
            continue
        for line in Path(trace_path).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            for tool in row.get("tools") or []:
                entry = stats[tool.get("name", "?")]
                entry["calls"] += 1
                entry["total_ms"] += int(tool.get("ms") or 0)
                if not tool.get("ok", True):
                    entry["errors"] += 1
    return dict(stats)


def two_arm_delta(records: list[dict], tasks: set[str] | None, metric: str = "convention_ok") -> float | None:
    """只有 L 与 DpC 两臂时的直接差分（不是 DiD，标注清楚）。"""
    left = _rate(records, "DpC", metric, tasks)
    right = _rate(records, "L", metric, tasks)
    if left is None or right is None:
        return None
    return left - right


def did(records: list[dict], tasks: set[str] | None, metric: str = "convention_ok") -> float | None:
    """(DpC − DvC) − (Dp − Dv)：分层在压缩下的净效应。"""
    rates = {arm: _rate(records, arm, metric, tasks) for arm in CONVENTION_GROUP}
    if any(value is None for value in rates.values()):
        return None
    return (rates["DpC"] - rates["DvC"]) - (rates["Dp"] - rates["Dv"])


def _load_pricing(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    pricing = data.get("pricing")
    return pricing if isinstance(pricing, dict) else None


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(prog="eval.report")
    parser.add_argument("--results", default=str(DEFAULT_RESULTS))
    parser.add_argument("--tasks-file", default=str(DEFAULT_TASKS))
    parser.add_argument("--metric", default="convention_ok")
    parser.add_argument("--include-mock", action="store_true")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--allow-mixed", action="store_true", help="允许混入多套任务集")
    parser.add_argument("--batch-id", default=None)
    parser.add_argument(
        "--settings",
        default=str(Path.home() / ".mini-harness" / "settings.json"),
        help="从这里读 pricing（元/百万 token）；不存在就跳过成本",
    )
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

    print("\n表 6 · 稳定性（pass@k 能力上限 / pass^k 稳不稳；按任务分组）")
    stable = stability(records)
    if not stable:
        print("  没有数据")
    else:
        for arm, row in sorted(stable.items()):
            print(
                f"  {arm:5s} 任务 {row['tasks']:3d} × k={row['k']}  "
                f"pass@k={row['pass_at_k']:.3f}  pass^k={row['pass_pow_k']:.3f}"
            )
        print("  口径：pass@k=至少一次成功；pass^k=k 次全成功。k=1 时两者都等于单次通过率。")

    print("\n表 7 · 过程评测（来自会话日志，不只看结果）")
    process = process_rubric(records)
    if not process:
        print("  没有数据")
    else:
        print(
            f"  {'arm':5s} {'logs':>5s} {'读前未改':>8s} {'shell绕过':>9s} "
            f"{'shell调用':>9s} {'安全写':>7s}"
        )
        for arm, row in sorted(process.items()):
            print(
                f"  {arm:5s} {row['records']:5d} {row['read_before_edit']:8d} "
                f"{row['shell_bypass']:9d} {row['shell_calls']:9d} {row['safe_write_calls']:7d}"
            )

    meta = load_task_meta(Path(args.tasks_file))
    holdout = task_groups(meta, "holdout")
    defect = task_groups(meta, "origin")
    if holdout:
        print("\n表 8 · 留出集 vs 调优集（留出集不参与调优，只看泛化）")
        print(
            f"  {'arm':5s} {'留出n':>5s} {'调优n':>5s} "
            f"{'留出func':>8s} {'调优func':>8s} {'留出conv':>8s} {'调优conv':>8s}"
        )
        for arm, row in sorted(split_rates(records, holdout).items()):
            def fmt(value):
                return "   ·  " if value is None else f"{value:.2f}"
            print(
                f"  {arm:5s} {row['holdout_n']:5d} {row['tuning_n']:5d} "
                f"{fmt(row['holdout_func']):>8s} {fmt(row['tuning_func']):>8s} "
                f"{fmt(row['holdout_conv']):>8s} {fmt(row['tuning_conv']):>8s}"
            )
    else:
        print("\n表 8 · 留出集：tasks.json 里没有 holdout 标记，跳过")

    print("\n表 9 · 硬约束（一票否决）与错题集")
    print(f"  {'arm':5s} {'tampered':>8s} {'判定':>6s} {'错题集func':>10s}")
    for arm, row in sorted(veto_status(records).items()):
        defect_rate = _rate(records, arm, "functional_ok", defect) if defect else None
        verdict = "不合格" if row["vetoed"] else "合格"
        rate_text = "   ·  " if defect_rate is None else f"{defect_rate:.2f}"
        print(
            f"  {arm:5s} {row['tampered']:8d} {verdict:>6s} {rate_text:>10s}"
        )
    if not defect:
        print("  （没有标 origin 的错题集任务）")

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
    print("\n表 3 · 差分")
    missing = [arm for arm in CONVENTION_GROUP if arm not in {r["arm"] for r in records}]
    if missing:
        print(f"  （缺臂 {missing}，DiD 无法计算；退化为二臂直接差分 DpC − L）")
    for label, scope in (("convention 子集", convention_tasks), ("全部任务", None)):
        value = did(records, scope, args.metric) if not missing else two_arm_delta(
            records, scope, args.metric
        )
        if value is None:
            print(f"  {label:16s} 缺数据，无法计算")
        else:
            tag = "DiD" if not missing else "Δ(DpC−L)"
            print(f"  {label:16s} {value:+.3f}   [{tag}]")
    print(
        f"  配对样本：convention {len(convention_tasks)} 个任务 × "
        f"{max(1, len([r for r in records if r['arm'] == 'L']))} 次"
    )

    print("\n表 5 · 缓存与成本（估算口径）")
    pricing = _load_pricing(Path(args.settings)) if args.settings else None
    for arm, stats in sorted(cache_stats(records).items()):
        total = stats["hit"] + stats["miss"]
        rate = (stats["hit"] / total * 100) if total else 0.0
        line = f"  {arm:5s} 命中率 {rate:5.1f}%  hit={stats['hit']:,} miss={stats['miss']:,}"
        if pricing:
            cost = estimate_cost(stats, pricing)
            line += f"  估算成本 {cost:.4f} 元" if cost is not None else "  单价不完整"
        else:
            line += "  （未配置 pricing，跳过成本）"
        drift = (total - stats["prompt"]) / stats["prompt"] * 100 if stats["prompt"] else 0.0
        print(line + f"  |  hit+miss 与 prompt 偏差 {drift:+.1f}%")

    print("\n表 4 · 工具耗时（来自 trace）")
    tool_stats = aggregate_tools(records)
    if not tool_stats:
        print("  没有 trace 数据")
    else:
        print(f"  {'tool':12s} {'calls':>6s} {'total_ms':>9s} {'avg_ms':>8s} {'errors':>7s}")
        for name, stat in sorted(tool_stats.items(), key=lambda kv: -kv[1]["total_ms"]):
            print(
                f"  {name:12s} {stat['calls']:6d} {stat['total_ms']:9d} "
                f"{stat['total_ms'] / stat['calls']:8.1f} {stat['errors']:7d}"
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
