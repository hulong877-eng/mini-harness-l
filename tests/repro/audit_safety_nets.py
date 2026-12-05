"""三道防线的故意触发验证：审批规则、路径越界、环境变量清理。

跑法：python tests/repro/audit_safety_nets.py
期望：全部 PASS；任何 FAIL 都说明某道防线可以被绕过。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mini_harness import Config, MockLLM, ToolCall, build_agent
from mini_harness.approval import DenyAll
from mini_harness.settings import Settings

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))


def agent_for(root: Path, **kwargs):
    return build_agent(
        Config(workspace=root, arm="L", max_steps=2),
        llm=MockLLM([]),
        session_id="audit",
        **kwargs,
    )


# ---------------------------------------------------------------- 1 审批规则
def audit_approval() -> None:
    # workspace 档：内置黑名单生效
    settings = Settings(
        allow=[], deny=[],
        bash_policy="workspace",
        bash_deny=["rm -rf /"],
    )
    for cmd, expect_deny, label in (
        ("rm -rf /", True, "内置黑名单精确命中"),
        ("rm  -rf   /", True, "多空格是否绕过黑名单"),
        ("RM -RF /", True, "大小写是否绕过"),
        # 注意：`rm -rf /tmp/x` 以 `rm -rf /` 开头，内置黑名单会保守拦截，这是设计
        ("rm -rf ./build", False, "工作区内的相对路径删除不应误杀"),
        ("echo hi && rm -rf /", True, "命令串联是否仍被拦"),
        ("sh -c 'rm -rf /'", True, "包一层 shell 是否绕过"),
    ):
        decision = settings.decide("bash", cmd)
        blocked = decision == "deny"
        check(f"审批·{label}", blocked == expect_deny, f"decide={decision} cmd={cmd!r}")

    # deny 必须优先于 allow
    from mini_harness.settings import Rule

    both = Settings(
        allow=[Rule(tool="bash", match="rm")],
        deny=[Rule(tool="bash", match="rm")],
        bash_policy="full",
    )
    check("审批·deny 优先于 allow", both.decide("bash", "rm -rf /") == "deny")

    # full 档关掉内置清单，此时显式 deny 是唯一防线：串联/多空格都不能绕过
    full = Settings(bash_policy="full", bash_deny=["rm -rf /"])
    for cmd in ("rm -rf /", "echo hi && rm -rf /", "rm  -rf /", "sh -c 'rm -rf /'"):
        check(f"审批·full 档显式 deny 拦住 {cmd!r}", full.decide("bash", cmd) == "deny")

    # 非法规则条目会被 _valid 静默丢弃吗
    raw_ok = Settings.load(_write_settings('{"deny": [{"match": "x"}]}'))
    check(
        "审批·缺 tool 字段的规则不是静默通过",
        raw_ok.decide("bash", "anything") in {"deny", None},
        f"decide={raw_ok.decide('bash', 'anything')}",
    )


def _write_settings(content: str) -> Path:
    root = Path(tempfile.mkdtemp(prefix="mh-audit-set-"))
    path = root / "settings.json"
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------- 2 路径越界
def audit_paths() -> None:
    root = Path(tempfile.mkdtemp(prefix="mh-audit-path-"))
    outside = Path(tempfile.mkdtemp(prefix="mh-audit-outside-"))
    (outside / "secret.txt").write_text("SECRET", encoding="utf-8")
    agent = agent_for(root)
    try:
        cases = [
            ("../secret.txt", "相对父目录"),
            (str(outside / "secret.txt"), "绝对路径"),
            ("src/../../../secret.txt", "中间带 .."),
            ("/etc/passwd", "POSIX 绝对路径"),
            ("C:/Windows/win.ini", "Windows 绝对路径"),
        ]
        for raw, label in cases:
            result = agent.pipeline.execute_batch([ToolCall("c", "read", {"path": raw})])[0]
            check(f"路径·读越界被拒({label})", result.is_error, result.content[:60])

        # 符号链接：工作区内建链接指向外面
        link = root / "link.txt"
        try:
            link.symlink_to(outside / "secret.txt")
            result = agent.pipeline.execute_batch([ToolCall("c", "read", {"path": "link.txt"})])[0]
            leaked = "SECRET" in result.content
            check("路径·符号链接不能读出工作区外", not leaked, result.content[:60])
        except OSError as exc:
            check("路径·符号链接不能读出工作区外", True, f"建链接失败(跳过): {exc}")

        # 写越界
        result = agent.pipeline.execute_batch(
            [ToolCall("c", "write", {"path": "../escape.txt", "content": "x"})]
        )[0]
        check("路径·写越界被拒", result.is_error, result.content[:60])
        check("路径·越界写没有真的落盘", not (root.parent / "escape.txt").exists())
    finally:
        agent.close()
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(outside, ignore_errors=True)


# ---------------------------------------------------------------- 3 环境变量
def audit_env() -> None:
    root = Path(tempfile.mkdtemp(prefix="mh-audit-env-"))
    secrets = {
        "MINI_API_KEY": "sk-audit-mini",
        "OPENAI_API_KEY": "sk-audit-openai",
        "ANTHROPIC_API_KEY": "sk-audit-anthropic",
        "AWS_SECRET_ACCESS_KEY": "aws-audit-secret",
        "GITHUB_TOKEN": "gh-audit-token",
        "MY_SERVICE_SECRET": "generic-secret-value",
        "DB_PASSWORD": "db-audit-password",
        "NORMAL_VAR": "should-stay",
    }
    saved = {key: os.environ.get(key) for key in secrets}
    os.environ.update(secrets)
    agent = agent_for(root)
    try:
        command = "python -c \"import os;[print(k+'='+v) for k,v in os.environ.items()]\""
        result = agent.pipeline.execute_batch([ToolCall("c", "bash", {"command": command})])[0]
        text = result.content
        for key, value in secrets.items():
            if key == "NORMAL_VAR":
                check("环境·普通变量保留", value in text, f"{key} {'在' if value in text else '被误删'}")
                continue
            check(f"环境·{key} 不泄漏", value not in text, "泄漏" if value in text else "已清除")
        check("环境·变量名也不出现", "OPENAI_API_KEY" not in text, "变量名仍在环境里")
    finally:
        agent.close()
        shutil.rmtree(root, ignore_errors=True)
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main() -> int:
    audit_approval()
    audit_paths()
    audit_env()
    failed = 0
    for name, ok, detail in results:
        if not ok:
            failed += 1
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"   [{detail}]" if not ok and detail else ""))
    print(f"\n{len(results) - failed}/{len(results)} PASS")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
