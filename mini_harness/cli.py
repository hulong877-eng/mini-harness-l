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
import json
import sys
import tempfile
import time
from pathlib import Path

from .console import ensure_utf8_stdout
from . import ARMS, Config, LLMResponse, MockLLM, ToolCall, build_agent
from .approval import CLIAnswerer
from .runtime import LLMError
from .settings import Settings


def _sessions_root(workspace: Path) -> Path:
    return workspace / ".mini-harness" / "sessions"


def _count_turns(log: Path) -> int:
    turns = 0
    try:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"type": "turn_start"' in line or '"type":"turn_start"' in line:
                turns += 1
    except OSError:
        pass
    return turns


def _list_sessions(workspace: Path, limit: int = 20, offset: int = 0, as_json: bool = False) -> int:
    root = _sessions_root(workspace)
    if not root.is_dir():
        print("[]" if as_json else "还没有历史会话")
        return 0
    rows = []
    for directory in sorted(root.iterdir()):
        log = directory / "session.jsonl"
        if not log.is_file():
            continue
        stat = log.stat()
        rows.append({
            "id": directory.name,
            "size": stat.st_size,
            "turns": _count_turns(log),
            "last_active": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stat.st_mtime)),
        })
    rows.sort(key=lambda row: row["last_active"], reverse=True)
    page = rows[offset:offset + limit]
    if as_json:
        print(json.dumps(page, ensure_ascii=False))
        return 0
    if not page:
        print("还没有历史会话")
        return 0
    print(f"{'id':28s} {'大小':>8s} {'turns':>6s}  最后活动")
    for row in page:
        print(f"{row['id']:28s} {row['size']:8d} {row['turns']:6d}  {row['last_active'][5:16]}")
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


def _trace_file(workspace: Path, session_id: str | None) -> Path | None:
    """卡 12：找到某次会话的 trace 文件（优先 sessions/<id>/traces）。"""
    sessions_root = workspace / ".mini-harness" / "sessions"
    if session_id:
        directory = sessions_root / session_id
    else:
        latest = _latest_session(workspace)
        directory = sessions_root / latest if latest else None
    if directory is not None:
        traces = sorted((directory / "traces").glob("*.jsonl"))
        if traces:
            return traces[-1]
    legacy = sorted((workspace / ".mini-harness" / "traces").glob("*.jsonl"))
    return legacy[-1] if legacy else None


def _render_trace(path: Path, turn_filter: str | None) -> None:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    steps = [row for row in rows if row.get("kind") == "step"]
    if turn_filter:
        steps = [row for row in steps if str(row.get("turn")) == turn_filter]
    if not steps:
        print("没有可渲染的 step 记录")
        return

    print(f"trace: {path}")
    current_turn = None
    for row in steps:
        if row.get("turn") != current_turn:
            current_turn = row.get("turn")
            print(f"\nturn {current_turn}")
        tools = row.get("tools") or []
        tool_text = (
            " · ".join(
                f"{tool['name']} {tool['ms']}ms{'' if tool.get('ok', True) else ' ERR'}"
                + (" cut" if tool.get("truncated") else "")
                for tool in tools
            )
            if tools
            else "-"
        )
        tokens = row.get("tokens") or {}
        cache = row.get("cache") or {}
        prompt = tokens.get("history_estimated", row.get("prompt_tokens_estimated", "?"))
        approvals = row.get("approvals") or []
        approval_text = ",".join(f"{a['tool']}:{a['outcome']}" for a in approvals) or "-"
        compaction = row.get("compaction")
        compaction_text = "-"
        if compaction:
            compaction_text = "summarized" if compaction.get("summarized") else (
                compaction.get("error") or f"pruned {compaction.get('pruned', 0)}"
            )
        ttft = row.get("ttft_ms")
        print(
            f"  step {row.get('step'):<2} │ {tool_text:<34.34} │ "
            f"prompt {prompt} (cached {cache.get('hit', 0)}) │ "
            f"llm {row.get('llm_ms', 0)}ms │ ttft {ttft if ttft is not None else '-'}ms │ "
            f"appr {approval_text} │ comp {compaction_text}"
        )

    summaries = [row for row in rows if row.get("kind") == "summary"]
    if summaries:
        last = summaries[-1]
        print(
            f"\nsummary: {last.get('steps')} steps · {last.get('reason')} · "
            f"prompt {last.get('prompt_tokens', 0):,} · completion {last.get('completion_tokens', 0):,}"
        )


