# 任务板加事件日志（journal），并纠正我之前的错误判断

## 先纠正

我之前说"现在的 board 是平铺列表，没有依赖"——**错了**。卡 34 就已经实现了：

- `depends_on` + 创建/更新时的**环检测**（DFS 三色标记）；
- `claim` 要求所有依赖 `done`（否则报 `still depends on: ...`）；
- 依赖不存在直接拒（`references missing task(s)`）；
- 并发 claim 用 CAS + 每任务 `.lock`（O_EXCL + 心跳 + 陈旧接管）。

`tests/test_cards_34.py` 里 5 条测试就是这些。所以我上一轮说"要加依赖和环检测"是重复劳动。

## 真正缺的：journal（对齐 DSH `agent-team/journal.ts`）

任务文件是"当前状态"，但没有"怎么变成这个状态"的记录——出问题只能靠任务文件反推。

新增：

1. `<board>/journal.jsonl`：每次**成功**的 create/claim/done/update 追加一行
   `{ts, event, task_id, status, version, depends_on, owner, actor}`；
2. `TaskStore.journal(limit=20)`：返回最近 N 条；
3. `board` 工具新增 `action="log"`，直接把最近变更回给模型；
4. `board list` 现在显示依赖（`deps: t-xxx✓, t-yyy…`）和 `owner`——之前只显示 id/status/title。

失败的操作（成环、缺依赖）**不写日志**，测试里专门断言了这一点。

## 验证

`tests/test_board_journal.py` 4 条：

- 变更按顺序落盘（created → created → claimed → done），字段齐全；
- 被拒的操作不留痕迹（真成环 + 缺依赖各一条）；
- 文件是只追加 JSONL，每行有 ts/version；
- `limit` 返回最新的。

459 测试全绿；门禁 [1][3][4][5] 全 PASS。

## 为什么值得加

- **可回放**：和主日志同一个哲学——事件是真相，状态是投影；
- **可追责**：多 agent 场景下能看出谁在什么时候 claim 了什么；
- **可调试**：任务卡住时，`board log` 一眼看出是"没 claim"还是"claim 了没 done"。
