"""M4：权限审批（fail-closed 四元组）。

设计依据：`mini-harness-详细设计.md` M4。

唯一放行值是 `allowed-once`。以下全部视同拒绝：
  - 没有应答者
  - 应答者抛异常
  - 应答者返回值不在四元组内
  - 用户撤回

评审修正（v2）：
- B8  request_id 从日志推断，跨进程不再重复 `appr-1`
- B13(d) 删掉死的 `_session_allow` / `remember` 分支，白名单只留在 CLIAnswerer 一处
- B13(e) 会话白名单从"按工具名"改成"按工具名 + 命令/路径"，避免 `bash` 授权一次
        之后本会话任意命令全放行
"""

from __future__ import annotations

import difflib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from .log import LogStore
from .settings import Settings, subject_of

Outcome = Literal["allowed-once", "rejected", "cancelled", "unavailable"]
OUTCOMES: tuple[Outcome, ...] = ("allowed-once", "rejected", "cancelled", "unavailable")
POLICIES = ("ask", "never")


@dataclass
class ApprovalRequest:
    request_id: str
    tool_name: str
    call_id: str
    reason: str | None
    arguments: dict

    @property
    def allow_key(self) -> tuple[str, str]:
        """会话白名单的键：工具名 + 具体命令/路径，不是光看工具名。"""
        detail = self.arguments.get("command") or self.arguments.get("path") or ""
        return (self.tool_name, str(detail))


# 返回 None = 我不处理，交给下一个；返回 Outcome = 我拍板。
Answerer = Callable[[ApprovalRequest], "Outcome | None"]


class Approval:
    def __init__(
        self,
        log: LogStore,
        answerers: list[Answerer] | None = None,
        policy: str = "ask",
        decided_by: str = "answerer",
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}")
        self.log = log
        self.answerers = list(answerers or [])
        self.policy = policy
        self.decided_by = decided_by

    # ---------- 对外 ----------

    def request(
        self,
        tool_name: str,
        call_id: str,
        arguments: dict | None = None,
        reason: str | None = None,
        timeout_s: float | None = 300.0,
    ) -> Outcome:
        request = ApprovalRequest(
            request_id=self._next_request_id(),
            tool_name=tool_name,
            call_id=call_id,
            reason=reason,
            arguments=dict(arguments or {}),
        )
        self.log.append(
            "approval_asked",
            {
                "request_id": request.request_id,
                "tool_name": tool_name,
                "call_id": call_id,
                "reason": reason,
            },
        )

        if self.policy == "never":
            outcome: Outcome = "rejected"
            decided_by = "policy:never"
        else:
            outcome, decided_by = self._dispatch(request, timeout_s=timeout_s)

        self.log.append(
            "approval_decided",
            {"request_id": request.request_id, "outcome": outcome, "decided_by": decided_by},
        )
        return outcome

    @staticmethod
    def _call_answerer(answerer, request, timeout_s):
        """45-2：给应答者加超时。超时 = cancelled/timeout，而不是无限等。"""
        if not timeout_s or timeout_s <= 0:
            return answerer(request)
        box: dict = {}
        done = threading.Event()

        def run():
            try:
                box["value"] = answerer(request)
            except BaseException as exc:  # noqa: BLE001 —— 由调用方收敛
                box["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=run, name="mh-approval", daemon=True)
        thread.start()
        if not done.wait(timeout_s):
            raise TimeoutError(f"approval timed out after {timeout_s}s")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    # ---------- 内部 ----------

    def _next_request_id(self) -> str:
        """B8：从日志里接着编号，别让重启后的 appr-1 覆盖上一轮的审计对。"""
        highest = 0
        for event in self.log.events:
            if event.type != "approval_asked":
                continue
            raw = str(event.payload.get("request_id") or "")
            if not raw.startswith("appr-"):
                continue
            try:
                highest = max(highest, int(raw.split("-", 1)[1]))
            except (IndexError, ValueError):
                continue
        return f"appr-{highest + 1}"

    def _dispatch(self, request: ApprovalRequest, timeout_s: float | None = 300.0) -> tuple[Outcome, str]:
        for answerer in self.answerers:
            try:
                result = self._call_answerer(answerer, request, timeout_s)
            except TimeoutError:
                return "cancelled", "timeout"
            except Exception as exc:  # noqa: BLE001 —— 应答者异常必须收敛为拒绝
                print(f"[approval] answerer raised {exc!r}; failing closed")
                return "unavailable", "answerer-raised"
            if result is None:
                continue
            if result not in OUTCOMES:
                print(f"[approval] answerer returned illegal value {result!r}; failing closed")
                return "unavailable", "answerer-illegal"
            return result, getattr(answerer, "label", self.decided_by)
        return "unavailable", "no-answerer"


# --------------------------------------------------------------------------- #
# 内置应答者
# --------------------------------------------------------------------------- #


class AutoApprove:
    """评测与测试用：固定放行。

    注意：评测里用它是刻意的——审批不在被测范围内，固定策略才能只动一个变量。
    """

    def __call__(self, request: ApprovalRequest) -> Outcome:
        return "allowed-once"


class DenyAll:
    def __call__(self, request: ApprovalRequest) -> Outcome:
        return "rejected"


class SettingsAnswerer:
    """卡 3：settings.json 里的 deny/allow 先于人工提问生效。"""

    label = "settings"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def __call__(self, request: ApprovalRequest) -> "Outcome | None":
        decision = self.settings.decide(
            request.tool_name, subject_of(request.tool_name, request.arguments)
        )
        if decision == "deny":
            return "rejected"
        if decision == "allow":
            return "allowed-once"
        return None


def render_diff_preview(workspace: Path, request: ApprovalRequest, limit: int = 40) -> str | None:
    """write/edit 的 diff 预览：只读工具返回 None。"""
    if request.tool_name not in {"write", "edit"}:
        return None
    relative = str(request.arguments.get("path") or "")
    if not relative:
        return None
    target = Path(workspace) / relative
    before = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
    if request.tool_name == "write":
        after = str(request.arguments.get("content") or "")
    else:
        old = str(request.arguments.get("old_string") or "")
        new = str(request.arguments.get("new_string") or "")
        if not old:
            return None
        replace_all = bool(request.arguments.get("replace_all", False))
        after = before.replace(old, new) if replace_all else before.replace(old, new, 1)
    diff = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
            lineterm="",
        )
    )
    if not diff:
        return None
    shown = diff[:limit]
    body = "\n".join(shown)
    if len(diff) > limit:
        body += f"\n... ({len(diff) - limit} more of {len(diff)} diff lines)"
    return body


