"""卡 50：第一层沙箱——bash 网络隔离（Linux unshare -n）。

write/edit 的路径隔离在 safe_path（挡 .. 逃逸 + 绝对路径越界）；这里只补网络。
不支持时**显式报错**，不静默放行。
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from mini_harness import Config
from mini_harness.tools.core import ToolError
from mini_harness.tools.providers.shell import _sandbox_argv


class SandboxNetworkTests(unittest.TestCase):
    def test_config_flag_defaults_off(self):
        cfg = Config(workspace=Path(tempfile.mkdtemp()), arm="L")
        self.assertFalse(cfg.sandbox_network)

    @unittest.skipIf(os.name == "posix", "linux 分支由下一条测试覆盖")
    def test_windows_rejects_network_sandbox(self):
        with self.assertRaises(ToolError) as ctx:
            _sandbox_argv(["bash", "-c", "true"])
        self.assertIn("only supported on Linux", str(ctx.exception))

    @unittest.skipUnless(os.name == "posix", "linux only")
    def test_linux_unshare_blocks_network(self):
        # GitHub 的 ubuntu runner 常禁用 user namespace，unshare -n 会失败；
        # 那不是我们的 bug，跳过而不是误报红。
        probe = subprocess.run(["unshare", "-n", "true"], capture_output=True)
        if probe.returncode != 0:
            self.skipTest("unshare -n not available (user namespaces disabled)")
        argv = _sandbox_argv(["python3", "-c", ""])
        self.assertEqual(argv[:2], ["unshare", "-n"])
        # 真的断网：unshare -n 里 socket 连接必须失败
        blocked = subprocess.run(
            ["unshare", "-n", "python3", "-c",
             "import socket; socket.setdefaulttimeout(2); "
             "socket.create_connection(('1.1.1.1', 53))"],
            capture_output=True,
        )
        self.assertNotEqual(blocked.returncode, 0, "unshare -n 应该阻断网络")


if __name__ == "__main__":
    unittest.main()
