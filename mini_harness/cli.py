"""命令行入口。

会话（卡 4）：
    python -m mini_harness chat                    # 新会话
    python -m mini_harness chat --list             # 列出历史会话
    python -m mini_harness chat --resume <id>      # 接着指定会话
    python -m mini_harness chat --continue         # 接着最近一个

存储布局：`<workspace>/.mini-harness/sessions/<id>/{session.jsonl, traces/}`
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

from . import ARMS, Config, LLMResponse, MockLLM, ToolCall, build_agent
from .approval import CLIAnswerer
from .runtime import LLMError
from .settings import Settings


def _sessions_root(workspace: Path) -> Path:
    return workspace / ".mini-harness" / "sessions"


def _list_sessions(workspace: Path) -> int:
    root = _sessions_root(workspace)
    if not root.is_dir():
        print("还没有历史会话")
        return 0
    rows = []
    for directory in sorted(root.iterdir()):
        log = directory / "session.jsonl"
        if not log.is_file():
            continue
        rows.append((directory.name, log.stat().st_size, log.stat().st_mtime))
    if not rows:
        print("还没有历史会话")
        return 0
    rows.sort(key=lambda row: row[2], reverse=True)
    print(f"{'id':28s} {'事件大小':>10s}  最后活动")
    for name, size, mtime in rows:
        stamp = time.strftime("%m-%d %H:%M", time.localtime(mtime))
        print(f"{name:28s} {size:10d}  {stamp}")
    return 0


def _latest_session(workspace: Path) -> str | None:
    root = _sessions_root(workspace)
    if not root.is_dir():
        return None
    best: tuple[float, str] | None = None
    for directory in root.iterdir():
        log = directory / "session.jsonl"
        if not log.is_file():
            continue
        mtime = log.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, directory.name)
    return best[1] if best else None


def _new_session_id() -> str:
    return time.strftime("s%Y%m%d-%H%M%S")


def _print_turn(result) -> None:
    print(f"\n[{result.reason}] steps={result.steps}")
    if result.final_text:
        print(result.final_text)


def _print_cost(result) -> None:
    """卡 4：一屏内看到本轮成本。"""
    cached = f" (cached {result.cached_tokens:,})" if result.cached_tokens else ""
    compress = f" · 压缩 {result.compactions} 次" if result.compactions else ""
    prune = f" · 剪枝 {result.prunes}" if result.prunes else ""
    print(
        f"  ↳ {result.steps} 步 · prompt {result.prompt_tokens:,}{cached} · "
        f"completion {result.completion_tokens:,} · {result.wall_ms / 1000:.1f}s"
        f" · 压缩开销 {result.compaction_tokens:,}{compress}{prune}"
    )


def _smoke_script() -> list[LLMResponse]:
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
    _print_cost(result)
    print(f"\n日志：{agent.log.path}")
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
    parser.add_argument("--list", action="store_true", dest="list_sessions")
    parser.add_argument("--resume", default=None, metavar="ID")
    parser.add_argument("--continue", action="store_true", dest="continue_last")
    parser.add_argument("--session", default=None, metavar="ID")
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("chat", help="交互模式")
    run_parser = sub.add_parser("run", help="跑一轮就退出")
    run_parser.add_argument("prompt")
    note_parser = sub.add_parser("note", help="把一句话写进 AGENTS.md 约定")
    note_parser.add_argument("text")
    sub.add_parser("smoke", help="离线自检（带断言）")

    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve()

    if args.list_sessions:
        return _list_sessions(workspace)

    if args.command == "smoke":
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

    config = Config.from_env(workspace, arm=args.arm)
    config.stream = args.command in {None, "chat", "run"}

    session_id = args.session or args.resume
    if session_id is None and args.continue_last:
        session_id = _latest_session(workspace)
        if session_id is None:
            print("没有可继续的会话", file=sys.stderr)
            return 2
    if session_id is None:
        session_id = _new_session_id()
    if args.command in {None, "chat"}:
        print(f"会话 {session_id}（--list 看历史，--continue 接着最近一个）")

    offline = args.mock
    llm = MockLLM(_smoke_script()) if offline else None
    if not config.api_key and not offline:
        print("缺少 MINI_API_KEY（或用 --mock 离线运行）", file=sys.stderr)
        return 2

    settings = Settings.load(config.settings_path)
    def _emit(piece: str) -> None:
        print(piece, end="", flush=True)

    agent = build_agent(
        config,
        llm=llm,
        session_id=session_id,
        on_text=_emit if config.stream else None,
        answerer=(
            CLIAnswerer(workspace=workspace, settings=settings) if not offline else None
        ),
    )

    if args.command == "note":
        agent.memory.doc.append_note(args.text)
        agent.log.append("notice", {"text": f"已记录约定：{args.text}", "kind": "note_saved"})
        print("已写入 AGENTS.md")
        return 0

    if args.command == "run":
        try:
            result = agent.run_turn(args.prompt)
            _print_turn(result)
            _print_cost(result)
        except KeyboardInterrupt:
            print("\n已中断", file=sys.stderr)
            return 130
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
        todos = agent.log.todos()
        if todos:
            from .tools import render_todos

            print("清单：\n" + render_todos(todos))
        try:
            result = agent.run_turn(line)
            _print_turn(result)
            _print_cost(result)
        except KeyboardInterrupt:
            # 卡 2：loop 已经写过 turn_end(aborted) 并补齐了结果，这里只负责不退出
            print("\n已中断（会话已保存，可用 --continue 接着跑）", file=sys.stderr)
        except LLMError as exc:
            print(f"模型调用失败：{exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
