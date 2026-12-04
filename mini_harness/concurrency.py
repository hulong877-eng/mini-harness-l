"""并发执行的两个原语。

1. `map_parallel`：有界线程池，用来同时跑多个子 agent（team 工具）。
2. `run_read_parallel`：同一步里把只读工具并行跑，写类工具仍然串行。

为什么是线程而不是 asyncio：
- 子 agent 内部是同步阻塞调用（HTTP、subprocess），线程模型天然匹配；
- 不引入事件循环就不会污染整个运行时的调用约定（这是项目一开始的取舍）。
`max_workers` 保持很小（默认 4）：这是本地单机工具，开太多只会互相抢 IO。
"""

from __future__ import annotations

import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterable, TypeVar

T = TypeVar("T")
R = TypeVar("R")

DEFAULT_WORKERS = 4


def map_parallel(
    function: Callable[[T], R], items: Iterable[T], max_workers: int = DEFAULT_WORKERS
) -> list[R]:
    """按输入顺序返回结果；单个任务抛异常不影响其它任务。"""
    values = list(items)
    if not values:
        return []
    if len(values) == 1:
        try:
            return [function(values[0])]
        except Exception as exc:  # noqa: BLE001
            return [exc]  # type: ignore[list-item]
    workers = max(1, min(max_workers, len(values)))
    results: list = [None] * len(values)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mh-par") as pool:
        futures = {pool.submit(function, item): index for index, item in enumerate(values)}
        for future, index in futures.items():
            try:
                results[index] = future.result()
            except Exception as exc:  # noqa: BLE001
                results[index] = exc
    return results  # type: ignore[return-value]


def rmtree_retry(path: Path, attempts: int = 5, delay: float = 0.2) -> bool:
    """Windows 上删目录会被"别人还握着句柄"打断，重试几次；返回最终是否删掉。"""
    import time

    for _ in range(attempts):
        if not Path(path).exists():
            return True
        shutil.rmtree(path, ignore_errors=True)
        if not Path(path).exists():
            return True
        time.sleep(delay)
    return not Path(path).exists()
