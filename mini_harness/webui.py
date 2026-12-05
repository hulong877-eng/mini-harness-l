"""本地 Web 前端：一个进程、一个 workspace、浏览器里聊。

为什么不用 CLI：审批需要弹窗、流式需要实时、trace 需要可看的结构化时间线。
这些在终端里都要靠交互式输入，体验差；浏览器天然适合。

零第三方依赖：http.server + 轮询（不引 websocket/SSE 库）。

设计：
- 事件总线 `events` 只追加；页面按 since 游标轮询增量
- 同一时刻只允许一轮对话（agent 不是线程安全的），用 busy 标志挡住
- 审批：answerer 把请求推进事件流并阻塞等待 `POST /api/approve`
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import Config, build_agent
from .approval import ApprovalRequest


@dataclass
class PendingApproval:
    request: ApprovalRequest
    settled: threading.Event = field(default_factory=threading.Event)
    outcome: str | None = None


class Hub:
    """单个 workspace 的会话中枢。"""

    def __init__(self, config: Config, session_id: str | None = None) -> None:
        self.config = config
        # 先用非流式：流式在这套 OpenAI 兼容端点上曾经整轮不返回，
        # 而"先拿完整回复再推给前端"至少不会卡死。
        self.config.stream = False
        self.lock = threading.Lock()
        self.events: list[dict[str, Any]] = []
        self.busy = False
        self.pending: PendingApproval | None = None
        self.pending_ask: dict[str, Any] | None = None
        self.ask_result: str | None = None
        self.ask_settled = threading.Event()
        self.agent = build_agent(
            config,
            session_id=session_id,
            on_text=self._on_text,
            answerer=self._answerer,
            asker=self._asker,
        )
        self.session_id = session_id
        self.push(
            "hello",
            {"session": str(session_id or getattr(self.agent.log, "path", ""))},
        )

    # ---------- 事件 ----------

    def push(self, kind: str, payload: dict | None = None) -> None:
        with self.lock:
            self.events.append(
                {"seq": len(self.events), "kind": kind, "ts": time.time(), **(payload or {})}
            )

    def since(self, cursor: int) -> dict:
        with self.lock:
            chunk = self.events[cursor:]
            return {"events": chunk, "next": len(self.events), "busy": self.busy}

    # ---------- 回调 ----------

    def _on_text(self, piece: str) -> None:
        self.push("delta", {"text": piece})

    def _answerer(self, request: ApprovalRequest) -> str:
        """把审批推给前端，阻塞等用户点按钮。"""
        from .settings import subject_of

        pending = PendingApproval(request=request)
        self.pending = pending
        self.push(
            "approval",
            {
                "id": request.request_id,
                "tool": request.tool_name,
                "subject": subject_of(request.tool_name, request.arguments),
                "reason": request.reason,
            },
        )
        pending.settled.wait(timeout=300)
        self.pending = None
        return pending.outcome or "cancelled"

    def _asker(self, question: str, options: list[str]) -> str | None:
        self.ask_result = None
        self.ask_settled.clear()
        self.pending_ask = {"question": question, "options": options}
        self.push("ask", {"question": question, "options": options})
        self.ask_settled.wait(timeout=300)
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

    def resolve_ask(self, text: str) -> bool:
        if self.pending_ask is None:
            return False
        self.ask_result = text
        self.ask_settled.set()
        return True

    # ---------- 对话 ----------

    def send(self, text: str) -> bool:
        with self.lock:
            if self.busy:
                return False
            self.busy = True
        self.push("user", {"text": text})
        threading.Thread(target=self._run, args=(text,), daemon=True).start()
        return True

    def _run(self, text: str) -> None:
        try:
            result = self.agent.run_turn(text)
            if result.final_text:
                self.push("delta", {"text": result.final_text})
            self.push(
                "done",
                {
                    "reason": result.reason,
                    "steps": result.steps,
                    "prompt_tokens": result.prompt_tokens,
                    "completion_tokens": result.completion_tokens,
                    "final_text": result.final_text or "",
                },
            )
        except Exception as exc:  # noqa: BLE001 —— 任何异常都要让前端看到
            self.push("error", {"message": f"{type(exc).__name__}: {exc}"})
        finally:
            with self.lock:
                self.busy = False

    def command(self, name: str) -> str:
        """聊天窗口里的斜杠命令。"""
        if name == "compact":
            result = self.agent.compactor.compact_if_needed("manual")
            self.push("notice", {"text": f"压缩：{result}" if result else "无需压缩"})
            return "ok"
        if name == "plan":
            self.agent.services.plan.awaiting = True
            self.push("notice", {"text": "已进入计划模式（写操作会被拒绝），用 /ok 批准"})
            return "ok"
        if name == "ok":
            self.agent.services.plan.approved = True
            self.agent.services.plan.awaiting = False
            self.push("notice", {"text": "计划已批准，恢复可写"})
            return "ok"
        return "unknown"


PAGE = r"""<!doctype html>
<html lang="zh"><head>
<meta charset="utf-8"><title>mini-harness</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0f1117;--panel:#161a23;--line:#242a36;--fg:#e6e9ef;--dim:#8b93a7;--acc:#4d7cfe;--ok:#3fb950;--warn:#d29922;--err:#f85149}
*{box-sizing:border-box}
body{margin:0;font:14px/1.6 "Segoe UI","Microsoft YaHei",system-ui;background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;display:flex;gap:12px;align-items:center;padding:10px 18px;background:var(--panel);border-bottom:1px solid var(--line);z-index:5}
header b{font-weight:600}
.badge{font-size:12px;color:var(--dim);border:1px solid var(--line);padding:2px 8px;border-radius:999px}
#log{max-width:900px;margin:0 auto;padding:18px 18px 140px}
.msg{display:flex;gap:10px;margin:14px 0}
.avatar{width:26px;height:26px;border-radius:6px;flex:0 0 26px;display:grid;place-items:center;font-size:12px;background:var(--line)}
.user .avatar{background:#2b3a5c}
.body{white-space:pre-wrap;word-break:break-word;flex:1}
.tool{margin:8px 0;border:1px solid var(--line);border-radius:8px;background:#12161e}
.tool summary{cursor:pointer;padding:6px 10px;color:var(--dim);font-size:13px}
.tool pre{margin:0;padding:10px;border-top:1px solid var(--line);white-space:pre-wrap;font-size:12.5px;color:#c9d1e0}
.approval{margin:10px 0;border:1px solid var(--warn);border-radius:10px;background:#1d1a10;padding:12px}
.approval code{color:#ffd479}
.approval .row{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
button{cursor:pointer;border:1px solid var(--line);background:#1d2330;color:var(--fg);padding:6px 12px;border-radius:8px;font:inherit}
button:hover{border-color:var(--acc)}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
button.ok{border-color:var(--ok);color:var(--ok)}
button.no{border-color:var(--err);color:var(--err)}
footer{position:fixed;left:0;right:0;bottom:0;background:linear-gradient(180deg,transparent,var(--bg) 30%);padding:14px 18px}
.composer{max-width:900px;margin:0 auto;display:flex;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:8px}
textarea{flex:1;resize:none;border:0;background:transparent;color:var(--fg);font:inherit;outline:none;min-height:44px;max-height:160px}
.hint{max-width:900px;margin:6px auto 0;color:var(--dim);font-size:12px;display:flex;gap:14px;flex-wrap:wrap}
.notice{margin:8px 0;padding:6px 10px;border-left:3px solid var(--acc);color:var(--dim);font-size:13px}
.err{margin:8px 0;padding:8px 10px;border-left:3px solid var(--err);color:#ffb4ae;font-size:13px}
.spin{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--acc);animation:p 1s infinite}
@keyframes p{0%,100%{opacity:.3}50%{opacity:1}}
</style></head><body>
<header>
  <b>mini-harness</b>
  <span class="badge" id="ws"></span>
  <span class="badge" id="st">空闲</span>
  <span style="flex:1"></span>
  <button onclick="cmd('plan')">/plan</button>
  <button onclick="cmd('ok')">/ok</button>
  <button onclick="cmd('compact')">/compact</button>
</header>
<div id="log"></div>
<footer>
  <div class="composer">
    <textarea id="inp" placeholder="说点什么…（Enter 发送，Shift+Enter 换行）"></textarea>
    <button class="primary" onclick="send()">发送</button>
  </div>
  <div class="hint"><span>写文件会弹审批</span><span>/plan 只读</span><span>/ok 批准</span><span>/compact 压缩</span></div>
</footer>
<script>
let cursor=0,busy=false,cur=null;
const log=document.getElementById('log'),inp=document.getElementById('inp');
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
function scroll(){window.scrollTo(0,document.body.scrollHeight)}
function addUser(t){const m=el('div','msg user');m.append(el('div','avatar','我'));const b=el('div','body');b.textContent=t;m.append(b);log.append(m);scroll()}
function ensureAssistant(){if(cur&&cur.parentNode)return cur;const m=el('div','msg bot');m.append(el('div','avatar','AI'));const b=el('div','body');m.append(b);log.append(m);cur=b;scroll();return b}
function addTool(name,detail){const d=el('details','tool');const s=el('summary',null,'工具 '+name+(detail?' · '+detail:''));const p=el('pre',null,detail||'');d.append(s,p);log.append(d);scroll()}
function notice(t){log.append(el('div','notice',t));scroll()}
function errm(t){log.append(el('div','err',t));scroll()}
function approval(ev){
  const box=el('div','approval');
  box.append(el('div',null,'需要你确认：'));
  box.append(el('div',null,ev.tool+' '+ (ev.subject||'')));
  if(ev.reason)box.append(el('div',null,'原因：'+ev.reason));
  const row=el('div','row');
  const mk=(label,outcome,cls)=>{const b=el('button',cls,label);b.onclick=()=>{approve(ev.id,outcome);box.remove()};return b};
  row.append(mk('本次允许','allowed-once','ok'),mk('拒绝','rejected','no'),mk('本会话全允许','allowed-session'),mk('总是允许','always'));
  box.append(row);log.append(box);scroll();
}
function askBox(ev){
  const box=el('div','approval');
  box.append(el('div',null,'agent 问你：'));
  box.append(el('div',null,ev.question));
  const row=el('div','row');
  const input=el('input');input.placeholder='回答…';
  input.style.cssText='flex:1;background:#0f1117;border:1px solid #242a36;color:#e6e9ef;border-radius:8px;padding:6px 10px;font:inherit';
  const ok=el('button','primary','回答');
  ok.onclick=async()=>{await fetch('/api/answer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:input.value})});box.remove()};
  input.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();ok.click()}});
  row.append(input,ok);box.append(row);log.append(box);scroll();input.focus();
}
async function approve(id,outcome){await fetch('/api/approve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id,outcome})})}
async function send(){
  const text=inp.value.trim();if(!text||busy)return;
  inp.value='';inp.style.height='auto';
  if(text.startsWith('/')){cmd(text.slice(1));return}
  const r=await fetch('/api/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})});
  if(!r.ok)errm('当前还有一轮没结束');
}
async function cmd(name){
  const r=await fetch('/api/command',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});
  if(!r.ok)errm('命令失败');
}
async function poll(){
  try{
    const r=await fetch('/api/events?since='+cursor);const data=await r.json();
    cursor=data.next;
    document.getElementById('st').textContent=data.busy?'运行中…':'空闲';
    busy=data.busy;
    for(const ev of data.events){
      if(ev.kind==='user')addUser(ev.text);
      else if(ev.kind==='delta')ensureAssistant().textContent+=ev.text;
      else if(ev.kind==='approval'){cur=null;approval(ev)}
      else if(ev.kind==='approval_done')notice('审批：'+ev.outcome);
      else if(ev.kind==='ask')askBox(ev);
      else if(ev.kind==='notice')notice(ev.text);
      else if(ev.kind==='error')errm(ev.message);
      else if(ev.kind==='done'){cur=null;notice('完成 · '+ev.reason+' · '+ev.steps+' 步 · prompt '+ev.prompt_tokens)}
      else if(ev.kind==='hello')document.getElementById('ws').textContent=ev.session;
    }
  }catch(e){}
  setTimeout(poll,400);
}
inp.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send()}});
inp.addEventListener('input',()=>{inp.style.height='auto';inp.style.height=Math.min(inp.scrollHeight,160)+'px'});
fetch('/api/status').then(r=>r.json()).then(d=>{document.getElementById('ws').textContent=d.workspace});
poll();
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    hub: Hub

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 —— 静音访问日志
        return

    def _json(self, payload: dict, status: int = 200) -> None:
        # default=str：事件里可能有 Path 等非 JSON 类型，宁可字符串化也不要 500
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
        try:
            raw = self.rfile.read(length)
            # 有的客户端（PowerShell 5.1）不带 charset，会用 latin-1 发中文 -> 变问号
            for encoding in ("utf-8", "utf-8-sig", "latin-1"):
                try:
                    return json.loads(raw.decode(encoding))
                except (UnicodeDecodeError, ValueError):
                    continue
            return {}
        except (ValueError, UnicodeDecodeError):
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
                    "workspace": str(self.hub.config.workspace),
                    "busy": self.hub.busy,
                    "model": self.hub.config.model,
                }
            )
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


def serve(workspace: Path, *, host: str = "127.0.0.1", port: int = 8777, arm: str | None = None) -> int:
    config = Config.from_env(Path(workspace), arm=arm)
    config.stream = True
    if not config.api_key:
        print("缺少 MINI_API_KEY", flush=True)
        return 2
    hub = Hub(config)
    handler = type("BoundHandler", (Handler,), {"hub": hub})
    server = ThreadingHTTPServer((host, port), handler)
    print(f"mini-harness web → http://{host}:{port}  (workspace={config.workspace})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        hub.agent.close()
    return 0