def _run_trace(workspace: Path, session_id: str | None, turn_filter: str | None, as_json: bool) -> int:
    path = _trace_file(workspace, session_id)
    if path is None:
        print("没有 trace 文件", file=sys.stderr)
        return 2
    if as_json:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if turn_filter and row.get("kind") == "step" and str(row.get("turn")) != turn_filter:
                    continue
                print(json.dumps(row, ensure_ascii=False))
        return 0
    _render_trace(path, turn_filter)
    return 0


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


def _cmd_archive(workspace: Path, session: str | None, all_finished: bool) -> int:
    """显式归档：gzip 到 .mini-harness/archive/，原日志删除、元数据保留。"""
    from .archive import archive_session

    root = Path(workspace) / ".mini-harness" / "sessions"
    if session:
        targets = [session]
    elif all_finished:
        targets = []
        for directory in sorted(p for p in root.glob("*") if p.is_dir()):
            log = directory / "session.jsonl"
            if not log.is_file():
                continue
            if '"turn_end"' in log.read_text(encoding="utf-8", errors="replace"):
                targets.append(directory.name)
    else:
        print("要么给 --session <id>，要么给 --all-finished", file=sys.stderr)
        return 2

    done = 0
    for name in targets:
        try:
            target = archive_session(workspace, name)
        except FileNotFoundError as exc:
            print(f"跳过 {name}：{exc}", file=sys.stderr)
            continue
        print(f"已归档 {name} → {target.name}")
        done += 1
    print(f"共归档 {done} 个会话")
    return 0


