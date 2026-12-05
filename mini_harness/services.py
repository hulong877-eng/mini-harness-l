"""服务容器与装配。

这是"注册式装配"的第二半：provider 不再往一个字符串键的 dict 里塞东西，
而是声明自己贡献哪些字段（`provides`）、依赖哪些字段（`requires`），
`assemble()` 做拓扑排序、缺依赖/成环显式报错，再集中一处 `setattr`。

字段都有类型——拼错键名在写代码时就能被抓住，而不是运行时 KeyError。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass
class Services:
    """一条 agent 的全部能力。核心对象由 assemble 预置或 core provider 贡献。"""

    # 预置（assemble 直接填）
    config: Any = None
    workspace: Path | None = None
    state_dir: Path | None = None
    base_dir: Path | None = None

    # 装配输入（providers 消费，不是服务本身）
    llm: Any = None
    answerer: Any = None
    approval_policy: str = "ask"
    budgets: dict[str, int] | None = None
    asker: Any = None
    subagent_llm: Any = None
    on_text: Any = None

    # core provider 贡献
    shell: Any = None
    log: Any = None
    registry: Any = None
    approval: Any = None
    pipeline: Any = None
    memory: Any = None
    doc: Any = None
    compactor: Any = None
    tracer: Any = None
    guard: Any = None
    model: Any = None
    settings: Any = None
    spill_dir: Path | None = None
    tool_timeout_s: float = 120.0

    # 其它 provider 贡献
    jobs: Any = None
    web: Any = None
    board: Any = None
    plan: Any = None
    goal: Any = None
    task_id: str | None = None
    skills: Any = None
    mcp: Any = None
    todo_sink: Callable | None = None
    skill_sink: Callable | None = None
    subagent: Callable | None = None
    team: Callable | None = None
    subagent_sink: Callable | None = None
    hooks: dict[str, list[str]] | None = None
    hook_notice: Callable | None = None

    # 运行时可变状态（不是服务，但得有个类型化的家）
    # 每轮重置的运行时缓冲（skill 正文 / 子 agent 记录）
    skills_loaded: list[str] = field(default_factory=list)
    subagents_run: list[dict] = field(default_factory=list)

    read_receipts: dict[str, Any] = field(default_factory=dict)
    # 45-6：被 shell 改过的文件，读凭据作废，编辑前必须重新 read
    stale_reads: set[str] = field(default_factory=set)


class Provider:
    name: str = ""
    provides: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()

    def contribute(self, s: Services) -> dict[str, Any]:
        return {}

    def teardown(self, s: Services) -> None:
        pass


class DependencyError(RuntimeError):
    pass


def topo_sort(providers: list[Provider]) -> list[Provider]:
    """按 requires -> provides 建依赖图，Kahn 排序；缺依赖或成环报错。"""
    field_owner: dict[str, str] = {}
    for provider in providers:
        for field_name in provider.provides:
            field_owner[field_name] = provider.name

    # 依赖了没人提供的字段 -> 明确报错
    for provider in providers:
        for required in provider.requires:
            if required not in field_owner and required not in (
                "config", "workspace", "state_dir", "llm", "answerer",
                "approval_policy", "budgets", "asker", "subagent_llm",
            ):
                raise DependencyError(f"{provider.name} requires {required}")

    by_name = {provider.name: provider for provider in providers}
    # provider -> 依赖的 provider 集合
    dependencies: dict[str, set[str]] = {}
    for provider in providers:
        deps: set[str] = set()
        for required in provider.requires:
            owner = field_owner.get(required)
            if owner is not None and owner != provider.name:
                deps.add(owner)
        dependencies[provider.name] = deps

    order: list[Provider] = []
    remaining = set(by_name)
    while remaining:
        ready = {name for name in remaining if not (dependencies[name] & remaining)}
        if not ready:
            raise DependencyError(
                "dependency cycle: " + ", ".join(sorted(remaining))
            )
        for name in sorted(ready):
            order.append(by_name[name])
            remaining.discard(name)
    return order


def assemble(config: Any, providers: list[Provider], *, state_dir: Path | None = None,
             workspace: Path | None = None, **opts: Any) -> Services:
    """构造 Services，按拓扑序跑 provider 的 contribute。"""
    s = Services(
        config=config,
        workspace=Path(workspace or config.workspace),
        state_dir=Path(state_dir) if state_dir else None,
    )
    for key, value in opts.items():
        setattr(s, key, value)

    for provider in topo_sort(providers):
        for field_name, value in provider.contribute(s).items():
            setattr(s, field_name, value)
    # 单一绑定点：pipeline 的 ToolContext 拿到整个 Services，工具才能读到 jobs/skills/...
    if s.pipeline is not None:
        s.pipeline.context.services = s
    return s


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #


def _prune_spill(directory: Path, keep: int = 200) -> Path:
    """P2-8：spill 文件只增不减。启动时保留最新 keep 个，其余删掉。"""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        files = sorted(
            (p for p in directory.glob("*.txt") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[keep:]:
            try:
                stale.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return directory


class CoreProvider(Provider):
    name = "core"
    provides = ("shell", "log", "registry", "approval", "pipeline", "memory",
                "compactor", "tracer", "guard", "model", "settings",
                "spill_dir", "tool_timeout_s")

    def contribute(self, s: Services) -> dict[str, Any]:
        from .approval import Approval, AutoApprove, SettingsAnswerer
        from .compaction import Compactor
        from .guard import RepeatGuard
        from .log import LogStore
        from .memory import DocStore, MemoryManager
        from .plan import PlanState
        from .runtime import OpenAICompatLLM, Tracer
        from .settings import Settings
        from .shell import detect_shell
        from .tools import ToolPipeline, ToolRegistry

        state = s.state_dir or (Path(s.workspace) / ".mini-harness")
        state.mkdir(parents=True, exist_ok=True)

        shell = detect_shell()
        log = LogStore(state / "session.jsonl", workspace=Path(s.workspace))
        registry = ToolRegistry(shell)
        settings = Settings.load(s.config.settings_path)
        # 权限档位（preset）在运行期覆盖 bash 策略；settings.json 仍是默认值来源
        override = getattr(s.config, "bash_policy_override", None)
        if override:
            settings.bash_policy = override
        answerer = s.answerer or AutoApprove()
        approval = Approval(
            log=log,
            answerers=[SettingsAnswerer(settings), answerer],
            policy=s.approval_policy,
        )
        pipeline = ToolPipeline(
            registry=registry,
            approval=approval,
            workspace=Path(s.workspace),
            budgets=s.budgets,
            shell=shell,
        )
        doc = DocStore(
            workspace=Path(s.workspace),
            max_bytes=s.config.doc_max_bytes,
            include_home_notes=s.config.include_home_notes,
        )
        memory = MemoryManager(doc=doc, doc_mode=s.config.doc_mode)
        model = s.llm or OpenAICompatLLM(
            base_url=s.config.base_url,
            api_key=s.config.api_key,
            model=s.config.model,
        )
        compactor = Compactor(config=s.config, log=log, llm=model)
        tracer = Tracer(path=state / "traces" / f"{s.config.run_id}.jsonl", run_id=s.config.run_id)
        # 不再把 bash 当"轮询工具"豁免：实测 148 次重复 bash 把上下文撑到 14M token。
        guard = RepeatGuard()

        return {
            "shell": shell,
            "log": log,
            "registry": registry,
            "approval": approval,
            "pipeline": pipeline,
            "memory": memory,
            "doc": doc,
            "compactor": compactor,
            "tracer": tracer,
            "guard": guard,
            "model": model,
            "settings": settings,
            "spill_dir": _prune_spill(state / "spill"),
            "tool_timeout_s": s.config.tool_timeout_s,
            "plan": PlanState(),
        }


class FsProvider(Provider):
    name = "tools.fs"
    requires = ("pipeline",)

    def contribute(self, s: Services) -> dict[str, Any]:
        from .tools.providers import fs

        fs.register(s.registry, s.shell.name if s.shell else "unknown")
        return {}


class ShellProvider(Provider):
    name = "tools.shell"
    provides = ("jobs",)
    requires = ("pipeline",)

    def contribute(self, s: Services) -> dict[str, Any]:
        from .jobs import JobManager
        from .tools.providers import shell

        shell.register(s.registry, s.shell.name if s.shell else "unknown")
        return {"jobs": JobManager(s.state_dir / "jobs")}

    def teardown(self, s: Services) -> None:
        if s.jobs is not None:
            s.jobs.close()


class MetaProvider(Provider):
    name = "tools.meta"
    provides = ("skills", "todo_sink", "skill_sink", "subagent", "team", "subagent_sink")
    requires = ("pipeline",)

    def contribute(self, s: Services) -> dict[str, Any]:
        from .concurrency import map_parallel
        from .skills import SkillIndex
        from .tools.providers import meta

        meta.register(s.registry, s.shell.name if s.shell else "unknown")

        def run_sub(description: str, max_steps: int, cancel=None):
            from .subagent import run_subagent

            return run_subagent(
                config=s.config,
                llm=s.subagent_llm or s.model,
                base_dir=s.base_dir,
                workspace=s.workspace,
                task=description,
                max_steps=max_steps,
                shell=s.shell,
                cancel=cancel,
            )

        return {
            "skills": SkillIndex(Path(s.workspace) / "skills"),
            "todo_sink": lambda items: s.log.append("todo_update", {"items": items}),
            "skill_sink": lambda name, body: s.skills_loaded.append(
                f"--- skill: {name} ---\n{body}"
            ),
            "subagent": run_sub,
            "team": lambda descriptions, max_steps, cancel=None: map_parallel(
                lambda description: run_sub(description, max_steps, cancel),
                descriptions,
                max_workers=4,
            ),
            "subagent_sink": lambda result: s.subagents_run.append(result.as_trace()),
        }


class McpProvider(Provider):
    name = "mcp"
    provides = ("mcp",)
    requires = ("registry", "workspace")

    def contribute(self, s: Services) -> dict[str, Any]:
        from .mcp import McpManager
        from .tools import ToolError, ToolSpec

        manager = McpManager(Path(s.workspace))
        for tool in manager.start():
            def make_handler(qualified: str):
                def handler(args, ctx):
                    try:
                        return manager.call(qualified, args)
                    except Exception as exc:  # noqa: BLE001
                        raise ToolError(f"{qualified}: {exc}") from None
                return handler

            s.registry.register(
                ToolSpec(
                    name=tool.qualified,
                    description=tool.description or f"MCP tool {tool.name} on {tool.server}",
                    parameters=tool.schema,
                    risk="danger",
                    handler=make_handler(tool.qualified),
                )
            )
        return {"mcp": manager}

    def teardown(self, s: Services) -> None:
        if s.mcp is not None:
            s.mcp.close()


class BoardProvider(Provider):
    name = "board"
    provides = ("board",)
    requires = ("pipeline",)

    def contribute(self, s: Services) -> dict[str, Any]:
        from .tasks import TaskStore
        from .tools.providers import board as board_tools

        board_tools.register(s.registry, s.shell.name if s.shell else "unknown")
        return {"board": TaskStore(s.state_dir / "tasks")}


class WebProvider(Provider):
    name = "web"
    provides = ("web",)

    def contribute(self, s: Services) -> dict[str, Any]:
        from .tools.providers import web as web_tools
        from .web import DeepSeekWebProvider

        base_url = s.config.web_base_url or s.config.base_url
        api_key = s.config.web_api_key or s.config.api_key
        explicit = bool(s.config.web_base_url)
        # 卡 32 修：web 工具走的是 DeepSeek 私有 /tools/* 路径。
        # 没显式配置 web_base_url 且主 base_url 不是 DeepSeek 时，不注册——
        # 否则会注册两个必然 404 的工具。
        if not api_key:
            return {"web": None}
        if not explicit and "deepseek" not in (base_url or "").lower():
            return {"web": None}
        provider = DeepSeekWebProvider(base_url, api_key)
        if not provider.available():
            return {"web": None}
        web_tools.register(s.registry, s.shell.name if s.shell else "unknown")
        return {"web": provider}


class HooksProvider(Provider):
    name = "hooks"
    provides = ("hooks", "hook_notice")

    def contribute(self, s: Services) -> dict[str, Any]:
        return {
            "hooks": (s.settings.hooks if s.settings is not None else {}),
            "hook_notice": lambda text: s.log.append(
                "notice", {"text": text, "kind": "hook"}
            ),
        }
