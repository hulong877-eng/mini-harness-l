"""卡 19：skill 的渐进加载。

约定：`skills/<name>/SKILL.md`，开头是极简 YAML front matter：

    ---
    name: review
    description: 代码审查清单
    keywords: review, audit
    ---
    正文……

设计要点：
- system 里只放一行“name: description”，不注入正文；
- `skill(load)` 把正文交给本轮上下文（不写进历史），下一轮自动消失；
- 正文超过 32KB 直接拒绝，避免一次把上下文打满。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

MAX_BODY_BYTES = 32 * 1024


@dataclass
class Skill:
    name: str
    description: str
    keywords: list[str] = field(default_factory=list)
    body: str = ""
    path: Path | None = None


def _parse_front_matter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    header = text[3:end]
    body = text[end + 4 :].lstrip("\n")
    meta: dict[str, str] = {}
    for line in header.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip()
    return meta, body


class SkillIndex:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._skills: dict[str, Skill] | None = None

    def _scan(self) -> dict[str, Skill]:
        found: dict[str, Skill] = {}
        if not self.root.is_dir():
            return found
        for entry in sorted(self.root.iterdir()):
            path = entry / "SKILL.md"
            if not path.is_file():
                continue
            meta, body = _parse_front_matter(
                path.read_text(encoding="utf-8-sig", errors="replace")
            )
            name = meta.get("name") or entry.name
            found[name] = Skill(
                name=name,
                description=meta.get("description", ""),
                keywords=[item.strip() for item in meta.get("keywords", "").split(",") if item.strip()],
                body=body,
                path=path,
            )
        return found

    @property
    def skills(self) -> dict[str, Skill]:
        if self._skills is None:
            self._skills = self._scan()
        return self._skills

    def list(self) -> list[Skill]:
        return list(self.skills.values())

    def summary_line(self) -> str:
        """system 里只放这一行，不放正文。"""
        if not self.skills:
            return ""
        parts = [f"{skill.name}: {skill.description}" for skill in self.list()]
        return "Available skills (load with the skill tool): " + " | ".join(parts)

    def load(self, name: str) -> str:
        skill = self.skills.get(name)
        if skill is None:
            raise KeyError(f"unknown skill: {name}")
        size = len(skill.body.encode("utf-8"))
        if size > MAX_BODY_BYTES:
            raise ValueError(f"skill {name} body is {size} bytes, limit is {MAX_BODY_BYTES}")
        return skill.body