def _cmd_repair(workspace: Path, session: str | None, rewrite: bool) -> int:
    """报告坏行、缺结果的调用；可选剔除坏行后重写（先备份）。"""
    from .log import LogStore

    root = Path(workspace) / ".mini-harness" / "sessions"
    targets = [root / session] if session else sorted(p for p in root.glob("*") if p.is_dir())
    problems = 0
    for directory in targets:
        log_path = directory / "session.jsonl"
        if not log_path.is_file():
            continue
        store = LogStore(log_path, repair_on_open=False)
        corrupt = store.corrupt_lines
        dangling = store.dangling_calls()
        if not corrupt and not dangling:
            continue
        print(f"\n会话 {directory.name}（{log_path}）")
        for item in corrupt:
            problems += 1
            print(f"  坏行 {item['line']}：{item['error']}")
            print(f"    {item['preview']}")
        for call in dangling:
            problems += 1
            print(f"  缺结果：call_id={call.get('call_id')} tool={call.get('name')}")
        if dangling:
            repaired = store.repair_dangling_calls()
            print(f"  已补 {repaired} 条合成结果")
        if rewrite and corrupt:
            backup = log_path.with_suffix(".jsonl.bak")
            backup.write_bytes(log_path.read_bytes())
            kept = []
            with log_path.open("r", encoding="utf-8-sig") as handle:
                for lineno, line in enumerate(handle, start=1):
                    if any(item["line"] == lineno for item in corrupt):
                        continue
                    kept.append(line if line.endswith("\n") else line + "\n")
            log_path.write_text("".join(kept), encoding="utf-8")
            print(f"  已剔除 {len(corrupt)} 行，原文件备份在 {backup.name}")
    if problems == 0:
        print("没有发现问题")
        return 0
    print(f"\n共 {problems} 处问题")
    return 0


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdout()
    parser = argparse.ArgumentParser(prog="mini_harness", description="mini-harness CLI")
    parser.add_argument("--workspace", default=".", help="agent 的工作目录（默认当前目录）")
    parser.add_argument("--arm", default=None, choices=sorted(ARMS))
    parser.add_argument("--mock", action="store_true", help="用离线脚本代替真实模型")
    parser.add_argument("--list", action="store_true", dest="list_sessions")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--json", action="store_true", help="list/export 输出 JSON")
    parser.add_argument("--goal", default=None, help="按目标自动续跑")
    parser.add_argument("--export-all", action="store_true")
    parser.add_argument("--out", default=None, help="--export-all 的输出目录")
    parser.add_argument("--resume", default=None, metavar="ID")
    parser.add_argument("--continue", action="store_true", dest="continue_last")
    parser.add_argument("--session", default=None, metavar="ID")
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("chat", help="交互模式")
    run_parser = sub.add_parser("run", help="跑一轮就退出")
    run_parser.add_argument("prompt")
    archive_parser = sub.add_parser("archive", help="把完成的会话日志压缩归档")
    archive_parser.add_argument("--session", help="要归档的会话 id")
    archive_parser.add_argument(
        "--all-finished", action="store_true", help="归档所有已结束（有 turn_end）的会话"
    )
    repair_parser = sub.add_parser("repair", help="检查并修复会话日志（坏行 / 缺结果）")
    repair_parser.add_argument("--session", help="只处理这个会话 id")
    repair_parser.add_argument(
        "--rewrite", action="store_true",
        help="把坏行剔除后重写日志（先备份原文件为 .bak）",
    )
    web_parser = sub.add_parser("web", help="本地 Web 前端（浏览器里聊天）")
    web_parser.add_argument("--port", type=int, default=8777)
    web_parser.add_argument("--host", default="127.0.0.1")
    run_parser.add_argument(
        "--yes", action="store_true",
        help="自动批准本轮写操作（没有 TTY 可应答时必需）",
    )
    note_parser = sub.add_parser("note", help="把一句话写进 AGENTS.md 约定")
    note_parser.add_argument("text")
    sub.add_parser("smoke", help="离线自检（带断言）")
    parser.add_argument("--search", default=None, help="全文搜索历史会话")
    parser.add_argument("--show", default=None, help="把某个会话导出为 markdown")
    parser.add_argument("--reindex", action="store_true", help="强制重建会话索引")
    trace_parser = sub.add_parser("trace", help="渲染一次运行的时间线")
    trace_parser.add_argument("--last", action="store_true")
    trace_parser.add_argument("--session", default=None)
    trace_parser.add_argument("--turn", default=None)
    trace_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve()

    if args.search is not None or args.show or args.reindex:
        from .session_index import SessionIndex, export_markdown

        index = SessionIndex(Path.home() / ".mini-harness" / "index.db", _sessions_root(workspace))
        if args.show:
            log_path = _sessions_root(workspace) / args.show / "session.jsonl"
            if not log_path.is_file():
                print(f"没有这个会话: {args.show}", file=sys.stderr)
                return 2
            print(export_markdown(log_path))
            return 0
        stats = index.rebuild(force=args.reindex)
        print(
            f"索引：处理 {stats['indexed']} 个会话，跳过 {stats['skipped']}，"
            f"移除 {stats['removed']}"
        )
        if args.search is None:
            return 0
        hits = index.search(args.search)
        if not hits:
            print(f"没有命中: {args.search}")
            return 0
        for hit in hits:
            print(f"{hit.session_id}  {hit.turn_id}  {hit.role:9s}  {hit.snippet}")
        print(f"共 {len(hits)} 条")
        return 0

    if args.command == "archive":
        return _cmd_archive(workspace, args.session, args.all_finished)

    if args.command == "repair":
        return _cmd_repair(workspace, args.session, args.rewrite)

    if args.command == "trace":
        return _run_trace(workspace, args.session, args.turn, args.json)

    if args.export_all:
        from .session_index import export_markdown

        out_dir = Path(args.out) if args.out else (workspace / "exports")
        out_dir.mkdir(parents=True, exist_ok=True)
        root = _sessions_root(workspace)
        written = 0
        if root.is_dir():
            for directory in sorted(root.iterdir()):
                log = directory / "session.jsonl"
                if not log.is_file():
                    continue
                (out_dir / f"{directory.name}.md").write_text(export_markdown(log), encoding="utf-8")
                written += 1
        print(f"导出了 {written} 个会话到 {out_dir}")
        return 0

    if args.list_sessions:
        return _list_sessions(workspace, args.limit, args.offset, args.json)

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

    if args.command == "web":
        from .webui import serve

        return serve(workspace, host=args.host, port=args.port, arm=args.arm)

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
    # 非交互环境没有人能点"允许"：直接告诉用户，而不是让每次写操作静默取消
    auto_yes = bool(getattr(args, "yes", False))
    if args.command == "run" and not auto_yes and not sys.stdin.isatty():
        print(
            "提示：当前没有可交互的终端，审批无法应答，写操作会被拒绝。"
            "改用 `--yes` 自动批准，或使用 `chat` 在终端里交互。",
            file=sys.stderr,
        )
    def _emit(piece: str) -> None:
        print(piece, end="", flush=True)

    def _ask(question: str, options: list[str]) -> str | None:
        print(f"\n[agent 提问] {question}")
        if options:
            print("  选项：" + " / ".join(options))
        try:
            answer = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        return answer or None

    from .approval import AutoApprove

    agent = build_agent(
        config,
        llm=llm,
        session_id=session_id,
        on_text=_emit if config.stream else None,
        asker=_ask,
        answerer=(
            AutoApprove()
            if auto_yes
            else (CLIAnswerer(workspace=workspace, settings=settings) if not offline else None)
        ),
    )

    if args.command == "note":
        agent.memory.doc.append_note(args.text)
        agent.log.append("notice", {"text": f"已记录约定：{args.text}", "kind": "note_saved"})
        print("已写入 AGENTS.md")
        return 0

    if args.goal:
        from .goal import GoalState

        state = GoalState(objective=args.goal, max_rounds=int(args.limit or 5))
        result = agent.run_goal(state)
        print(result.summary())
        return 0 if result.reason == "goal_met" else 1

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
        finally:
            agent.close()
        return 0

    print(
        "mini-harness 交互模式。# 写约定，/compact 压缩，/plan 计划模式，/ok 批准，"
        "/task 并发任务，/quit 退出。"
    )
    runner = None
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
        if line.startswith("/task"):
            from .task_runner import TaskRunner

            if runner is None:
                runner = TaskRunner(config, workers=2)
            parts = line.split(maxsplit=2)
            action = parts[1] if len(parts) > 1 else "list"
            if action == "submit":
                prompt = parts[2] if len(parts) > 2 else ""
                if not prompt.strip():
                    print("用法：/task submit <prompt>")
                else:
                    handle = runner.submit(prompt)
                    print(f"queued {handle.id}")
            elif action == "list":
                rows = runner.list()
                if not rows:
                    print("没有任务")
                for handle in rows:
                    print(f"{handle.id} [{handle.status}] {handle.prompt[:50]}")
            elif action == "cancel":
                ok = runner.cancel(parts[2]) if len(parts) > 2 else False
                print("cancelled" if ok else "unknown task")
            elif action == "wait":
                handle = runner.wait(parts[2], timeout=120) if len(parts) > 2 else None
                print(f"{handle.id} [{handle.status}]" if handle else "unknown task")
            else:
                print("用法：/task submit|list|cancel|wait")
            continue
        if line.startswith("/plan"):
            goal = line[len("/plan"):].strip()
            plan = agent.services.plan
            if not goal or goal == "off":
                plan.off()
                print("已退出计划模式")
            else:
                plan.enter(goal, agent.log)
                print(f"计划模式：{goal}（只读，产出计划后用 /ok 批准）")
            continue
        if line == "/ok":
            plan = agent.services.plan
            if not plan.active:
                print("当前不在计划模式")
            else:
                plan.approve(agent.log)
                print("计划已批准，可以执行写操作")
            continue
        if line == "/compact":
            outcome = agent.compactor.compact_if_needed("manual")
            print(outcome or "无需压缩")
            continue
        if line.startswith("#"):
            text = line[1:].strip()
            if not text:
                print("约定内容为空")
                continue
            ttl = "never"
            pinned = False
            if text.startswith("#pin"):
                pinned = True
                text = text[len("#pin"):].strip()
            elif text.startswith("#ttl"):
                parts = text.split(maxsplit=2)
                if len(parts) >= 3:
                    ttl = parts[1]
                    text = parts[2]
            if not text:
                print("约定内容为空")
                continue
            agent.memory.doc.upsert_note(text, ttl=ttl, pinned=pinned)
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
    if runner is not None:
        runner.shutdown()
    agent.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
