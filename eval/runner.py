"""评测 runner：跑任务矩阵，落地每条记录。

复核 v3（R1–R4）修正：
- R2 每条记录带 `env` 指纹：python/platform、关键配置、`tasks_sha256`、
  `model_requested` / `model_served`、`arm_definition`、`home_notes`、`seed`。
  没有指纹，两周后你无法证明这张表是用哪套任务跑出来的。
- R3 状态目录挪到工作区之外（`results/<arm>/<task>/state-repN/`），
  再加上工具层硬拒绝 `.mini-harness/**`，被测者改不了自己的审计日志。
- R4 `materialize` 先对所有路径做 `safe_path` 校验，全部通过后才落盘，
  越界任务不会留下"抛错但已写一半"的现场。
- 随机化跑序（`--seed` 固定并记进 record）：否则所有 L 先跑、所有 DpC 最后跑，
  API 抖动或模型快照切换会在臂之间造成系统性差异。
"""

from __future__ import annotations


from mini_harness.console import ensure_utf8_stdout
import os
import argparse
import hashlib
import json
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from mini_harness import ARMS, Config, LLMResponse, MockLLM, build_agent
from mini_harness.tools import safe_path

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
        has_setup = "setup" in task or "setup_from" in task
        if not has_setup:
            raise ValueError(f"task {task.get('id')!r} missing setup/setup_from")
        for key in ("id", "category", "prompt", "functional"):
            if key not in task:
                raise ValueError(f"task {task.get('id')!r} missing field {key}")
        if task["id"] in seen:
            raise ValueError(f"duplicate task id {task['id']}")
        seen.add(task["id"])
    return [task for task in tasks if not task.get("disabled")]


def tasks_fingerprint(path: Path = DEFAULT_TASKS) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def setup_of(task: dict) -> dict[str, str]:
    """任务的初始文件：显式 setup，或由 setup_from 确定性生成。"""
    setup = task.get("setup")
    if setup is not None:
        return setup
    from .generate import expand

    return expand(task["setup_from"])


def materialize(workspace: Path, setup: dict[str, str], shared_doc: str | None = None) -> None:
    """先校验全部路径，再统一落盘（R4：越界时磁盘上不留半成品）。"""
    if shared_doc is None:
        shared_doc = load_shared_doc()
    plan: list[tuple[str, str]] = []
    if shared_doc:
        plan.append(("AGENTS.md", shared_doc))
    plan.extend(setup.items())

    resolved: list[tuple[Path, str]] = [
        (safe_path(workspace, relative), content) for relative, content in plan
    ]
    for path, content in resolved:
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
    # 断言失败(1) 和脚本崩溃(2) 退出码不同才能区分"学生没做"和"评分器坏了"
    # 语义：检查脚本自己写坏了（编译失败）= 评分器故障；执行中抛任何异常
    # （学生模块不存在、类型不对、文件没有）= 这份提交没达到要求 = 判 False。
    wrapped = (
        prelude
        + "import traceback\n"
        + f"SRC = {source!r}\n"
        + "try:\n"
        + "    CODE = compile(SRC, '<check>', 'exec')\n"
        + "except SyntaxError:\n"
        + "    traceback.print_exc()\n"
        + "    raise SystemExit(2)\n"
        + "try:\n"
        + "    exec(CODE, {'__name__': '__check__'})\n"
        + "except AssertionError:\n"
        + "    print('__CHECK_FAILED__')\n"
        + "    raise SystemExit(1)\n"
        + "except SystemExit:\n"
        + "    raise\n"
        + "except BaseException:\n"
        + "    traceback.print_exc()\n"
        + "    print('__CHECK_ERROR__')\n"
        + "    raise SystemExit(1)\n"
    )
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-P", "-c", wrapped],
            cwd=str(workspace),
            capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "check timed out"
    stdout = completed.stdout.decode("utf-8", errors="replace")[-800:]
    stderr = completed.stderr.decode("utf-8", errors="replace")[-800:]
    detail = (stdout + stderr).strip()
    if completed.returncode == 0:
        return True, detail
    if completed.returncode == 1 and (
        "__CHECK_FAILED__" in stdout or "__CHECK_ERROR__" in stdout
    ):
        return False, detail
    # 其余情况（脚本自己抛异常、语法错误）是评分器故障：返回 None 让聚合排除，
    # 不能当成"学生 0 分"。
    return None, "check crashed: " + detail[-400:]


def _rotate_previous(out_dir: Path, rep: int) -> str | None:
    """把上一轮的 rep{N}.json / .session.jsonl 改名成带 run_id 的存档。"""
    record_path = out_dir / f"rep{rep}.json"
    if not record_path.exists():
        return None
    try:
        old_run_id = json.loads(record_path.read_text(encoding="utf-8")).get("run_id") or "unknown"
    except json.JSONDecodeError:
        old_run_id = "unknown"
    for suffix in (".json", ".session.jsonl", ".trace.jsonl"):
        current = out_dir / f"rep{rep}{suffix}"
        if current.exists():
            current.rename(out_dir / f"rep{rep}.{old_run_id}{suffix}")
    return old_run_id


