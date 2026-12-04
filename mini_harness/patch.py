"""卡 27：补丁式编辑。

接受这种格式（Codex / apply_patch 风格）：

    *** Begin Patch
    *** Update File: src/a.py
    @@ def hello():
         line 1
    -old
    +new
    *** End Patch

规则：
- 一个文件里的多个 hunk 顺序应用；
- 任一 hunk 匹配不上 → 这个文件整体不写（其他文件不受影响），
  报错里带文件名、第几个 hunk、期望的行、以及文件里最接近的位置；
- 先精确匹配，再退回"去首尾空白后匹配"，并在结果里标注用了模糊匹配。
"""

from __future__ import annotations

from dataclasses import dataclass, field


class PatchError(Exception):
    def __init__(self, path: str, hunk_index: int, detail: str, context: str = "") -> None:
        super().__init__(detail)
        self.path = path
        self.hunk_index = hunk_index
        self.detail = detail
        self.context = context

    def __str__(self) -> str:
        text = f"{self.path}: hunk #{self.hunk_index + 1} {self.detail}"
        if self.context:
            text += "\n" + self.context
        return text


@dataclass
class Hunk:
    anchor: str
    lines: list[str] = field(default_factory=list)

    @property
    def old_lines(self) -> list[str]:
        return [line[1:] for line in self.lines if line[:1] in (" ", "-")]

    @property
    def new_lines(self) -> list[str]:
        return [line[1:] for line in self.lines if line[:1] in (" ", "+")]


@dataclass
class FilePatch:
    path: str
    kind: str = "update"  # update | add | delete
    hunks: list[Hunk] = field(default_factory=list)


def parse(patch_text: str) -> list[FilePatch]:
    lines = patch_text.splitlines()
    files: list[FilePatch] = []
    current: FilePatch | None = None
    hunk: Hunk | None = None
    saw_begin = False

    for raw in lines:
        line = raw.rstrip("\r")
        stripped = line.strip()
        if stripped == "*** Begin Patch":
            saw_begin = True
            continue
        if stripped == "*** End Patch":
            break
        if stripped.startswith("*** Update File:"):
            current = FilePatch(path=stripped.split(":", 1)[1].strip())
            files.append(current)
            hunk = None
            continue
        if stripped.startswith("*** Add File:"):
            current = FilePatch(path=stripped.split(":", 1)[1].strip(), kind="add")
            files.append(current)
            hunk = None
            continue
        if stripped.startswith("*** Delete File:"):
            current = FilePatch(path=stripped.split(":", 1)[1].strip(), kind="delete")
            files.append(current)
            hunk = None
            continue
        if stripped.startswith("@@"):
            if current is None:
                raise ValueError("hunk 出现在文件段之前")
            hunk = Hunk(anchor=stripped[2:].strip())
            current.hunks.append(hunk)
            continue
        if current is None:
            continue
        if hunk is None:
            if stripped == "":
                continue
            raise ValueError(f"{current.path}: 内容出现在 @@ 之前：{stripped[:60]!r}")
        if line[:1] in (" ", "-", "+"):
            hunk.lines.append(line)
        elif stripped == "":
            hunk.lines.append(" ")  # 空行当作空的上下文行
        else:
            raise ValueError(f"{current.path}: 无法识别的补丁行：{stripped[:60]!r}")

    if not saw_begin and files:
        raise ValueError("补丁缺少 *** Begin Patch")
    return files


def _find(haystack: list[str], needle: list[str], start: int) -> tuple[int, bool]:
    """返回 (位置, 是否模糊匹配)。精确优先。"""
    if not needle:
        return start, False
    for index in range(start, len(haystack) - len(needle) + 1):
        if haystack[index : index + len(needle)] == needle:
            return index, False
    stripped_hay = [line.strip() for line in haystack]
    stripped_needle = [line.strip() for line in needle]
    for index in range(start, len(haystack) - len(needle) + 1):
        if stripped_hay[index : index + len(needle)] == stripped_needle:
            return index, True
    return -1, False


def apply_to_text(text: str, patch: FilePatch) -> tuple[str, int, bool]:
    """应用一个文件的补丁。返回 (新文本, 应用了几个 hunk, 是否用过模糊匹配)。"""
    lines = text.splitlines()
    trailing_newline = text.endswith("\n")
    cursor = 0
    fuzzy_used = False

    for index, hunk in enumerate(patch.hunks):
        old = hunk.old_lines
        new = hunk.new_lines
        if not old:
            raise PatchError(patch.path, index, "hunk 没有任何上下文/删除行，无法定位")

        search_from = cursor
        if hunk.anchor:
            anchor = hunk.anchor
            anchor_at = next(
                (i for i in range(cursor, len(lines)) if lines[i].strip() == anchor.strip()),
                -1,
            )
            if anchor_at >= 0:
                search_from = anchor_at

        position, fuzzy = _find(lines, old, search_from)
        if position < 0 and search_from != cursor:
            position, fuzzy = _find(lines, old, cursor)  # 锚点没帮上忙就全局找
        if position < 0:
            snippet = "\n".join(f"  {i + 1:4d} | {lines[i]}" for i in range(max(0, search_from - 2), min(len(lines), search_from + 4)))
            expected = "\n".join(f"  ?    | {line}" for line in old[:6])
            raise PatchError(
                patch.path,
                index,
                f"上下文不匹配（从第 {search_from + 1} 行起找不到期望的行）",
                f"期望：\n{expected}\n附近实际：\n{snippet}",
            )
        lines[position : position + len(old)] = new
        cursor = position + len(new)
        fuzzy_used = fuzzy_used or fuzzy

    result = "\n".join(lines)
    if trailing_newline:
        result += "\n"
    return result, len(patch.hunks), fuzzy_used
