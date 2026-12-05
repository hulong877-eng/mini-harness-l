"""生成 CHANGELOG.md：按阶段分组，每行一条提交（hash + 说明）。

不做历史重写——只把既有的 91 条提交按叙事分组，方便 reviewer 顺着读。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PHASES = [
    ("阶段 1 · 内核与评测骨架", "5dba0f5", "0ab030f", "事件日志、循环、工具、评测管道、CI 落地"),
    ("阶段 2 · 工具与装配", "c2f3d25", "4c60722", "卡 26–31 + 工具包重构 + Services 拓扑装配"),
    ("阶段 3 · 卡 32–46", "dd0534c", "53b8c4f", "web / board / spill / export / plan / goal / intent / 并发 / 记忆 / 长任务"),
    ("阶段 4 · 阶段化评测", "79a808d", "7d413b6", "冻结基线 → 让长任务可判对错 → 第一批真实数据"),
    ("阶段 5 · 事故与审计", "e88c638", "4daa330", "14M token 跑飞 → 熔断缺失；同类问题普查"),
    ("阶段 6 · Web 前端", "aef910d", "b7ff394", "从 CLI 到浏览器：审批、流式、回放、设置页"),
    ("阶段 7 · 对齐 DSH", "3b3dd62", "deabfb3", "会话标题/置顶/重命名/归档、轨迹页、发送=停止"),
    ("阶段 8 · 拷打清单 P0–P2", "574e02b", "bc99e21", "原子写、可取消、锁心跳、压缩退避、超限兜底、判分隔离、坏日志、归档"),
]


def commits() -> list[tuple[str, str, str]]:
    out = subprocess.run(
        ["git", "log", "--reverse", "--format=%h|%ad|%s", "--date=format:%m-%d"],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    rows = []
    for line in out.splitlines():
        if "|" in line:
            sha, date, subject = line.split("|", 2)
            rows.append((sha, date, subject))
    return rows


def main() -> None:
    rows = commits()
    order = [sha for sha, _, _ in rows]
    index = {sha: i for i, sha in enumerate(order)}

    lines = [
        "# 提交记录（按阶段整理）",
        "",
        f"共 {len(rows)} 条提交，2026-11-30 → 2026-12-05。"
        "这里按叙事分组，`git log` 保持原样——重写已发布历史会让所有 hash 失效，不值得。",
        "",
        "每个阶段末尾打了 tag，可以直接 checkout 到那个状态跑测试。",
        "",
    ]

    for title, start, end, blurb in PHASES:
        if start not in index or end not in index:
            continue
        begin, finish = index[start], index[end]
        if begin > finish:
            continue
        lines.append(f"## {title}")
        lines.append("")
        lines.append(f"_{blurb}_")
        lines.append("")
        for sha, date, subject in rows[begin : finish + 1]:
            lines.append(f"- `{sha}` {date} {subject}")
        lines.append("")

    (REPO / "CHANGELOG.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"CHANGELOG.md 写入 {len(rows)} 条提交，{len(PHASES)} 个阶段")


if __name__ == "__main__":
    main()
