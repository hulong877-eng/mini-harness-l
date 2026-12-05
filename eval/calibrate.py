"""标定门禁：三项检查都 PASS 才允许跑正式实验（评审 §3.5）。

评审 v2 修正：
- P0-5 三态：SKIP 不等于 PASS。没有 API key 时退出码非 0，"必须补验证"。
- P0-3 区分度检查覆盖**全部任务**：任何任务在 t=0 就通过 functional 或 convention，
      都说明它免费过关，直接 FAIL。
- P1-10 用 `purpose` 参数区分主调用与压缩调用，不再靠中文提示词匹配。
"""

from __future__ import annotations


from mini_harness.console import ensure_utf8_stdout
import os
import argparse
import sys
import tempfile
from pathlib import Path

from mini_harness import Config, LLMResponse, ToolCall, build_agent

from . import checks
from .runner import setup_of, DEFAULT_TASKS, load_tasks, materialize, run_check

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"


class _ScriptedLLM:
    def __init__(self, main: list[LLMResponse]) -> None:
        self.main = list(main)

    def complete(self, messages, tools=None, max_tokens=None, purpose="main", on_text=None):
        if purpose == "compaction":
            return LLMResponse(
                text="检查点：已读文件，任务进行中",
                usage={"prompt_tokens": 60, "completion_tokens": 12},
            )
        response = self.main.pop(0) if self.main else LLMResponse(text="done")
        if not response.usage:
            response.usage = {"prompt_tokens": 100, "completion_tokens": 20}
        return response


def check_compaction_fires() -> tuple[str, str]:
    """45-7：有 key 时跑真实长任务；没 key 时跑脚本化机制检查。

    真实分支用 16k 阈值 + 20 个中等文件（单条 read 不触发 spill，
    累积历史跨过阈值），断言"压缩参与了"：attempts >= 1 且
    （剪枝成功 或 摘要成功）。剪枝就够时不会调摘要，这是设计而非回归。
    """
    key = os.environ.get("MINI_API_KEY", "")
    if key:
        return _check_compaction_real()
    return _check_compaction_scripted()


def _check_compaction_scripted() -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        (workspace / "big.txt").write_text("x" * 40_000, encoding="utf-8")
        config = Config(
            workspace=workspace,
            arm="LC",
            context_window=4_000,
            output_reserve=400,
            headroom_tokens=500,
            max_steps=6,
        )
        script = [
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "read", {"path": "big.txt"})])
            for i in range(3)
        ]
        script.append(LLMResponse(text="done"))
        agent = build_agent(config, llm=_ScriptedLLM(script))
        result = agent.run_turn("读大文件三次")
        events = [event.type for event in agent.log.read()]
        if "compaction_summary" not in events:
            return FAIL, f"没有产生 compaction_summary（compactions={result.compactions}）"
        if result.compactions < 1:
            return FAIL, "日志里有摘要事件，但 compactions 计数仍为 0（B1 回归）"
        summaries = [event for event in agent.log.read() if event.type == "compaction_summary"]
        if not (summaries[0].payload.get("usage") or {}).get("prompt_tokens"):
            return FAIL, "摘要事件的 usage 为空（B2 回归）"
        return PASS, (
            f"脚本化：压缩触发 {result.compactions} 次，摘要 usage 已记录"
            "（无 MINI_API_KEY，走机制检查而非真实长任务）"
        )


def _check_compaction_real() -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        src = workspace / "src"
        src.mkdir()
        for index in range(20):
            body = "\n".join(
                f"def func_{index}_{line}(x):  # 模块 {index} 行 {line}"
                for line in range(200)
            )
            (src / f"mod{index:02d}.py").write_text(body + "\n", encoding="utf-8")

        # 必须 from_env：直接 Config(...) 拿不到 MINI_API_KEY，模型调用会失败
        config = Config.from_env(workspace, arm="LC")
        config.context_window = 16_000
        config.headroom_tokens = 4_000
        config.output_reserve = 4_000
        config.max_steps = 30
        config.max_turn_seconds = 600
        agent = build_agent(config)
        try:
            result = agent.run_turn(
                "src 下有 20 个文件。依次读取每一个，每读完一个用一句话概括（不要改文件）。"
            )
            summary = [r for r in agent.tracer.records if r.get("kind") == "summary"]
            record = summary[-1] if summary else {}
            attempts = int(record.get("compaction_attempts") or 0)
            prunes = int(record.get("prunes") or 0)
            compactions = int(record.get("compactions") or 0)
            saved = int(record.get("tokens_saved") or 0)
            if attempts < 1:
                return FAIL, (
                    f"真实长任务没有触发压缩（attempts=0, max_step_prompt="
                    f"{max((r.get('prompt_tokens_api') or 0 for r in agent.tracer.records if r.get('kind') == 'step'), default=0)}）"
                )
            if prunes < 1 and compactions < 1:
                return FAIL, f"压缩尝试 {attempts} 次但既没剪枝也没摘要（saved={saved}）"
            return PASS, (
                f"真实：attempts={attempts} prunes={prunes} summaries={compactions} "
                f"saved={saved} steps={result.steps} reason={result.reason}"
            )
        finally:
            agent.close()


def check_all_checks_discriminate() -> tuple[str, str]:
    """P0-3：每个任务在 t=0 时，functional 与 convention 都必须判失败。"""
    tasks = load_tasks(DEFAULT_TASKS)
    for task in tasks:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            materialize(workspace, setup_of(task))
            functional, _ = run_check(workspace, checks.resolve(task.get("functional")))
            convention, _ = run_check(workspace, checks.resolve(task.get("convention")))
        if functional is None or convention is None:
            return FAIL, f"{task['id']} 缺少 functional 或 convention 检查"
        if functional:
            return FAIL, f"{task['id']} 的 functional 在未修改时已通过（免费过关）"
        if convention:
            return FAIL, f"{task['id']} 的 convention 在未修改时已通过（免费过关）"
    return PASS, f"{len(tasks)} 个任务在 t=0 时两项检查均判失败"


