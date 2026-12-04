# 并发用线程，不是 asyncio

## 结论

`team` 工具用有界线程池（默认 4 个 worker）并行跑子 agent；同一步里的只读工具
（read/grep/glob/ls/job_*）也并行。写类工具保持串行。

## 为什么是线程

子 agent 内部是同步阻塞调用（HTTP、subprocess）。线程模型和它天然匹配，
不需要把整个运行时的调用约定改成 async。这是项目一开始的取舍：不做事件循环。

## 边界

- worker 数很小：本地单机，开太多只会互相抢 IO。
- 只读工具并行安全；写工具串行，避免并发写同一文件。
- 父 trace 里每个子 agent 一条记录，跟串行 `task` 走同一条路。

## 验证

`tests/test_concurrency.py`：4×0.2s 任务总时长 <0.55s（证明真并行），
输入顺序保持，异常隔离。
