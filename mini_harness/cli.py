"""命令行入口。

用法：
    python -m mini_harness chat                 # 交互模式
    python -m mini_harness run "把 a.py 里的 1 改成 2"
    python -m mini_harness note "测试命令是 make test-fast"
    python -m mini_harness smoke                # 离线自检（有断言，失败返回 1）

环境变量：MINI_API_KEY / MINI_API_BASE / MINI_MODEL / MINI_ARM
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from . import ARMS, Config, LLMResponse, MockLLM, ToolCall, build_agent
from .approval import CLIAnswerer
from .runtime import LLMError


def _print_turn(result) -> None:
    print(f"\n[{result.reason}] steps={result.steps} compactions={result.compactions}")
    if result.final_text:
        print(result.final_text)


def _smoke_script() -> list[LLMResponse]:
    """覆盖成功、工具失败、未知工具三条路径——否则不叫自检，只叫演示（评审 B12）。"""
    return [
        LLMResponse(
            text="",
            tool_calls=[ToolCall("c1", "read", {"path": "AGENTS.md", "limit": 5})],
        ),
        LLMResponse(
            text="",
            tool_calls=[
                ToolCall("c2", "bash", {"command": "exit 1"}),
                ToolCall("c3", "nope", {}),
            ],
        ),
        LLMResponse(text="读到了约定文件；另外两次调用按预期失败了。", tool_calls=[]),
    ]


def _run_smoke(agent) -> int:
    result = agent.run_turn("看一下 AGENTS.md 的开头，再随便跑两个会失败的东西")
    events = agent.log.read()
    checks = [
        ("至少一条工具调用成功", any(
            event.type == "tool_result" and not event.payload["is_error"] for event in events
        )),
        ("至少一条工具调用失败（错误路径可达）", any(
            event.type == "tool_result" and event.payload["is_error"] for event in events
        )),
        ("未知工具被转成 is_error", any(
            event.type == "tool_result" and "unknown tool" in event.payload["content"]
            for event in events
        )),
        ("history 非空且配对完整", bool(agent.log.derive_messages())),
        ("没有残留的压缩锁", not agent.compactor.orphan_starts()),
        ("本轮以 completed 收尾", result.reason == "completed"),
    ]
    print()
    failed = 0
    for name, passed in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
        if not passed:
            failed += 1
    print(f"\n日志：{agent.log.path}")
    print(f"trace：{agent.tracer.path}")
    if failed:
        print(f"\n自检失败：{failed} 项未通过", file=sys.stderr)
        return 1
    print("\n自检通过：6/6")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mini_harness", description="mini-harness CLI")
    parser.add_argument("--workspace", default=".", help="agent 的工作目录（默认当前目录）")
    parser.add_argument("--arm", default=None, choices=sorted(ARMS))
    parser.add_argument("--mock", action="store_true", help="用离线脚本代替真实模型")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("chat", help="交互模式")
    run_parser = sub.add_parser("run", help="跑一轮就退出")
    run_parser.add_argument("prompt")
    note_parser = sub.add_parser("note", help="把一句话写进 AGENTS.md 约定")
    note_parser.add_argument("text")
    sub.add_parser("smoke", help="离线自检（带断言）")

    args = parser.parse_args(argv)

    if args.command == "smoke":
        # P1-9：自检必须用一次性工作区；examples/ 只当只读 fixture，
        # 否则它的 session.jsonl 会随"这台机器跑过几次 smoke"而漂移。
        with tempfile.TemporaryDirectory(prefix="mh-smoke-") as tmp:
            smoke_workspace = Path(tmp)
            (smoke_workspace / "AGENTS.md").write_text(
                "# 项目约定\n- 测试命令是 make test-fast\n", encoding="utf-8", newline=""
            )
            smoke_config = Config.from_env(smoke_workspace, arm=args.arm or "DpC")
            smoke_agent = build_agent(
                smoke_config,
                llm=MockLLM(_smoke_script()),
                state_dir=smoke_workspace / ".mini-harness",
            )
            return _run_smoke(smoke_agent)

    workspace = Path(args.workspace).resolve()
    config = Config.from_env(workspace, arm=args.arm)

    offline = args.mock
    llm = MockLLM(_smoke_script()) if offline else None

    if not config.api_key and not offline:
        print("缺少 MINI_API_KEY（或用 --mock 离线运行）", file=sys.stderr)
        return 2

    agent = build_agent(
        config,
        llm=llm,
        answerer=CLIAnswerer() if not offline else None,
    )

    if args.command == "note":
        agent.memory.doc.append_note(args.text)
        agent.log.append("notice", {"text": f"已记录约定：{args.text}", "kind": "note_saved"})
        print("已写入 AGENTS.md")
        return 0

    if args.command == "run":
        try:
            _print_turn(agent.run_turn(args.prompt))
        except LLMError as exc:
            print(f"模型调用失败：{exc}", file=sys.stderr)
            return 1
        return 0

    print("mini-harness 交互模式。# 开头写约定，/compact 手动压缩，/quit 退出。")
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line in {"/quit", "/exit"}:
            break
        if line == "/compact":
            outcome = agent.compactor.compact_if_needed("manual")
            print(outcome or "无需压缩")
            continue
        if line.startswith("#"):
            text = line[1:].strip()
            if not text:
                print("约定内容为空")
                continue
            agent.memory.doc.append_note(text)
            agent.log.append("notice", {"text": f"已记录约定：{text}", "kind": "note_saved"})
            print("已写入 AGENTS.md（下一轮生效）")
            continue
        try:
            _print_turn(agent.run_turn(line))
        except LLMError as exc:
            print(f"模型调用失败：{exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
