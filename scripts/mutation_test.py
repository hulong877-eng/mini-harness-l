"""变异测试：随机改坏核心逻辑，看 463 个测试能不能抓住。

杀掉率 = 被抓到的变异数 / 总数。>70% 才算测试有牙齿。
用法：python scripts/mutation_test.py
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
PKG = REPO / "mini_harness"

# (文件, 原片段, 变体片段) —— 每处都是一个真实语义错误
MUTANTS: list[tuple[str, str, str]] = [
    # 1. 投影不校验配对 → 半截工具轮次会被放过
    ("log.py", "self._validate_pairing(blocks)", "pass  # mutated: skip pairing"),
    # 2. token 估算恒 0 → 压缩永不触发
    ("log.py", "return sum(block.tokens for block in self.derive_blocks())",
     "return 0  # mutated: estimate is zero"),
    # 3. 保留尾巴被清零 → 压缩会吃掉最近一轮
    ("compaction.py", "retain = int(self.config.threshold_tokens * ratio)",
     "retain = 0  # mutated: no retained tail"),
    # 4. 切点比较从 >= 变 > → 少压一个块
    ("compaction.py", "if shadowed_tokens >= needed:",
     "if shadowed_tokens > needed:  # mutated: strict"),
    # 5. 环检测被关 → 成环依赖会被放行
    ("tasks.py", "if self._detect_cycle(graph):", "if False:  # mutated: allow cycle"),
    # 6. claim 门禁被关 → 依赖未完成也能 claim
    ("tasks.py", "if dep is None or dep.status != \"done\":",
     "if False:  # mutated: ignore deps"),
    # 7. 重复守卫上限 +999 → 永不熔断
    ("guard.py", "if count >= self.hard_limit and self.hard_stop is None:",
     "if count >= self.hard_limit + 999 and self.hard_stop is None:  # mutated"),
    # 8. .mini-harness 写保护被关 → 审计日志可被改
    ("tools/paths.py", 'if relative.parts and relative.parts[0] == ".mini-harness":',
     "if False:  # mutated: allow audit writes"),
    # 9. 委派深度上限被关 → 允许孙 agent
    ("subagent.py", "if depth > max_depth:", "if False:  # mutated: no depth cap"),
]


def mutate(path: pathlib.Path, needle: str, replacement: str):
    text = path.read_text(encoding="utf-8")
    if needle not in text:
        return False
    path.write_text(text.replace(needle, replacement, 1), encoding="utf-8")
    return True


def run_suite() -> bool:
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=600,
    )
    return proc.returncode == 0


def main() -> None:
    originals = {
        rel: (PKG / rel).read_text(encoding="utf-8") for rel, _, _ in MUTANTS
    }
    killed = 0
    rows = []
    try:
        for rel, needle, replacement in MUTANTS:
            path = PKG / rel
            if not mutate(path, needle, replacement):
                rows.append((rel, "SKIP", "needle not found"))
                continue
            start = time.time()
            ok = run_suite()
            verdict = "survived" if ok else "KILLED"
            if not ok:
                killed += 1
            path.write_text(originals[rel], encoding="utf-8")  # 立即恢复
            rows.append((rel, verdict, f"{time.time() - start:.0f}s"))
            print(f"{verdict:9s} {rel}  ({time.time() - start:.0f}s)")
    finally:
        for rel, text in originals.items():
            (PKG / rel).write_text(text, encoding="utf-8")  # 兜底恢复

    total = sum(1 for _, v, _ in rows if v != "SKIP")
    rate = killed / total if total else 0.0
    print(f"\n杀掉率 = {killed}/{total} = {rate:.0%}")
    if rate < 0.7:
        print("警告：杀掉率低于 70%，测试可能有假绿。")
        sys.exit(1)
    print("杀掉率合格（>= 70%）")


if __name__ == "__main__":
    main()
