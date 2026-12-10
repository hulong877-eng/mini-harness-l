# 记忆改进：写入原子化 + 让 agent 自己能写约定（走审批）

## 起因

外部评审读 memory.py 后列了 6 条短板，其中两条可以现在就修：

- 短板 #3：`AGENTS.md` 的写入没走 atomic —— `upsert_note` 直接 `write_bytes`，
  和项目自己"崩在中间不留半截文件"的主张自相矛盾；
- 短板 #1：agent 自己不能写长期记忆 —— `memory` 工具只有 list/recall/forget，
  `upsert_note` 只能从 CLI/WebUI 调。

## 改了什么

### 1. 三处写盘全部原子化

`memory.py` 里 `_move_to_archive` / `upsert_note` / `forget` 三处
原来分别用 `write_text` / `write_bytes` / `write_text` 直接落盘，
统一改成 `atomic_write_bytes`（tmp + fsync + `os.replace`，项目已有这个 helper）。

### 2. 新增 `memory(action="remember")`

- `args.py`：`MemoryArgs` 增加 `remember` + `note/ttl/pinned`；
- `meta.py`：`_memory` 加 `remember` 分支，调用 `store.upsert_note(note, ttl, pinned)`；
- `plan.py`：`tool_is_write` 把 `remember` 和 `forget` 一起判为写操作。

**关键取舍**：`remember` 仍然**走审批**，不是无门槛自动沉淀。理由——
`AGENTS.md` 会进 system 前缀，让 agent 静默写它 = agent 能改自己的系统提示词
= 自我注入风险。所以"agent 能写"是能力，"要走审批"是约束，两者都要。

## 验证

`tests/test_memory_improvements.py` 5 条：

- upsert/forget 后不留 `.tmp`（原子写无残留）；
- `tool_is_write` 正确分类（remember/forget 是写，list/recall 是读）；
- `remember` 在 DenyAll 下被拒、文件不变；
- `remember` 在 AutoApprove 下写入且不留 `.tmp`。

468 测试全绿；门禁 [1][3][4][5] 全 PASS。

## 没做的（评审剩余 4 条，仍是有意取舍）

- #2 语义检索 / #4 相关性筛选 / #5 近似去重 / #6 归档 GC
  —— 这几条要么引入向量库（违背零依赖/克制定位），要么是收益低的打磨。
  保留为"已知边界"，面试被问时主动说。
