"""控制台编码兜底。

Windows 上 `sys.stdout` 可能是 cp1252/ascii，打印中文表头会抛
`UnicodeEncodeError: 'charmap' codec can't encode character`。
所有 CLI 入口在开始打印前调用一次即可。

只在流支持 reconfigure 时生效（测试里的 StringIO 没有这个方法，直接跳过）。
"""

from __future__ import annotations

import sys


def ensure_utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            # 流已经写入过或不可重配：不影响正确性，后续输出按默认编码走
            continue