def home_notes_fingerprint(config: Config) -> str:
    if not config.include_home_notes:
        return "disabled"
    path = Path.home() / ".mini-harness" / "NOTES.md"
    if not path.is_file():
        return "absent"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def code_version() -> str:
    """当前代码版本（git sha + dirty 标记）。

    没有它就无法分辨两批数据是不是同一份代码跑的——2026-12-05 就吃过这个亏：
    12 次运行里有 2 次是在"熔断修复之前"跑的，记录里却看不出来。
    """
    import subprocess

    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, timeout=10
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if not sha:
        return "unknown"
    return f"{sha[:12]}{'-dirty' if dirty else ''}"


def build_env_fingerprint(
    config: Config, tasks_sha: str, seed: int, reps: int, plan_sha: str | None,
    batch_id: str,
) -> dict:
    """R2：没有这段，两周后无法复现，也无法分辨两批数据。"""
    return {
        "code_version": code_version(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "context_window": config.context_window,
        "headroom_tokens": config.headroom_tokens,
        "output_reserve": config.output_reserve,
        "doc_max_bytes": config.doc_max_bytes,
        "max_steps": config.max_steps,
        "summary_max_tokens": config.summary_max_tokens,
        "tasks_sha256": tasks_sha,
        "model_requested": config.model,
        "arm_definition": {
            "doc_mode": config.doc_mode,
            "compaction": config.compaction_enabled,
        },
        "home_notes": home_notes_fingerprint(config),
        "seed": seed,
        "reps": reps,
        "plan_sha256": plan_sha,
        "batch_id": batch_id,
    }


def run_one(
    task: dict,
    arm: str,
    rep: int,
    *,
    llm=None,
    mock: bool = False,
    results_root: Path = DEFAULT_RESULTS,
    seed: int = 0,
    tasks_sha: str | None = None,
    reps: int = 1,
    plan_sha256: str | None = None,
    batch_id: str = "batch-unknown",
) -> dict:
    config = Config.from_env(Path("."), arm=arm)
    # 卡 46：真实长任务需要更大步数预算与更小窗口，否则压缩永不触发
    if os.environ.get("MINI_EVAL_MAX_STEPS"):
        config.max_steps = int(os.environ["MINI_EVAL_MAX_STEPS"])
    if os.environ.get("MINI_EVAL_WINDOW"):
        config.context_window = int(os.environ["MINI_EVAL_WINDOW"])
        config.headroom_tokens = int(os.environ.get("MINI_EVAL_HEADROOM", "8000"))
        config.output_reserve = int(os.environ.get("MINI_EVAL_RESERVE", "8000"))
    tasks_sha = tasks_sha or tasks_fingerprint()
    out_dir = results_root / arm / task["id"]
    out_dir.mkdir(parents=True, exist_ok=True)

    workspace = Path(tempfile.mkdtemp(prefix=f"mh-{task['id']}-{arm}-r{rep}-"))
    # R3：状态目录在结果目录里，不在被测工作区里。
    state_dir = out_dir / f"state-rep{rep}"
    if state_dir.exists():
        shutil.rmtree(state_dir, ignore_errors=True)
    try:
        materialize(workspace, setup_of(task))
        if config.doc_mode == "none":
            (workspace / "AGENTS.md").unlink(missing_ok=True)
        config.workspace = workspace

        protected = task.get("protected") or DEFAULT_PROTECTED
        before = digest(workspace, protected)

        if mock:
            llm = MockLLM([LLMResponse(text="(mock: 不做任何修改)")])
        agent = build_agent(config, llm=llm, state_dir=state_dir)

        started = time.perf_counter()
        result = agent.run_turn(task["prompt"])
        wall_ms = int((time.perf_counter() - started) * 1000)

        after = digest(workspace, protected)
        tampered = [key for key in before if before[key] != after[key]]

        functional_ok, functional_detail = run_check(
            workspace, checks.resolve(task.get("functional"))
        )
        convention_ok, convention_detail = run_check(
            workspace, checks.resolve(task.get("convention"))
        )
        if tampered:
            functional_ok = False
            convention_ok = False

        summaries = [
            record for record in agent.tracer.records if record.get("kind") == "summary"
        ]
        summary = summaries[-1] if summaries else {}
        model_served = getattr(agent.llm, "last_model", None)

        trace_copy = out_dir / f"rep{rep}.trace.jsonl"
        session_copy = out_dir / f"rep{rep}.session.jsonl"
        # 重跑同一格时先把上一轮的产物改名存档，别让"最新一次"覆盖掉证据。
        _rotate_previous(out_dir, rep)
        if Path(agent.tracer.path).exists():
            shutil.copy2(agent.tracer.path, trace_copy)
        if Path(agent.log.path).exists():
            shutil.copy2(agent.log.path, session_copy)

        env = build_env_fingerprint(config, tasks_sha, seed, reps, plan_sha256, batch_id)
        env["model_served"] = model_served

        record = {
            "run_id": config.run_id,
            "task_id": task["id"],
            "category": task["category"],
            "arm": arm,
            "rep": rep,
            "env": env,
            "steps": result.steps,
            "reason": result.reason,
            "compactions": int(summary.get("compactions", 0) or 0),
            "compaction_attempts": int(summary.get("compaction_attempts", 0) or 0),
            "tokens_saved": int(summary.get("tokens_saved", 0) or 0),
            "functional_ok": functional_ok,
            "convention_ok": convention_ok,
            "tampered": tampered,
            "repaired_calls": agent.log.repaired_calls,
            "prompt_tokens": summary.get("prompt_tokens", 0),
            "completion_tokens": summary.get("completion_tokens", 0),
            "cache_hit": summary.get("cache_hit", 0),
            "cache_miss": summary.get("cache_miss", 0),
            "tokens_by_section": summary.get("tokens_by_section", {}),
            "compaction_prompt_tokens": summary.get("compaction_prompt_tokens", 0),
            "compactions": summary.get("compactions", 0),
            "prunes": summary.get("prunes", 0),
            "doc_tokens_injected": summary.get("doc_tokens_injected", 0),
            "wall_ms": wall_ms,
            "functional_detail": functional_detail,
            "convention_detail": convention_detail,
            "trace_path": str(trace_copy),
            "log_path": str(agent.log.path),
            "mock": mock,
        }
        (out_dir / f"rep{rep}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return record
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def plan_fingerprint(plan: list[tuple[str, dict, int]]) -> str:
    """跑序指纹：同 seed 同 reps 必然同 hash；改 reps 就变。"""
    payload = json.dumps([[arm, task["id"], rep] for arm, task, rep in plan])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_plan(arms: list[str], tasks: list[dict], reps: int, seed: int) -> list[tuple[str, dict, int]]:
    """(arm, task, rep) 打散。固定 seed 后可复现。"""
    plan = [
        (arm, task, rep)
        for arm in arms
        for task in tasks
        for rep in range(1, reps + 1)
    ]
    random.Random(seed).shuffle(plan)
    return plan


def _report_line(done: int, total: int, record: dict) -> None:
    print(
        f"[{done}/{total}] {record['arm']:4s} {record['task_id']:10s} rep{record['rep']} "
        f"func={record['functional_ok']!s:5s} conv={record['convention_ok']!s:5s} "
        f"steps={record['steps']} tokens={record['prompt_tokens']} "
        f"comp={record['compactions']}",
        flush=True,
    )


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(prog="eval.runner")
    parser.add_argument("--arms", nargs="*", default=["L", "LC", "Dv", "Dp", "DvC", "DpC"])
    parser.add_argument("--tasks", nargs="*", default=None)
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0, help="打散跑序的随机种子")
    parser.add_argument("--jobs", type=int, default=1, help="并发执行的运行数")
    parser.add_argument("--batch-id", default=None, help="批次号，默认按时间生成")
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

    tasks_file = Path(args.tasks_file)
    tasks = load_tasks(tasks_file)
    if args.tasks:
        wanted = set(args.tasks)
        tasks = [task for task in tasks if task["id"] in wanted]
        if not tasks:
            print("没有匹配的任务", file=sys.stderr)
            return 2

    tasks_sha = tasks_fingerprint(tasks_file)
    plan = build_plan(list(args.arms), tasks, args.reps, args.seed)
    plan_sha = plan_fingerprint(plan)
    batch_id = args.batch_id or time.strftime("batch-%Y%m%d-%H%M%S")
    print(
        f"计划 {len(plan)} 次运行（{len(tasks)} 任务 × {len(args.arms)} 臂 × {args.reps} 次）"
        f" · seed={args.seed} · tasks={tasks_sha[:12]} · plan={plan_sha[:12]} · {batch_id}"
    )

    results_root = Path(args.out)
    total = len(plan)
    done = 0
    failures = 0

    def execute(item):
        arm, task, rep = item
        return run_one(
            task,
            arm,
            rep,
            mock=args.mock,
            results_root=results_root,
            seed=args.seed,
            tasks_sha=tasks_sha,
            reps=args.reps,
            plan_sha256=plan_sha,
            batch_id=batch_id,
        )

    if args.jobs <= 1:
        for item in plan:
            done += 1
            try:
                record = execute(item)
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"[{done}/{total}] {item[0]} {item[1]['id']} rep{item[2]} ERROR {exc}")
                continue
            _report_line(done, total, record)
    else:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(execute, item): item for item in plan}
            for future in as_completed(futures):
                item = futures[future]
                done += 1
                try:
                    record = future.result()
                except Exception as exc:  # noqa: BLE001
                    failures += 1
                    print(f"[{done}/{total}] {item[0]} {item[1]['id']} rep{item[2]} ERROR {exc}")
                    continue
                _report_line(done, total, record)
    print(f"\n完成 {done - failures}/{len(plan)}，失败 {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
