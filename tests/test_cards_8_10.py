"""卡 8（读前编辑）· 卡 9（引用上限）· 卡 10（后台任务）的测试。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mini_harness import ToolCall
from mini_harness.approval import Approval, AutoApprove
from mini_harness.concurrency import rmtree_retry
from mini_harness.jobs import JobManager, pid_alive
from mini_harness.log import LogStore
from mini_harness.context import MentionTooLarge, resolve_mentions
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolPipeline, default_registry


def make_pipeline(workspace: Path) -> ToolPipeline:
    log = LogStore(workspace / ".mini-harness" / "s.jsonl")
    approval = Approval(log=log, answerers=[AutoApprove()], policy="ask")
    pipeline = ToolPipeline(default_registry(detect_shell()), approval, workspace)
    pipeline.context.services.jobs = JobManager(workspace / ".mini-harness" / "jobs")
    return pipeline


class ReadBeforeEditTests(unittest.TestCase):
    def setUp(self) -> None:
        # 卡 25：mkdtemp + 显式清理顺序（先 close 再删），
        # TemporaryDirectory 的递归清理会把"没杀干净"掩盖过去。
        self.dir = Path(tempfile.mkdtemp(prefix="mh-jobs-"))
        self.addCleanup(lambda: rmtree_retry(self.dir))
        self.pipeline = make_pipeline(self.dir)
        # LIFO：close 后注册 => 先执行 close，再删目录
        self.addCleanup(lambda: self.pipeline.context.services.jobs.close(verify_workspace=True))

    def _run(self, name, arguments):
        return self.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_new_file_can_be_written_without_reading(self):
        result = self._run("write", {"path": "brand-new.txt", "content": "hi\n"})
        self.assertFalse(result.is_error, result.content)

    def test_existing_unread_file_is_refused(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        result = self._run("write", {"path": "a.py", "content": "x = 2\n"})
        self.assertTrue(result.is_error)
        self.assertIn("read it first", result.content)
        self.assertEqual((self.dir / "a.py").read_text(encoding="utf-8"), "x = 1\n")

    def test_edit_of_unread_file_is_refused(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"})
        self.assertTrue(result.is_error)
        self.assertIn("read it first", result.content)

    def test_changed_after_read_is_refused(self):
        target = self.dir / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        self.assertFalse(self._run("read", {"path": "a.py"}).is_error)
        # 外部改文件（不同大小，指纹必变）
        target.write_text("x = 1\ny = 2\n", encoding="utf-8")
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"})
        self.assertTrue(result.is_error)
        self.assertIn("changed on disk", result.content)

    def test_read_then_edit_passes(self):
        (self.dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        self.assertFalse(self._run("read", {"path": "a.py"}).is_error)
        result = self._run("edit", {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"})
        self.assertFalse(result.is_error, result.content)
        self.assertEqual((self.dir / "a.py").read_text(encoding="utf-8"), "x = 2\n")

    def test_read_then_write_passes(self):
        (self.dir / "a.py").write_text("old\n", encoding="utf-8")
        self.assertFalse(self._run("read", {"path": "a.py"}).is_error)
        result = self._run("write", {"path": "a.py", "content": "new\n"})
        self.assertFalse(result.is_error, result.content)


class RefLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        (self.dir / "src").mkdir()

    def test_single_file_over_64k_is_rejected(self):
        (self.dir / "src" / "big.py").write_text("x" * (65 * 1024), encoding="utf-8")
        with self.assertRaises(MentionTooLarge) as caught:
            resolve_mentions("看 @src/big.py", self.dir)
        self.assertIn("src/big.py", caught.exception.files)

    def test_total_over_32k_is_rejected(self):
        (self.dir / "src" / "a.py").write_text("a" * (20 * 1024), encoding="utf-8")
        (self.dir / "src" / "b.py").write_text("b" * (20 * 1024), encoding="utf-8")
        with self.assertRaises(MentionTooLarge) as caught:
            resolve_mentions("看 @src/a.py 和 @src/b.py", self.dir)
        self.assertEqual(sorted(caught.exception.files), ["src/a.py", "src/b.py"])

    def test_under_limits_works(self):
        (self.dir / "src" / "a.py").write_text("print(1)\n", encoding="utf-8")
        attachments = resolve_mentions("看 @src/a.py", self.dir)
        self.assertEqual([item.path for item in attachments], ["src/a.py"])
        self.assertIn("print(1)", attachments[0].text)


class BackgroundJobTests(unittest.TestCase):
    def setUp(self) -> None:
        # 子进程 cwd 指向这个目录，Windows 上会锁住它；清理失败不影响结论
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.pipeline = make_pipeline(self.dir)

    def _run(self, name, arguments):
        return self.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def _python(self, code: str) -> str:
        """按当前 shell 构造命令：PowerShell 调外部程序要 `&` 前缀，否则 -c 会被当参数。"""
        shell = detect_shell()
        exe = sys.executable
        if shell.name in {"powershell", "pwsh"}:
            return f'& "{exe}" -c "{code}"'
        return f'"{exe}" -c "{code}"'

    def test_bg_returns_immediately(self):
        command = self._python("import time; time.sleep(5)")
        started = time.perf_counter()
        result = self._run("bash_bg", {"command": command})
        elapsed = time.perf_counter() - started
        self.assertFalse(result.is_error, result.content)
        self.assertLess(elapsed, 1.0, "bash_bg 应当立即返回")
        self.assertIn("started job-", result.content)
        job_id = result.content.split()[1]
        self._run("job_kill", {"job_id": job_id})

    def test_job_output_is_incremental(self):
        command = self._python("import time; print('first', flush=True); time.sleep(5)")
        started = self._run("bash_bg", {"command": command})
        job_id = started.content.split()[1]
        pid = int(started.content.split("pid=")[1].split()[0])

        # 轮询直到 "first" 出现：Windows 下子进程启动慢，固定 0.8s 会偶发 miss
        deadline = time.time() + 8
        while True:
            first = self._run("job_output", {"job_id": job_id})
            if not first.is_error and "first" in first.content:
                break
            if time.time() > deadline:
                break
            time.sleep(0.1)
        self.assertFalse(first.is_error, first.content)
        self.assertIn("first", first.content)
        offset = int(first.content.split("next_offset=")[1].split()[0])

        second = self._run("job_output", {"job_id": job_id, "offset": offset})
        self.assertIn("no new output", second.content)

        self._run("job_kill", {"job_id": job_id})
        # 等进程真死再返回，避免 teardown 删临时目录时句柄还开着（WinError 32/5）
        deadline = time.time() + 5
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.05)

    def test_job_kill_actually_kills_pid(self):
        command = self._python("import time; time.sleep(30)")
        started = self._run("bash_bg", {"command": command})
        job_id = started.content.split()[1]
        pid = int(started.content.split("pid=")[1].split()[0])
        self.assertTrue(pid_alive(pid))

        killed = self._run("job_kill", {"job_id": job_id})
        self.assertFalse(killed.is_error, killed.content)
        self.assertFalse(pid_alive(pid), "kill 之后进程还活着")

    def test_job_list_shows_the_job(self):
        started = self._run("bash_bg", {"command": self._python("import time; time.sleep(5)")})
        job_id = started.content.split()[1]
        listing = self._run("job_list", {})
        self.assertIn(job_id, listing.content)
        self.assertIn("running", listing.content)
        self._run("job_kill", {"job_id": job_id})


if __name__ == "__main__":
    unittest.main()
