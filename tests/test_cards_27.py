"""卡 27（apply_patch）的测试。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from mini_harness import ToolCall
from mini_harness.approval import Approval, AutoApprove
from mini_harness.log import LogStore
from mini_harness.patch import PatchError, apply_to_text, parse
from mini_harness.shell import detect_shell
from mini_harness.tools import ToolPipeline, default_registry

BASE = """def alpha():
    return 1


def beta():
    return 2


def gamma():
    return 3
"""

PATCH = """*** Begin Patch
*** Update File: mod.py
@@ def alpha():
 def alpha():
-    return 1
+    return 10
@@ def beta():
 def beta():
-    return 2
+    return 20
@@ def gamma():
 def gamma():
-    return 3
+    return 30
*** End Patch
"""


class PatchParserTests(unittest.TestCase):
    def test_parse_three_hunks(self):
        files = parse(PATCH)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].path, "mod.py")
        self.assertEqual(len(files[0].hunks), 3)

    def test_apply_to_text(self):
        files = parse(PATCH)
        updated, hunks, fuzzy = apply_to_text(BASE, files[0])
        self.assertEqual(hunks, 3)
        self.assertFalse(fuzzy)
        self.assertIn("return 10", updated)
        self.assertIn("return 20", updated)
        self.assertIn("return 30", updated)
        self.assertNotIn("return 1\n", updated)

    def test_mismatch_reports_hunk_and_position(self):
        files = parse(
            """*** Begin Patch
*** Update File: mod.py
@@
 def beta():
-    return 2
+    return 99
*** End Patch
"""
        )
        broken = BASE.replace("    return 2", "    return 7")
        with self.assertRaises(PatchError) as caught:
            apply_to_text(broken, files[0])
        self.assertIn("hunk #1", str(caught.exception))
        self.assertIn("上下文不匹配", str(caught.exception))
        self.assertIn("期望", str(caught.exception))


class ApplyPatchToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="mh-patch-"))
        self.addCleanup(lambda: shutil.rmtree(self.dir, ignore_errors=True))
        (self.dir / "mod.py").write_text(BASE, encoding="utf-8")
        log = LogStore(self.dir / ".mini-harness" / "s.jsonl")
        self.pipeline = ToolPipeline(
            default_registry(detect_shell()), Approval(log=log, answerers=[AutoApprove()]), self.dir
        )

    def _run(self, name, arguments):
        return self.pipeline.execute_batch([ToolCall("c1", name, arguments)])[0]

    def test_three_hunks_apply(self):
        self.assertFalse(self._run("read", {"path": "mod.py"}).is_error)
        result = self._run("apply_patch", {"patch": PATCH})
        self.assertFalse(result.is_error, result.content)
        self.assertIn("3 hunks", result.content)
        content = (self.dir / "mod.py").read_text(encoding="utf-8")
        self.assertIn("return 30", content)

    def test_middle_hunk_mismatch_leaves_file_untouched(self):
        self.assertFalse(self._run("read", {"path": "mod.py"}).is_error)
        (self.dir / "mod.py").write_text(BASE.replace("    return 2", "    return 7"), encoding="utf-8")
        self._run("read", {"path": "mod.py"})

        result = self._run("apply_patch", {"patch": PATCH})
        self.assertTrue(result.is_error)
        self.assertIn("hunk #2", result.content)
        content = (self.dir / "mod.py").read_text(encoding="utf-8")
        # 第 1 个 hunk 虽然在内存里应用过，但整文件回滚，所以也不该落盘
        self.assertNotIn("return 10", content, "失败时整个文件都不该被改")
        self.assertNotIn("return 30", content)

    def test_requires_read_first(self):
        result = self._run("apply_patch", {"patch": PATCH})
        self.assertTrue(result.is_error)
        self.assertIn("read it first", result.content)

    def test_large_file_patch_without_full_old_string(self):
        lines = [f"line_{index} = {index}" for index in range(200)]
        (self.dir / "big.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._run("read", {"path": "big.py"})
        patch = """*** Begin Patch
*** Update File: big.py
@@ line_150 = 150
 line_150 = 150
-line_151 = 151
+line_151 = 999
*** End Patch
"""
        result = self._run("apply_patch", {"patch": patch})
        self.assertFalse(result.is_error, result.content)
        content = (self.dir / "big.py").read_text(encoding="utf-8")
        self.assertIn("line_151 = 999", content)
        self.assertEqual(len(content.splitlines()), 200)


if __name__ == "__main__":
    unittest.main()
