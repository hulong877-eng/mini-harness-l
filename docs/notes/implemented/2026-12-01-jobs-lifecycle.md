# 后台任务的生命周期归谁管

## 结论

`JobManager` 拥有子进程；`AgentLoop.close()` 是唯一收尾入口；CLI 用 `finally` 调它。

## 为什么

最初把日志文件句柄交给子进程继承，父进程关闭自己那份就算完。Windows 上这会留下
`WinError 32`：kill 之后子进程（或其孙进程）仍握着文件，临时目录删不掉。

改成「父进程接管道、泵线程落盘」之后，子进程完全不碰文件；再叠加
`kill → wait → join` 的幂等回收路径，删除才稳定。

## 当时的取舍

- 没有做「进程组自动回收」：Windows 上 `taskkill /T` 已经是能做到的上限。
- `close()` 不看 `status()`，对每个 job 都走一遍回收：判定可能出错，回收不能出错。
- 存活判定不再用 `tasklist` 反查 pid：受限环境下它恒失败，会把活进程判死。

## 验证

`tests/test_cards_14_15.py` 的 `JobReclaimTests`：`close()` 之后临时目录必须能删掉。