class CLIAnswerer:
    """交互式应答者。

    y = 仅本次；n = 拒绝；a = 本会话内"这个工具 + 这个命令/路径"全部允许；
    d = 看详情后再问一次。
    """

    def __init__(
        self,
        stream_input: Callable[[str], str] = input,
        workspace: Path | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._input = stream_input
        self._allowed: set[tuple[str, str]] = set()
        self.workspace = Path(workspace) if workspace is not None else None
        self.settings = settings

    def __call__(self, request: ApprovalRequest) -> Outcome:
        if request.allow_key in self._allowed:
            return "allowed-once"
        while True:
            print(f"\n⚠ 需要确认：{request.tool_name}")
            if request.reason:
                print(f"  理由：{request.reason}")
            if self.workspace is not None:
                preview = render_diff_preview(self.workspace, request)
                if preview:
                    print("  ---- diff ----")
                    print(preview)
                    print("  --------------")
            print(f"  参数：{self._summary(request.arguments)}")
            try:
                answer = self._input(
                    "允许？ [y] 本次  [n] 拒绝  [a] 本会话该命令/路径全部允许  [d] 详情 > "
                )
            except (EOFError, KeyboardInterrupt):
                return "cancelled"
            answer = (answer or "").strip().lower()
            if answer == "y":
                return "allowed-once"
            if answer == "n":
                return "rejected"
            if answer == "a":
                self._allowed.add(request.allow_key)
                if self.settings is not None:
                    self.settings.allow_exact(
                        request.tool_name,
                        subject_of(request.tool_name, request.arguments),
                    )
                return "allowed-once"
            if answer == "d":
                print(f"  完整参数：{request.arguments}")
                continue
            print("  请输入 y / n / a / d")

    @staticmethod
    def _summary(arguments: dict) -> str:
        detail = arguments.get("command") or arguments.get("path")
        if detail:
            return f"{detail}  （其余 {len(arguments) - 1} 个参数）"
        return str(arguments)
