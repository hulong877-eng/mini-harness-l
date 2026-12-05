"""Web 前端的端到端测试：开真服务、真发一句、真点审批、真回放。

这四条曾经全是坏的（Path 序列化 / subject_of 导入 / session_id 顺序 / 回放为空），
而每一次"curl 一下返回 200"都看不出来。所以这里必须走完整条链路。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from mini_harness import LLMResponse, MockLLM, ToolCall
from mini_harness.webui import Handler, Hub, Settings


class WebUiEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        import os

        self.dir = Path(tempfile.mkdtemp(prefix="mh-webui-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        # 绝不能碰用户的真实配置：测试里的 /api/config 会落盘
        self._old_cfg = os.environ.get("MINI_WEBUI_CONFIG")
        os.environ["MINI_WEBUI_CONFIG"] = str(self.dir / "webui.json")
        self.addCleanup(self._restore_cfg)

        (self.dir / "note.txt").write_text("原始内容\n", encoding="utf-8")

        # 脚本化模型：第一轮要写文件（触发审批），第二轮直接回话
        script = [
            LLMResponse(
                tool_calls=[
                    ToolCall("c1", "write", {"path": "out.txt", "content": "hello\n"})
                ]
            ),
            LLMResponse(text="写好了"),
        ]
        self.hub = Hub(
            Settings(workspace=str(self.dir), api_key="sk-test", preset="workspace"),
            llm=MockLLM(script),
        )
        handler = type("H", (Handler,), {"hub": self.hub})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _restore_cfg(self) -> None:
        import os

        if self._old_cfg is None:
            os.environ.pop("MINI_WEBUI_CONFIG", None)
        else:
            os.environ["MINI_WEBUI_CONFIG"] = self._old_cfg

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        try:
            self.hub.agent.close()
        except Exception:  # noqa: BLE001
            pass

    # ---------- helpers ----------

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
            return json.loads(r.read())

    def _post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def _wait(self, predicate, timeout: float = 10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        return None

    # ---------- 测试 ----------

    def test_status_is_valid_json(self):
        status = self._get("/api/status")
        self.assertEqual(Path(status["workspace"]).resolve(), self.dir.resolve())
        self.assertIn("presets", status)
        self.assertTrue(status["models"])

    def test_full_loop_send_approve_replay(self):
        self.assertTrue(self._post("/api/send", {"text": "写个文件"})["ok"])

        # 1) 必须出现审批事件，且带完整参数（不是只有工具名）
        approval = self._wait(
            lambda: next(
                (e for e in self._get("/api/events?since=0")["events"] if e["kind"] == "approval"),
                None,
            )
        )
        self.assertIsNotNone(approval, "没有弹出审批")
        self.assertEqual(approval["tool"], "write")
        self.assertEqual(approval["arguments"]["path"], "out.txt")
        self.assertIn(approval["risk"], {"write", "exec", "danger", "read"})

        # 2) 允许后文件必须真的写出来，并且回合结束
        self.assertTrue(self._post("/api/approve", {"id": approval["id"], "outcome": "allowed-once"})["ok"])
        done = self._wait(
            lambda: next(
                (e for e in self._get("/api/events?since=0")["events"] if e["kind"] == "done"),
                None,
            )
        )
        self.assertIsNotNone(done, "回合没有结束")
        self.assertEqual((self.dir / "out.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertIsInstance(done["trace"], list)

        # 3) 会话必须落在 sessions/<id>/ 下，且能回放
        sessions = self._get("/api/sessions")["sessions"]
        self.assertTrue(sessions, "会话列表为空")
        replay = self._get(f"/api/session?id={sessions[0]['id']}")["events"]
        self.assertTrue(replay, "回放为空")
        kinds = {event["kind"] for event in replay}
        self.assertIn("user", kinds)
        self.assertIn("notice", kinds)

    def test_reject_keeps_file_untouched(self):
        self._post("/api/send", {"text": "写个文件"})
        approval = self._wait(
            lambda: next(
                (e for e in self._get("/api/events?since=0")["events"] if e["kind"] == "approval"),
                None,
            )
        )
        self.assertIsNotNone(approval)
        self._post("/api/approve", {"id": approval["id"], "outcome": "rejected"})
        self._wait(
            lambda: any(
                e["kind"] == "done" for e in self._get("/api/events?since=0")["events"]
            )
        )
        self.assertFalse((self.dir / "out.txt").exists(), "拒绝之后不该写文件")

    def test_config_switch_changes_preset(self):
        self.assertTrue(self._post("/api/config", {"preset": "readonly"})["ok"])
        self.assertEqual(self._get("/api/status")["preset"], "readonly")

    def test_unknown_session_id_is_empty_not_error(self):
        self.assertEqual(self._get("/api/session?id=../etc")["events"], [])


    def test_empty_session_is_titled_new_session(self):
        """新建的会话没有内容时，标题必须是"新会话"，不能是空。"""
        sessions = self._get("/api/sessions")["sessions"]
        self.assertTrue(sessions)
        self.assertEqual(sessions[0]["title"], "新会话")
        self.assertIn("rel", sessions[0])

    def test_title_becomes_first_message(self):
        """发一句话之后，标题从"新会话"变成那句话。"""
        self._post("/api/send", {"text": "这句话应该成为标题"})
        deadline = time.time() + 20
        while time.time() < deadline:
            sessions = self._get("/api/sessions")["sessions"]
            if sessions and sessions[0]["title"] == "这句话应该成为标题":
                return
            time.sleep(0.1)
        self.fail("标题没有更新：" + str(sessions[0]["title"]))


    def test_blank_session_is_reused_not_duplicated(self):
        """DSH 的规则：target 还是空白就复用，不能点一次多一个空会话。"""
        before = len(self._get("/api/sessions")["sessions"])
        first = self._post("/api/newsession", {})
        second = self._post("/api/newsession", {})
        self.assertTrue(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["session"], second["session"])
        self.assertEqual(len(self._get("/api/sessions")["sessions"]), before, "不该新增会话")

    def test_new_session_after_a_message_creates_another(self):
        """已经开始过的会话不能被"新会话"复用，必须真的新建。"""
        self._post("/api/send", {"text": "这句话让会话不再是空白"})
        deadline = time.time() + 20
        while time.time() < deadline:
            if any(
                s["title"] == "这句话让会话不再是空白"
                for s in self._get("/api/sessions")["sessions"]
            ):
                break
            time.sleep(0.1)
        old = self._get("/api/status")["session"]
        result = self._post("/api/newsession", {})
        self.assertFalse(result["reused"])
        self.assertNotEqual(result["session"], old)


    def test_rename_pin_archive_roundtrip(self):
        """标题/置顶/归档都写进日志，读回来必须一致（DSH 用事件存这些）。"""
        sid = self._get("/api/status")["session"]
        self._post("/api/session/meta", {"id": sid, "title": "改过的名字"})
        row = next(r for r in self._get("/api/sessions")["sessions"] if r["id"] == sid)
        self.assertEqual(row["title"], "改过的名字")

        self._post("/api/session/meta", {"id": sid, "pinned": True})
        row = next(r for r in self._get("/api/sessions")["sessions"] if r["id"] == sid)
        self.assertTrue(row["pinned"])

        self._post("/api/session/meta", {"id": sid, "archived": True})
        row = next(r for r in self._get("/api/sessions")["sessions"] if r["id"] == sid)
        self.assertTrue(row["archived"])

        meta = self._get(f"/api/session/meta?id={sid}")
        self.assertEqual(meta["title"], "改过的名字")
        self.assertTrue(meta["archived"])

    def test_archived_session_refuses_new_prompt(self):
        """对齐 DSH 的 ArchivedSessionGate：归档后不接受新 prompt。"""
        sid = self._get("/api/status")["session"]
        self._post("/api/session/meta", {"id": sid, "archived": True})
        import urllib.error

        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._post("/api/send", {"text": "归档了还能说话吗"})
        self.assertEqual(caught.exception.code, 409)

        # 取消归档后恢复
        self._post("/api/session/meta", {"id": sid, "archived": False})
        self.assertTrue(self._post("/api/send", {"text": "现在可以了"})["ok"])

    def test_page_is_served(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
            html = r.read().decode()
        self.assertIn("mini-harness", html)
        self.assertIn("api/events", html)


class UiConfigPersistenceTests(unittest.TestCase):
    """界面配置必须能跨重启：工作区固定在文件里，而不是命令行参数。"""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-uicfg-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        self.cfg = self.dir / "webui.json"
        import os

        self._old = os.environ.get("MINI_WEBUI_CONFIG")
        os.environ["MINI_WEBUI_CONFIG"] = str(self.cfg)
        import importlib

        import mini_harness.webui as webui

        self.webui = importlib.reload(webui)

    def tearDown(self) -> None:
        import os

        if self._old is None:
            os.environ.pop("MINI_WEBUI_CONFIG", None)
        else:
            os.environ["MINI_WEBUI_CONFIG"] = self._old
        import importlib

        import mini_harness.webui as webui

        importlib.reload(webui)

    def test_roundtrip(self):
        self.webui.save_ui_config({"workspace": r"F:\miniagent\workspace", "model": "m"})
        self.assertEqual(
            self.webui.load_ui_config()["workspace"], r"F:\miniagent\workspace"
        )

    def test_bom_is_tolerated(self):
        # PowerShell 的 UTF8 会写 BOM；读失败过一次，必须钉住
        self.cfg.write_bytes(
            '\ufeff{"workspace": "F:\\\\miniagent\\\\workspace"}'.encode("utf-8")
        )
        self.assertEqual(
            self.webui.load_ui_config()["workspace"], r"F:\miniagent\workspace"
        )

    def test_missing_file_is_empty_not_crash(self):
        self.assertEqual(self.webui.load_ui_config(), {})


if __name__ == "__main__":
    unittest.main()
