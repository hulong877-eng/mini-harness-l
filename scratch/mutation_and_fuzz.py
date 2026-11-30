"""变异测试台：在源码里注入 20 个语义变异，看测试能不能抓到。

    python scratch/mutation_and_fuzz.py

判据：
  - 每个变异体在临时副本里跑一遍完整测试套件；
  - 测试失败 = 杀死（killed），测试全绿 = 存活（survived）；
  - 存活项必须能说明"等价变异 / 死代码 / 未被覆盖"。

fuzz 部分已经移进 tests/test_projection_fuzz.py（200 轮固定种子），这里只留冒烟。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (编号, 文件, 原文, 变异, 说明)
MUTANTS: list[tuple[str, str, str, str, str]] = [
    ("M01", "mini_harness/log.py",
     "                if (\n                    event.payload.get(\"source\") == \"checkpoint\"\n                    and event.seq in anchored_checkpoints\n                ):\n                    continue  # \u5df2\u5728\u951a\u70b9\u4f4d\u7f6e\u6e32\u67d3\n",
     "", "\u64a4\u9500 P0 \u4fee\u590d\uff1acheckpoint \u53c8\u4f1a\u5728\u81ea\u8eab seq \u6e32\u67d3\u4e00\u6b21"),
    ("M02", "mini_harness/log.py",
     "            if event.seq in skip:\n                continue\n",
     "", "prune \u66ff\u6362\u540e\u539f\u59cb tool_result \u4e5f\u6e32\u67d3"),
    ("M03", "mini_harness/log.py",
     "            expected = [\n                call.get(\"id\") or call.get(\"call_id\")\n                for call in message.get(\"tool_calls\") or []\n            ]",
     "            expected = []", "\u5173\u95ed\u914d\u5bf9\u6821\u9a8c"),
    ("M04", "mini_harness/log.py",
     "        if len(set(seqs)) != len(seqs):",
     "        if False:", "\u5173\u95ed\u91cd\u590d seq \u68c0\u6d4b"),
    ("M05", "mini_harness/log.py",
     "        repaired = 0\n        for call in self.dangling_calls():",
     "        repaired = 0\n        for call in []:", "\u5173\u95ed\u5d29\u6e83\u4fee\u590d"),
    ("M06", "mini_harness/log.py",
     "                    anchors[min(seqs)] = event",
     "                    anchors[max(seqs)] = event", "\u951a\u70b9\u53d6\u9519\u65b9\u5411"),
    ("M07", "mini_harness/compaction.py",
     "            if event.seq in superseded:\n                continue\n",
     "", "prune \u4e0d\u5e42\u7b49"),
    ("M08", "mini_harness/compaction.py",
     "            if summary_tokens >= shadowed_tokens:",
     "            if False:  # mutation", "\u8df3\u8fc7\u6536\u7f29\u6821\u9a8c"),
    ("M09", "mini_harness/compaction.py",
     "        target = max(1, int(self.config.threshold_tokens * 0.75))",
     "        target = max(1, int(self.config.threshold_tokens * 0.25))", "\u8fc7\u5ea6\u538b\u7f29"),
    ("M10", "mini_harness/compaction.py",
     '                purpose="compaction",', '                purpose="main",', "\u6458\u8981\u8c03\u7528\u4f2a\u88c5\u6210\u4e3b\u8c03\u7528"),
    ("M11", "mini_harness/compaction.py",
     'f\"<compacted-summary>\\n{CHECKPOINT_PREAMBLE}\\n\\n\"',
     'f\"<compacted-summary>\\n\"', "checkpoint \u4e22\u6389 preamble"),
    ("M12", "mini_harness/compaction.py",
     'self.log.append("compaction_start", {"turn_id": turn_id})',
     'self.log.append("compaction_start", {"turn_id": None})', "\u538b\u7f29\u4e8b\u4ef6\u8bb0\u4e0d\u4e0b\u5f53\u8f6e turn_id"),
    ("M13", "mini_harness/guard.py",
     "        if count in self.thresholds:",
     "        if count >= self.thresholds[0]:", "\u9608\u503c\u5224\u65ad\u6539\u6210 >="),
    ("M14", "mini_harness/guard.py",
     "        if not is_error and tool_name in self.restart_after:\n            self.reset(agent_key)\n            return None\n",
     "", "\u89c2\u6d4b\u578b\u5de5\u5177\u4e0d\u518d\u91cd\u7f6e\u94fe"),
    ("M15", "mini_harness/tools.py",
     '    if relative.parts and relative.parts[0] == ".mini-harness":',
     "    if False:", "\u5141\u8bb8\u5199\u5ba1\u8ba1\u76ee\u5f55"),
    ("M16", "mini_harness/tools.py",
     "    head = int(budget * 0.6)",
     "    head = int(budget * 0.2)", "\u622a\u65ad\u53ea\u7559\u5934\u90e8 20%"),
    ("M17", "mini_harness/approval.py",
     "            if result not in OUTCOMES:",
     "            if False:", "\u975e\u6cd5\u8fd4\u56de\u503c\u4e0d\u518d\u5f52\u4e00\u5316\u4e3a\u62d2\u7edd"),
    ("M18", "mini_harness/approval.py",
     '        if self.policy == "never":\n            outcome: Outcome = "rejected"',
     '        if self.policy == "never":\n            outcome: Outcome = "allowed-once"', "never \u7b56\u7565\u53cd\u800c\u653e\u884c"),
    ("M19", "mini_harness/runtime.py",
     "RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}",
     "RETRYABLE_STATUS = {400, 408, 409, 425, 429, 500, 502, 503, 504}", "400 \u4e5f\u91cd\u8bd5"),
    ("M20", "mini_harness/loop.py",
     '        summarized = sum(1 for item in compactions if item.get("summarized"))',
     "        summarized = len(compactions)", "compactions \u8ba1\u6570\u628a\u5c1d\u8bd5\u5f53\u6210\u529f"),
]


def run_suite(project: Path) -> tuple[bool, str]:
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=str(project),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    tail = (completed.stderr or "")[-600:]
    return completed.returncode == 0, tail


def main() -> int:
    killed = 0
    survived: list[tuple[str, str]] = []

    for mutant_id, relative, old, new, note in MUTANTS:
        with tempfile.TemporaryDirectory(prefix=f"mut-{mutant_id}-") as tmp:
            copy = Path(tmp) / "project"
            shutil.copytree(
                ROOT,
                copy,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "results", "scratch"),
            )
            target = copy / relative
            text = target.read_text(encoding="utf-8")
            if old not in text:
                print(f"  {mutant_id} SKIP  变异点未匹配：{relative}")
                survived.append((mutant_id, "变异点未匹配"))
                continue
            target.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")

            green, tail = run_suite(copy)
            if green:
                survived.append((mutant_id, note))
                print(f"  {mutant_id} SURVIVED  {note}")
            else:
                killed += 1
                print(f"  {mutant_id} killed    {note}")

    total = len(MUTANTS)
    print(f"\n变异得分: {killed}/{total}")
    if survived:
        print("存活项（必须说明等价/死代码/未覆盖）：")
        for mutant_id, note in survived:
            print(f"  - {mutant_id}: {note}")
    return 0 if killed >= 18 else 1


if __name__ == "__main__":
    raise SystemExit(main())
