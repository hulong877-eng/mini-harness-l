"""卡 17：system prompt 的分区组装。

四个区各自独立，可单独关闭；每区带一行分隔注释，方便断言顺序，也方便
读 trace 时看出模型到底看到了什么。

分区顺序固定：identity → workspace_rules → time → tool_notes
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

SECTION_ORDER = ("identity", "workspace_rules", "skills", "board", "changes", "plan", "time", "tool_notes")

# 这份提示词会出现在每个请求的 system 里，保持短
IDENTITY = (
    "You are a coding agent running in a local workspace.\n"
    "Use the provided tools to inspect and modify files. Prefer reading before editing.\n"
    "When a tool fails, inspect the error before retrying with the same arguments.\n"
    "Finish by stating what you changed."
)

TOOL_NOTES = (
    "Prefer the `ls` / `glob` / `read` tools over shell listing when exploring the repo.\n"
    "Background jobs: start with bash_bg, read with job_output, stop with job_kill.\n"
    "Large tool output is written to a spill file; read it back with the read tool "
    "using offset/limit."
)


# 会随步骤变化的分区：不能进 system 前缀（否则服务端前缀缓存每步失效），
# 改由 render_state() 放到历史末尾。项目本身不实现缓存；命中率来自提供商 usage
# 里的 prompt_cache_hit_tokens。实测放进 system 时命中率只有 0.9%。
VOLATILE_SECTIONS = ("changes", "board", "plan", "time")


@dataclass
class SystemPrompt:
    """按分区拼 system。`disabled` 里的区会被整段跳过（连分隔注释都不留）。"""
    disabled: tuple[str, ...] = ()
    identity: str = IDENTITY
    tool_notes: str = TOOL_NOTES
    _last_sections: list[str] = field(default_factory=list)

    def render(
        self,
        *,
        rules: str = "",
        skills: str = "",
        changes: str = "",
        board: str = "",
        plan: str = "",
        now: datetime | None = None,
        elapsed_s: float | None = None,
        include_volatile: bool = True,
    ) -> str:
        now = now or datetime.now().astimezone()
        sections: list[tuple[str, str]] = [
            ("identity", self.identity),
            ("workspace_rules", rules),
            # 卡 19：只放一行清单，正文靠 skill(load) 按需进上下文
            ("skills", skills),
            # 卡 29：上一轮改了什么，给下一轮一个紧凑提示
            ("changes", changes),
            ("board", board),
            ("plan", plan),
            ("time", self._time_section(now, elapsed_s)),
            ("tool_notes", self.tool_notes),
        ]
        if not include_volatile:
            # 让服务端前缀缓存生效：system 前缀必须稳定，否则每一步都 miss（实测 0.9%）。
            # 会变的分区改由 render_state() 放到历史末尾。
            sections = [
                (name, body) for name, body in sections if name not in VOLATILE_SECTIONS
            ]
        return self._join(sections)

    def render_state(
        self,
        *,
        changes: str = "",
        board: str = "",
        plan: str = "",
        now: datetime | None = None,
        elapsed_s: float | None = None,
    ) -> str:
        """会变的部分（changes / board / plan / time）：放到历史末尾，不污染 system 前缀。"""
        now = now or datetime.now().astimezone()
        sections: list[tuple[str, str]] = [
            ("changes", changes),
            ("board", board),
            ("plan", plan),
            ("time", self._time_section(now, elapsed_s)),
        ]
        return self._join(sections)

    def _join(self, sections: list[tuple[str, str]]) -> str:
        blocks: list[str] = []
        self._last_sections = []
        for name, body in sections:
            if name in self.disabled:
                continue
            body = (body or "").strip()
            if not body:
                continue
            self._last_sections.append(name)
            blocks.append(f"<!-- section: {name} -->\n{body}")
        return "\n\n".join(blocks)

    def sections(self) -> list[str]:
        """上一次 render 实际输出了哪些区（测试用）。"""
        return list(self._last_sections)

    @staticmethod
    def _time_section(now: datetime, elapsed_s: float | None) -> str:
        zone = now.strftime("%Z") or "local"
        offset = now.strftime("%z")
        stamp = now.strftime("%Y-%m-%d %H:%M")
        line = f"Current time: {stamp} {zone} (UTC{offset[:3]}:{offset[3:]})"
        if elapsed_s is not None:
            line += f"; this turn has been running for {elapsed_s:.1f}s"
        return line
