"""本地 Web 前端 v2：工作区/模型/强度/密钥/会话/执行过程/权限档位。

对齐 DSH 的权限模型（读它的 dsh-permission-presets 得到）：
**preset = 沙箱档位 + 审批策略** 一起切，用户选一个名字，底下两个旋钮同时变。
本项目没有真沙箱，所以档位映射到 bash_policy + 审批策略，并在 UI 里写明这点。

零第三方依赖：http.server + 轮询。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import Config, build_agent
from .approval import ApprovalRequest
from .runtime import OpenAICompatLLM

# 界面配置落盘：重启后回到同一个工作区/模型/档位
# 可用环境变量指向别的文件（测试用，避免动用户真实配置）
def config_path() -> Path:
    override = os.environ.get("MINI_WEBUI_CONFIG")
    return Path(override) if override else (Path.home() / ".mini-harness" / "webui.json")
DEFAULT_WORKSPACE = Path(r"F:\miniagent\workspace")


def load_ui_config() -> dict:
    try:
        # PowerShell 的 UTF8 会带 BOM，必须用 utf-8-sig，否则静默读失败
        return json.loads(config_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def save_ui_config(data: dict) -> None:
    try:
        target = config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


DEFAULT_MODELS = ["deepseek-flash", "deepseek-chat", "deepseek-v4-pro"]
EFFORTS = ["", "low", "medium", "high"]

# 名字 → (bash_policy, 审批策略, 说明)。对应 DSH 的 permission presets。
PRESETS: dict[str, dict[str, str]] = {
    "readonly": {
        "bash_policy": "readonly",
        "approval": "ask",
        "label": "只读（命令只能读，写文件每次问）",
    },
    "workspace": {
        "bash_policy": "workspace",
        "approval": "ask",
        "label": "工作区可写（每次问）",
    },
    "full": {
        "bash_policy": "full",
        "approval": "ask",
        "label": "完全访问（仍每次问）",
    },
    "danger": {
        "bash_policy": "full",
        "approval": "never",
        "label": "危险：完全访问 + 不再询问",
    },
}


@dataclass
class Settings:
    workspace: str = ""
    model: str = "deepseek-flash"
    effort: str = ""
    api_key: str = ""
    preset: str = "workspace"
    session_id: str | None = None


@dataclass
class PendingApproval:
    request: ApprovalRequest
    settled: threading.Event = field(default_factory=threading.Event)
    outcome: str | None = None


class Hub:
    def __init__(self, settings: Settings, llm: Any = None) -> None:
        self.injected_llm = llm
        self.settings = settings
        self.lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self.busy = False
        self.pending: PendingApproval | None = None
        self.pending_ask: dict[str, Any] | None = None
        self.ask_result: str | None = None
        self.ask_settled = threading.Event()
        self.agent = None
        self.runner = None
        self._build()

    # ---------- 装配 ----------

    def _build(self) -> None:
        preset = PRESETS.get(self.settings.preset, PRESETS["workspace"])
        config = Config.from_env(Path(self.settings.workspace), arm=None)
        config.model = self.settings.model
        config.workspace = Path(self.settings.workspace)
        config.bash_policy_override = preset["bash_policy"]
        # 流式：端点实测 0.9s 内就有增量；之前"卡住"是 capture 扫盘，不是流式
        config.stream = True
        llm = self.injected_llm
        if llm is None and self.settings.api_key:
            llm = OpenAICompatLLM(
                base_url=config.base_url,
                api_key=self.settings.api_key,
                model=self.settings.model,
                reasoning_effort=self.settings.effort or None,
            )
        if not self.settings.session_id:
            # 复用最近一个空白会话，别每次重启都造一个新的
            self.settings.session_id = (
                latest_blank_session(Path(self.settings.workspace)) or _session_id()
            )
        agent = build_agent(
            config,
            llm=llm,
            session_id=self.settings.session_id,
            on_text=self._on_text,
            answerer=self._answerer,
            asker=self._asker,
            approval_policy=preset["approval"],
        )
        self.config = config
        self.agent = agent
        self.session_id = self.settings.session_id
        self.push("hello", {"session": self.session_id})

    # ---------- 并发任务 ----------

    def _ensure_runner(self):
        if self.runner is not None:
            return self.runner
        from .task_runner import TaskRunner

        self.runner = TaskRunner(self.config, workers=2)
        return self.runner

    def submit_task(self, prompt: str) -> dict:
        runner = self._ensure_runner()
        handle = runner.submit(prompt)
        self.push("notice", {"text": f"后台任务已提交：{handle.id}"})
        return handle.as_dict()

    def list_tasks(self) -> list[dict]:
        return [h.as_dict() for h in self._ensure_runner().list()]

    def cancel_task(self, task_id: str) -> bool:
        return self._ensure_runner().cancel(task_id)

    def rebuild(self, **changes) -> None:
        for key, value in changes.items():
            if hasattr(self.settings, key) and value is not None:
                setattr(self.settings, key, value)
        old = self.agent
        if self.runner is not None:
            try:
                self.runner.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self.runner = None
        self._build()
        if old is not None:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
        save_ui_config(
            {
                "workspace": self.settings.workspace,
                "model": self.settings.model,
                "effort": self.settings.effort,
                "preset": self.settings.preset,
            }
        )
        self.push("notice", {"text": "已切换到 " + str(self.settings.workspace)})

    # ---------- 事件 ----------

    def push(self, kind: str, payload: dict | None = None) -> None:
        with self.lock:
            self.events.append(
                {"seq": len(self.events), "kind": kind, "ts": time.time(), **(payload or {})}
            )

    def since(self, cursor: int) -> dict:
        with self.lock:
            return {
                "events": self.events[cursor:],
                "next": len(self.events),
                "busy": self.busy,
            }

    # ---------- 回调 ----------

    def _on_text(self, piece: str) -> None:
        self._streamed = True
        self.push("delta", {"text": piece})

    def _answerer(self, request: ApprovalRequest) -> str:
        from .settings import subject_of

        pending = PendingApproval(request=request)
        self.pending = pending
        subject = subject_of(request.tool_name, request.arguments)
        self.push(
            "approval",
            {
                "id": request.request_id,
                "tool": request.tool_name,
                "subject": subject,
                "reason": request.reason,
                # 审批卡要把"到底会执行什么"完整摊开
                "arguments": request.arguments,
                "risk": _risk_of(request.tool_name, request.arguments),
            },
        )
        # 30 分钟：审批卡必须等到人回答；短超时会让人以为"被跳过了"
        pending.settled.wait(timeout=1800)
        self.pending = None
        return pending.outcome or "cancelled"

    def _asker(self, question: str, options: list[str]) -> str | None:
        self.ask_result = None
        self.ask_settled.clear()
        self.pending_ask = {"question": question, "options": options}
        self.push("ask", {"question": question, "options": options})
        self.ask_settled.wait(timeout=1800)
        self.pending_ask = None
        return self.ask_result

    def resolve_approval(self, request_id: str, outcome: str) -> bool:
        pending = self.pending
        if pending is None or pending.request.request_id != request_id:
            return False
        pending.outcome = outcome
        pending.settled.set()
        self.push("approval_done", {"id": request_id, "outcome": outcome})
        return True

    def stop(self) -> bool:
        """用户点"停止"：先把挂起的审批按拒绝处理，再让循环中止。"""
        pending = self.pending
        if pending is not None:
            pending.outcome = "rejected"
            pending.settled.set()
            self.push("approval_done", {"id": pending.request.request_id, "outcome": "rejected"})
        if self.pending_ask is not None:
            self.ask_settled.set()
        try:
            self.agent.cancel()
        except Exception:  # noqa: BLE001
            return False
        self.push("notice", {"text": "已请求停止当前任务"})
        return True

    def resolve_ask(self, text: str) -> bool:
        if self.pending_ask is None:
            return False
        self.ask_result = text
        self.ask_settled.set()
        return True

    # ---------- 对话 ----------

    def send(self, text: str) -> bool:
        meta = session_meta(Path(self.settings.workspace), self.session_id or "")
        if meta.get("archived"):
            # 对齐 DSH 的 ArchivedSessionGate：归档会话拒绝新 prompt
            self.push("notice", {"text": "这个会话已归档，先取消归档再继续"})
            return False
        with self.lock:
            if self.busy:
                return False
            self.busy = True
        self._streamed = False
        self.push("user", {"text": text})
        threading.Thread(target=self._run, args=(text,), daemon=True).start()
        return True

    def _run(self, text: str) -> None:
        try:
            result = self.agent.run_turn(text)
            if result.final_text and not getattr(self, "_streamed", False):
                self.push("delta", {"text": result.final_text})
            self.push(
                "done",
                {
                    "reason": result.reason,
                    "steps": result.steps,
                    "prompt_tokens": result.prompt_tokens,
                    "completion_tokens": result.completion_tokens,
                    "trace": self._trace_tail(),
                },
            )
        except Exception as exc:  # noqa: BLE001
            self.push("error", {"message": f"{type(exc).__name__}: {exc}"})
        finally:
            with self.lock:
                self.busy = False

    def _trace_tail(self, limit: int = 40) -> list[dict]:
        rows: list[dict] = []
        try:
            for record in getattr(self.agent.tracer, "records", [])[-limit:]:
                if record.get("kind") == "step":
                    rows.append(
                        {
                            "step": record.get("step"),
                            "tools": [
                                {"name": t.get("name"), "ms": t.get("ms"), "ok": t.get("ok")}
                                for t in (record.get("tools") or [])
                            ],
                            "prompt": record.get("prompt_tokens_api"),
                            "llm_ms": record.get("llm_ms"),
                            "approvals": record.get("approvals"),
                            "compaction": record.get("compaction"),
                        }
                    )
        except Exception:  # noqa: BLE001
            return []
        return rows

    def command(self, name: str) -> str:
        if name == "compact":
            result = self.agent.compactor.compact_if_needed("manual")
            self.push("notice", {"text": f"压缩：{result}" if result else "无需压缩"})
            return "ok"
        if name == "plan":
            self.agent.services.plan.awaiting = True
            self.push("notice", {"text": "已进入计划模式（只读），用 /ok 批准"})
            return "ok"
        if name == "ok":
            self.agent.services.plan.approved = True
            self.agent.services.plan.awaiting = False
            self.push("notice", {"text": "计划已批准，恢复可写"})
            return "ok"
        return "unknown"


def _session_id() -> str:
    # 只精确到秒会撞 id：同一秒连点两次"新会话"会建出同一个 id（测试抓到过）
    import uuid

    return time.strftime("s%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def _risk_of(tool: str, arguments: dict | None) -> str:
    """给审批卡一个风险标签：让用户一眼看出这是"读"还是"会改盘"。"""
    from .plan import tool_is_write

    args = arguments or {}
    if tool in {"bash", "bash_bg"}:
        command = str(args.get("command") or "")
        dangerous = ("rm ", "del ", "format", "shutdown", "git push", ">", "Remove-Item")
        return "danger" if any(token in command for token in dangerous) else "exec"
    return "write" if tool_is_write(tool, args) else "read"


def read_session(workspace: Path, session: str) -> list[dict]:
    """回放：普通日志读不到就回退到归档 gz。"""
    """把一次会话的日志投影成前端能渲染的事件流（只读回放）。"""
    if not session or "/" in session or "\\" in session or ".." in session:
        return []
    log = Path(workspace) / ".mini-harness" / "sessions" / session / "session.jsonl"
    if log.is_file():
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
    else:
        from .archive import read_archived

        try:
            text = read_archived(Path(workspace), session)
        except (OSError, ValueError):
            return []
    rows: list[dict] = []
    try:
        if True:
            for line in text.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("type")
                payload = event.get("payload") or {}
                ts = event.get("ts")
                if kind == "user_message":
                    rows.append({"kind": "user", "ts": ts, "text": str(payload.get("text") or "")})
                elif kind == "assistant_message":
                    if payload.get("text"):
                        rows.append({"kind": "delta", "ts": ts, "text": str(payload["text"])})
                    for call in payload.get("tool_calls") or []:
                        rows.append(
                            {
                                "kind": "tool",
                                "ts": ts,
                                "name": call.get("name"),
                                "arguments": call.get("arguments"),
                            }
                        )
                elif kind == "tool_result":
                    rows.append(
                        {
                            "kind": "tool_result",
                            "ts": ts,
                            "name": payload.get("name"),
                            "content": str(payload.get("content") or "")[:800],
                            "is_error": bool(payload.get("is_error")),
                        }
                    )
                elif kind == "turn_end":
                    rows.append(
                        {
                            "kind": "notice",
                            "ts": ts,
                            "text": f"回合结束：{payload.get('reason')} · {payload.get('steps')} 步",
                        }
                    )
                elif kind == "compaction_summary":
                    rows.append({"kind": "notice", "text": "— 发生了一次上下文压缩 —"})
    except OSError:
        return []
    return rows


def session_meta(workspace: Path, session: str) -> dict:
    """标题/置顶/归档都存在日志里（session_meta 事件），最后一条生效。"""
    meta: dict = {}
    if not session:
        return meta
    log = Path(workspace) / ".mini-harness" / "sessions" / session / "session.jsonl"
    if not log.is_file():
        return meta
    try:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"session_attribute"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") != "session_attribute":
                continue
            payload = event.get("payload") or {}
            meta[str(payload.get("key"))] = payload.get("value")
    except OSError:
        return meta
    return meta


def append_session_meta(workspace: Path, session: str, key: str, value) -> bool:
    """写一条 session_meta 事件（只追加，不改历史）。"""
    if not session:
        return False
    path = Path(workspace) / ".mini-harness" / "sessions" / session / "session.jsonl"
    if not path.parent.is_dir():
        return False
    from .log import LogStore

    log = LogStore(path, repair_on_open=False)
    log.append("session_attribute", {"key": key, "value": value})
    return True


def session_blank(workspace: Path, session: str) -> bool:
    """"空白" = 还没开始过任何一轮（没有 user_message）。DSH 会复用这种会话。"""
    if not session:
        return True
    log = Path(workspace) / ".mini-harness" / "sessions" / session / "session.jsonl"
    if not log.is_file():
        return True
    try:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"user_message"' in line:
                return False
    except OSError:
        return True
    return True


def latest_blank_session(workspace: Path) -> str | None:
    root = Path(workspace) / ".mini-harness" / "sessions"
    if not root.is_dir():
        return None
    for entry in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if session_blank(workspace, entry.name):
            return entry.name
    return None


def _rel_time(stamp: float) -> str:
    """会话列表里的相对时间，跟 DSH 一样用"刚刚 / N 分钟前"。"""
    delta = max(0.0, time.time() - stamp)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400:
        return f"{int(delta // 3600)} 小时前"
    return f"{int(delta // 86400)} 天前"


def list_sessions(workspace: Path) -> list[dict]:
    root = Path(workspace) / ".mini-harness" / "sessions"
    if not root.is_dir():
        return []
    rows = []
    for entry in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:200]:
        log = entry / "session.jsonl"
        archived = None
        if not log.is_file():
            from .archive import archived_meta

            archived = archived_meta(Path(workspace), entry.name)
            if archived is None:
                continue  # 目录里既没日志也没归档：跳过
        preview = ""
        source_text = ""
        if archived is not None:
            try:
                from .archive import read_archived

                source_text = read_archived(Path(workspace), entry.name)
            except (OSError, ValueError):
                source_text = ""
        try:
            lines = source_text.splitlines() if archived is not None else log.open(
                encoding="utf-8", errors="replace"
            )
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "user_message":
                    preview = str((event.get("payload") or {}).get("text") or "")[:60]
                    break
        except OSError:
            pass
        mtime = entry.stat().st_mtime
        meta = session_meta(workspace, entry.name)
        title = str(meta.get("title") or preview or "新会话")
        rows.append(
            {
                "id": entry.name,
                "title": title,
                "blank": not preview,
                "preview": preview,
                "pinned": bool(meta.get("pinned")),
                "archived": bool(meta.get("archived")),
                "mtime": mtime,
                "rel": _rel_time(mtime),
            }
        )
    return rows


PAGE = Path(__file__).with_name("webui_page.html").read_text(encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    hub: Hub

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        for encoding in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                return json.loads(raw.decode(encoding))
            except (UnicodeDecodeError, ValueError):
                continue
        return {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/events":
            cursor = int(parse_qs(parsed.query).get("since", ["0"])[0] or 0)
            self._json(self.hub.since(cursor))
            return
        if parsed.path == "/api/status":
            self._json(
                {
                    "workspace": self.hub.settings.workspace,
                    "model": self.hub.settings.model,
                    "effort": self.hub.settings.effort,
                    "preset": self.hub.settings.preset,
                    "session": self.hub.session_id,
                    "busy": self.hub.busy,
                    "models": DEFAULT_MODELS,
                    "efforts": EFFORTS,
                    "presets": {
                        name: info["label"] for name, info in PRESETS.items()
                    },
                    "has_key": bool(self.hub.settings.api_key),
                    "running_tasks": sum(
                        1 for t in self.hub.list_tasks() if t["status"] == "running"
                    ),
                }
            )
            return
        if parsed.path == "/api/session/meta":
            query = parse_qs(parsed.query)
            session = (query.get("id") or [""])[0]
            self._json(session_meta(Path(self.hub.settings.workspace), session))
            return
        if parsed.path == "/api/tasks":
            self._json({"tasks": self.hub.list_tasks()})
            return
        if parsed.path == "/api/session":
            session = parse_qs(parsed.query).get("id", [""])[0]
            self._json({"events": read_session(Path(self.hub.settings.workspace), session)})
            return
        if parsed.path == "/api/memory":
            store = self.hub.agent.memory.doc
            store.load()
            stats = store.stats()
            notes = []
            for note in store.recall("", limit=200):
                notes.append(
                    {
                        "id": note.id,
                        "text": note.text,
                        "pinned": note.pinned,
                        "ttl": note.ttl,
                        "count": note.count,
                        "updated": note.updated,
                    }
                )
            self._json({"notes": notes, "stats": stats})
            return
        if parsed.path == "/api/sessions":
            self._json({"sessions": list_sessions(Path(self.hub.settings.workspace))})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        payload = self._read_json()
        if parsed.path == "/api/send":
            text = str(payload.get("text") or "").strip()
            if not text:
                self._json({"error": "empty"}, 400)
                return
            ok = self.hub.send(text)
            self._json({"ok": ok}, 200 if ok else 409)
            return
        if parsed.path == "/api/config":
            try:
                self.hub.rebuild(
                    workspace=payload.get("workspace") or None,
                    model=payload.get("model") or None,
                    effort=payload.get("effort"),
                    api_key=payload.get("api_key") or None,
                    preset=payload.get("preset") or None,
                )
            except Exception as exc:  # noqa: BLE001
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 400)
                return
            self._json({"ok": True})
            return
        if parsed.path == "/api/session/meta":
            workspace = Path(self.hub.settings.workspace)
            session = str(payload.get("id") or "")
            changed = {}
            for key in ("title", "pinned", "archived"):
                if key in payload:
                    append_session_meta(workspace, session, key, payload[key])
                    changed[key] = payload[key]
            if not changed:
                self._json({"error": "nothing to change"}, 400)
                return
            if changed.get("archived") is True and session == self.hub.session_id:
                # DSH 的 ArchivedSessionGate：归档后拒绝新的 prompt
                self.hub.push("notice", {"text": "会话已归档，取消归档后才能继续对话"})
            # 重命名/置顶不该往对话里刷提示；只有归档需要一个说明
            if changed.get("archived") is True:
                self.hub.push("notice", {"text": f"会话已归档：{session}"})
            elif changed.get("archived") is False:
                self.hub.push("notice", {"text": f"会话已取消归档：{session}"})
            self._json({"ok": True, "meta": session_meta(workspace, session)})
            return
        if parsed.path == "/api/newsession":
            workspace = Path(self.hub.settings.workspace)
            if session_blank(workspace, self.hub.session_id or ""):
                # DSH 的规则：target 还是空白就复用，不再新建
                self.hub.push("notice", {"text": "已经是新会话了，直接说你想做什么"})
                self._json({"ok": True, "reused": True, "session": self.hub.session_id})
                return
            self.hub.rebuild(session_id=_session_id())
            self._json({"ok": True, "reused": False, "session": self.hub.session_id})
            return
        if parsed.path == "/api/memory":
            text = str(payload.get("text") or "").strip()
            if not text:
                self._json({"error": "empty"}, 400)
                return
            store = self.hub.agent.memory.doc
            try:
                note = store.upsert_note(
                    text, ttl=str(payload.get("ttl") or "never"), pinned=bool(payload.get("pinned"))
                )
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            self.hub.push("notice", {"text": f"已记住：{note.text[:40]}"})
            self._json({"ok": True, "id": note.id})
            return
        if parsed.path == "/api/tasks":
            prompt = str(payload.get("prompt") or "").strip()
            if not prompt:
                self._json({"error": "empty"}, 400)
                return
            try:
                task = self.hub.submit_task(prompt)
            except Exception as exc:  # noqa: BLE001
                self._json({"error": str(exc)}, 400)
                return
            self._json({"ok": True, "task": task})
            return
        if parsed.path == "/api/tasks/cancel":
            ok = self.hub.cancel_task(str(payload.get("id") or ""))
            self._json({"ok": ok}, 200 if ok else 409)
            return
        if parsed.path == "/api/stop":
            self._json({"ok": self.hub.stop()})
            return
        if parsed.path == "/api/approve":
            ok = self.hub.resolve_approval(
                str(payload.get("id") or ""), str(payload.get("outcome") or "rejected")
            )
            self._json({"ok": ok}, 200 if ok else 409)
            return
        if parsed.path == "/api/answer":
            ok = self.hub.resolve_ask(str(payload.get("text") or ""))
            self._json({"ok": ok}, 200 if ok else 409)
            return
        if parsed.path == "/api/command":
            name = str(payload.get("name") or "")
            if name not in {"plan", "ok", "compact"}:
                self._json({"error": "unknown command"}, 400)
                return
            self.hub.command(name)
            self._json({"ok": True})
            return
        self._json({"error": "not found"}, 404)


def serve(
    workspace: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8777,
    model: str | None = None,
    arm: str | None = None,
) -> int:
    saved = load_ui_config()
    chosen = Path(saved.get("workspace") or workspace or DEFAULT_WORKSPACE)
    if not chosen.is_dir():
        chosen.mkdir(parents=True, exist_ok=True)
    workspace = chosen
    config = Config.from_env(Path(workspace), arm=arm)
    if not config.api_key:
        print("缺少 MINI_API_KEY", flush=True)
        return 2
    settings = Settings(
        workspace=str(Path(workspace).resolve()),
        model=model or saved.get("model") or config.model,
        effort=saved.get("effort") or "",
        preset=saved.get("preset") or "workspace",
        api_key=config.api_key,
    )
    hub = Hub(settings)
    handler = type("BoundHandler", (Handler,), {"hub": hub})
    server = ThreadingHTTPServer((host, port), handler)
    print(f"mini-harness web → http://{host}:{port}  (workspace={settings.workspace})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if hub.runner is not None:
            try:
                hub.runner.shutdown()
            except Exception:  # noqa: BLE001
                pass
        if hub.agent is not None:
            hub.agent.close()
    return 0
