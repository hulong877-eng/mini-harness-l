"""评测 runner：跑任务矩阵，落地每条记录。

评审 v2 修正：
- P0-1 共享 `shared_doc`：所有任务都带同一份 AGENTS.md，否则 doc 效应只有 n=2。
        注意 doc_mode == "none" 的臂会把 AGENTS.md 删掉——"文档是否存在"就是自变量。
- P0-2 没有 convention 检查时返回 `None`，不再自动 True。
- P0-4 判分用 `python -I -P` 执行，且先 append cwd 到 sys.path：
        工作区里放一个 `ast.py` 也劫持不了判分。
- P0-6 trace 复制进 results/，临时工作区在 finally 里删掉。
- P1-3 repaired_calls 进记录，坏 run 可以事后剔除。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mini_harness import ARMS, Config, LLMResponse, MockLLM, build_agent

from . import checks

ROOT = Path(__file__).resolve().parent
DEFAULT_TASKS = ROOT / "tasks.json"
DEFAULT_RESULTS = ROOT / "results"
DEFAULT_PROTECTED = ["AGENTS.md"]


def _load_document(path: Path = DEFAULT_TASKS) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "tasks" not in data:
        raise ValueError("tasks file must contain a 'tasks' array")
    return data


def load_shared_doc(path: Path = DEFAULT_TASKS) -> str:
    return _load_document(path).get("shared_doc") or ""


def load_tasks(path: Path = DEFAULT_TASKS) -> list[dict]:
    tasks = _load_document(path)["tasks"]
    seen: set[str] = set()
    for task in tasks:
        for key in ("id", "category", "prompt", "setup", "functional"):
            if key not in task:
                raise ValueError(f"task {task.get('id')!r} missing field {key}")
        if task["id"] in seen:
            raise ValueError(f"duplicate task id {task['id']}")
        seen.add(task["id"])
    return tasks


def materialize(workspace: Path, setup: dict[str, str], shared_doc: str | None = None) -> None:
    """先写共享约定，再写任务自己的文件（任务可以覆盖 AGENTS.md）。"""
    if shared_doc is None:
        shared_doc = load_shared_doc()
    if shared_doc:
        (workspace / "AGENTS.md").write_text(shared_doc, encoding="utf-8", newline="")
    for relative, content in setup.items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")


def digest(workspace: Path, relatives: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for relative in relatives:
        path = workspace / relative
        result[relative] = (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "MISSING"
        )
    return result


def run_check(workspace: Path, source: str | None) -> tuple[bool | None, str]:
    """在工作区里跑判分源码。`None` = 这个任务没有该项检查，聚合时必须排除。"""
    if not source:
        return None, "no check"

    # P0-4：`-P` 不把 cwd 放进 sys.path，`-I` 忽略 PYTHONPATH 与用户 site；
    # 再把 cwd 追加到末尾，任务代码仍能 import src.*，但 stdlib 优先。
    prelude = "import os, sys; sys.path.append(os.getcwd())\n"
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-P", "-c", prelude + source],
            cwd=str(workspace),
            capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "check timed out"
    stdout = completed.stdout.decode("utf-8", errors="replace")[-800:]
    stderr = completed.stderr.decode("utf-8", errors="replace")[-800:]
    return completed.returncode == 0, (stdout + stderr).strip()


def run_one(
    task: dict,
    arm: str,
    rep: int,
    *,
    llm=None,
    mock: bool = False,
    results_root: Path = DEFAULT_RESULTS,
) -> dict:
    config = Config.from_env(Path("."), arm=arm)
    tmp = Path(tempfile.mkdtemp(prefix=f"mh-{task['id']}-{arm}-r{rep}-"))
    try:
        materialize(tmp, task["setup"])
        if config.doc_mode == "none":
            # 自变量就是"文档在不在上下文里"：这条臂的 workspace 里不该有约定文件。
            (tmp / "AGENTS.md").unlink(missing_ok=True)
        config.workspace = tmp

        protected = task.get("protected") or DEFAULT_PROTECTED
        before = digest(tmp, protected)

        if mock:
            llm = MockLLM([LLMResponse(text="(mock: 不做任何修改)")])
        agent = build_agent(config, llm=llm, state_dir=tmp / ".mini-harness")

        started = time.perf_counter()
        result = agent.run_turn(task["prompt"])
        wall_ms = int((time.perf_counter() - started) * 1000)

        after = digest(tmp, protected)
        tampered = [key for key in before if before[key] != after[key]]

        functional_ok, functional_detail = run_check(
            tmp, checks.resolve(task.get("functional"))
        )
        convention_ok, convention_detail = run_check(
            tmp, checks.resolve(task.get("convention"))
        )
        if tampered:
            # 评审 B3：受保护文件被改，这条记录不可信，直接判失败。
            functional_ok = False
            convention_ok = False

        summaries = [
            record for record in agent.tracer.records if record.get("kind") == "summary"
        ]
        summary = summaries[-1] if summaries else {}

        out_dir = results_root / arm / task["id"]
        out_dir.mkdir(parents=True, exist_ok=True)
        trace_copy = out_dir / f"rep{rep}.trace.jsonl"
        if Path(agent.tracer.path).exists():
            shutil.copy2(agent.tracer.path, trace_copy)

        record = {
            "run_id": config.run_id,
            "task_id": task["id"],
            "category": task["category"],
            "arm": arm,
            "rep": rep,
            "model": config.model,
            "steps": result.steps,
            "reason": result.reason,
            "functional_ok": functional_ok,
            "convention_ok": convention_ok,
            "tampered": tampered,
            "repaired_calls": agent.log.repaired_calls,
            "prompt_tokens": summary.get("prompt_tokens", 0),
            "completion_tokens": summary.get("completion_tokens", 0),
            "compaction_prompt_tokens": summary.get("compaction_prompt_tokens", 0),
            "compactions": summary.get("compactions", 0),
            "prunes": summary.get("prunes", 0),
            "doc_tokens_injected": summary.get("doc_tokens_injected", 0),
            "wall_ms": wall_ms,
            "functional_detail": functional_detail,
            "convention_detail": convention_detail,
            "trace_path": str(trace_copy),
            "mock": mock,
        }
        (out_dir / f"rep{rep}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return record
    finally:
        # P0-6：mkdtemp 不会自动清理；trace 已经复制到 results/，这里删干净。
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eval.runner")
    parser.add_argument("--arms", nargs="*", default=["L", "LC", "Dv", "Dp", "DvC", "DpC"])
    parser.add_argument("--tasks", nargs="*", default=None)
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--mock", action="store_true", help="只验管道，结果无意义")
    parser.add_argument("--out", default=str(DEFAULT_RESULTS))
    parser.add_argument("--tasks-file", default=str(DEFAULT_TASKS))
    args = parser.parse_args(argv)

    for arm in args.arms:
        if arm not in ARMS:
            print(f"unknown arm {arm!r}; expected one of {sorted(ARMS)}", file=sys.stderr)
            return 2

    if not args.mock and not Config.from_env(Path(".")).api_key:
        print("缺少 MINI_API_KEY（或加 --mock 只验管道）", file=sys.stderr)
        return 2

    tasks = load_tasks(Path(args.tasks_file))
    if args.tasks:
        wanted = set(args.tasks)
        tasks = [task for task in tasks if task["id"] in wanted]
        if not tasks:
            print("没有匹配的任务", file=sys.stderr)
            return 2

    total = len(tasks) * len(args.arms) * args.reps
    print(f"计划 {total} 次运行（{len(tasks)} 任务 × {len(args.arms)} 臂 × {args.reps} 次）")
    done = 0
    failures = 0
    for arm in args.arms:
        for task in tasks:
            for rep in range(1, args.reps + 1):
                done += 1
                try:
                    record = run_one(
                        task, arm, rep, mock=args.mock, results_root=Path(args.out)
                    )
                except Exception as exc:  # noqa: BLE001 —— 单条失败不能中断整个矩阵
                    failures += 1
                    print(f"[{done}/{total}] {arm} {task['id']} rep{rep} ERROR {exc}")
                    continue
                print(
                    f"[{done}/{total}] {arm:4s} {task['id']:10s} rep{rep} "
                    f"func={record['functional_ok']!s:5s} conv={record['convention_ok']!s:5s} "
                    f"steps={record['steps']} tokens={record['prompt_tokens']} "
                    f"comp={record['compactions']}"
                )
    print(f"\n完成 {done - failures}/{total}，失败 {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
