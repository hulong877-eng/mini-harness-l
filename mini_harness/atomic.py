"""原子写：先写同目录临时文件，再 os.replace 覆盖。

为什么需要：直接 write_bytes 崩在中间会留下半截文件，而崩溃恢复只能看出
"哈希变了"，区分不了"写完了"和"写坏了"。os.replace 在同分区是原子的，
要么旧内容，要么新内容，不存在第三种。
"""

from __future__ import annotations

import os
from pathlib import Path


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """原子替换。失败时清理临时文件，原文件保持不变。"""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