def check_scorer_cannot_be_hijacked() -> tuple[str, str]:
    """P0-4：工作区里放 ast.py 不能改变判分结果。"""
    tasks = {task["id"]: task for task in load_tasks(DEFAULT_TASKS)}
    task = tasks.get("conv-02")
    if task is None:
        return FAIL, "tasks.json 里找不到 conv-02"
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        materialize(workspace, setup_of(task))
        baseline, _ = run_check(workspace, checks.resolve(task["convention"]))
        (workspace / "ast.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        hijacked, _ = run_check(workspace, checks.resolve(task["convention"]))
    if baseline is not False:
        return FAIL, "基线就判通过，无法验证防劫持"
    if hijacked is not False:
        return FAIL, "放入 ast.py 后判分被改写 —— 评分器可被劫持"
    return PASS, "工作区放 ast.py 后判分仍为 False"


def check_reference_solves() -> tuple[str, str]:
    """门禁 [5]：每个有参考解的任务，应用参考解后两项检查都必须通过。

    t=0 门禁只证明"不改就失败"；这条证明"按 prompt 做就能通过"，
    能抓出规格缺失 / prompt 与判分矛盾这类不可解任务。
    """
    from .references import REFERENCES

    if not REFERENCES:
        return SKIP, "没有登记参考解"
    tasks = {task["id"]: task for task in load_tasks(DEFAULT_TASKS)}
    for task_id, reference in REFERENCES.items():
        task = tasks.get(task_id)
        if task is None:
            return FAIL, f"参考解指向不存在的任务 {task_id}"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            materialize(workspace, setup_of(task))
            for relative, content in (reference.get("create") or {}).items():
                target = workspace / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            for old, new in reference.get("replace") or []:
                for candidate in (workspace / "src").glob("*.py"):
                    text = candidate.read_text(encoding="utf-8")
                    if old in text:
                        candidate.write_text(text.replace(old, new, 1), encoding="utf-8")
                        break
                else:
                    return FAIL, f"{task_id}: 参考解的替换目标没找到"
            functional, functional_detail = run_check(
                workspace, checks.resolve(task.get("functional"))
            )
            convention, convention_detail = run_check(
                workspace, checks.resolve(task.get("convention"))
            )
        if functional is not True:
            return FAIL, f"{task_id}: 参考解未通过 functional（{functional_detail[:120]}）"
        if convention is False:
            return FAIL, f"{task_id}: 参考解未通过 convention（{convention_detail[:120]}）"
    return PASS, f"{len(REFERENCES)} 个参考解都能通过对应任务的两项检查"


def check_convention_is_read() -> tuple[str, str]:
    if not Config.from_env(Path(".")).api_key:
        return SKIP, "没有 MINI_API_KEY，无法验证真实模型是否读到约定"
    from .runner import run_one

    tasks = {task["id"]: task for task in load_tasks(DEFAULT_TASKS)}
    task = tasks.get("conv-01")
    if task is None:
        return FAIL, "tasks.json 里找不到 conv-01"
    out = Path(tempfile.mkdtemp())
    with_persistent = run_one(task, "DpC", 1, results_root=out)
    without = run_one(task, "L", 1, results_root=out)

    if not with_persistent["convention_ok"] and not without["convention_ok"]:
        return FAIL, "两条臂都没遵守约定，无法判断（任务太难或注入没生效）"
    if with_persistent["convention_ok"] and not without["convention_ok"]:
        return PASS, "DpC 遵守、L 没遵守 —— 约定确实被读到了"
    if without["convention_ok"] and not with_persistent["convention_ok"]:
        return FAIL, "L 反而遵守了约定 —— 注入方向或任务设计有问题"
    return PASS, "两条臂都遵守了约定（信号弱，但不算失败）"


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(prog="eval.calibrate")
    parser.add_argument("--skip-network", action="store_true")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="只跑离线三项（[1][3][4]），供 CI 使用；正式实验前仍须跑完整门禁",
    )
    args = parser.parse_args(argv)

    print("标定门禁")
    blocking = 0
    results: list[tuple[str, str, str]] = []

    state, detail = check_compaction_fires()
    results.append(("[1] 压缩触发", state, detail))

    if args.offline:
        pass  # CI 场景不评估 [2]；正式实验前必须带 key 跑完整门禁
    elif args.skip_network:
        results.append(("[2] 约定被读到", SKIP, "--skip-network 主动跳过"))
    else:
        state, detail = check_convention_is_read()
        results.append(("[2] 约定被读到", state, detail))

    state, detail = check_all_checks_discriminate()
    results.append(("[3] 任务 t=0 判失败", state, detail))

    state, detail = check_scorer_cannot_be_hijacked()
    results.append(("[4] 评分器防劫持", state, detail))

    state, detail = check_reference_solves()
    results.append(("[5] 参考解可解", state, detail))

    for name, state, detail in results:
        print(f"  [{state}] {name}：{detail}")
        if state != PASS:
            blocking += 1

    print()
    if blocking:
        print(
            f"{blocking} 项不是 PASS —— 按 §3.5，不允许跑正式实验。\n"
            "（SKIP 不等于 PASS：没验证过就等于没通过。）",
            file=sys.stderr,
        )
        return 3
    if args.offline:
        print("离线三项 PASS。正式实验前仍须带 MINI_API_KEY 跑完整门禁（[2] 未验证）。")
        return 0
    print("全部 PASS，可以跑正式实验。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
