# mini-harness

单机本地运行的 Agent 内核。不是平台、不是产品——是模型和工具之间那一层：
主循环、工具管线、审批、记忆、压缩、崩溃一致性、可观测、评测。

零第三方依赖（只用 Python 标准库），Python ≥ 3.11。

---

## 五分钟上手

```sh
git clone https://github.com/hulong877-eng/mini-harness-l && cd mini-harness-l

# 1. 离线自检：一次性临时工作区，6 项断言，不联网不花钱
python -m mini_harness smoke

# 2. 全量测试（437 个用例，约 80s）
python -m unittest discover -s tests -t .

# 3. 离线门禁：压缩触发 / 任务判别力 / 评分器防劫持
python -m eval.calibrate --offline
```

接真实模型（任何 OpenAI 兼容端点）：

```sh
export MINI_API_KEY=sk-xxx
export MINI_API_BASE=https://api.deepseek.com/v1   # 可换成别家
export MINI_MODEL=deepseek-flash

python -m mini_harness run "把 README 第一行改成标题"
python -m mini_harness chat          # 流式；# 写约定 /compact 压缩 /plan 计划 /ok 批准
python -m mini_harness --goal "修好 a.py 并跑测试"   # 自动续跑到达成或超预算
python -m mini_harness web           # 本地单机 Web 界面（浏览器里聊天）
```

看一次运行花在哪：

```sh
python -m mini_harness trace --last          # 每步：工具耗时 / prompt 分区 / 审批 / 压缩 / ttft
python -m mini_harness --search "部署脚本"    # FTS5 全文搜历史会话
python -m mini_harness --export-all --out out/
```

---

## 分层结构

下面是工程视角的六个模块分组；面试口径把它归纳为四层契约（协议 / 编排 / 记忆 / 稳定性），
见 [架构文档](docs/architecture.md)。

```
┌─ 6 可观测与评测 ────────────────────────────────────────────────────────────┐
│ trace（每步耗时 / token 分区 / 审批 / 压缩）· session_index（FTS5）       │
│ cli（run / chat / trace / list / export / goal / web / archive / repair） │
│ webui（本地单机界面）· eval（32 任务 × 6 臂）                             │
├─ 5 执行与安全 ──────────────────────────────────────────────────────────────┤
│ shell 探测 · boundary 三档 · approval 四元组 · settings                   │
│ hooks 四时机 · jobs 进程组 · web（DeepSeek API）· mcp client              │
├─ 4 记忆与上下文 ────────────────────────────────────────────────────────────┤
│ memory（AGENTS.md 层级 + @引用快照）· prompt（分区组装）                  │
│ compaction（剪枝 + 摘要 + 事务 + 收缩校验）· changes（每轮 diff）         │
│ skills（渐进加载）                                                        │
├─ 3 工具与装配 ──────────────────────────────────────────────────────────────┤
│ tools/core（注册表 + 三段管线 + spill）                                   │
│ tools/providers/{fs,shell,meta,web,board}                                 │
│ services（类型化 Services + provider 拓扑装配）                           │
├─ 2 循环与状态机 ────────────────────────────────────────────────────────────┤
│ loop（turn/step + 预算 + 中断恢复）· plan（只读门控）                     │
│ goal（达成 / 预算 / 停滞）· tasks（跨轮任务 DAG）                         │
├─ 1 事件与投影 ──────────────────────────────────────────────────────────────┤
│ events（20 类事件 + schema 校验）                                         │
│ log（只追加 JSONL → derive_messages · 崩溃修复 · intent）                 │
└─────────────────────────────────────────────────────────────────────────────┘
```

一份历史，多个视图：日志只追加，`derive_messages()` 是唯一投影，压缩和剪枝
都是"表面替换 + 锚点"，所以任何时刻都能重放。

---

## 能力清单

| 能力 | 说明 |
|---|---|
| 事件日志 | 只追加 JSONL；模型可见历史全部由它派生，可回放 |
| 崩溃一致性 | `tool_intent` 记录目标文件 hash；重启后报"哪些文件可能已改" |
| 工具 | 23 个：`read` `write` `edit` `apply_patch` `grep` `ls` `glob` `bash` `bash_bg` `job_*` `todo` `board` `ask_user` `skill` `task` `team` `present` `web_search` `web_fetch` `goal_complete` `memory`（`web_*` 需配置 API key；MCP 工具按 server 动态注册） |
| 读前编辑 | write/edit 前必须读过，且 `mtime+size+sha256` 未变 |
| 审批 | fail-closed 四元组；`deny > allow > ask`；写类动作与 plan 共用同一判据 |
| 任务板 | 跨轮 DAG：依赖、claim、版本号、陈旧锁可接管 |
| plan mode | 只读阶段；状态从日志恢复（draft 未批准 → 仍只读） |
| goal loop | `goal_met` / `budget` / `stalled`（2 轮提醒、4 轮终止） |
| 压缩 | 先剪枝再摘要；三步事务；收缩失败回滚；阈值按真实 prompt_tokens 兜底 |
| 上下文 | `AGENTS.md` 远→近合并；`@path` 只进本轮（日志留快照） |
| 后台任务 | 管道 + 泵线程；kill 杀进程组并回收；硬截止 |
| 并发 | `TaskRunner`：优先级队列 + 每任务独立 state + 写锁串行 + 可取消 |
| 记忆管理 | 去重（归一化 sha1）/ TTL / pinned / 超限搬家到 archive / recall |
| 可观测 | 每步工具耗时/token 分区/cache/ttft；每轮变更摘要；报告按工具聚合 |
| 评测 | 32 任务 × 6 臂；双布尔判分；防劫持；标定门禁 |

一次真实评测（27 任务 × 2 臂，每格 1 次，`tasks_sha256` 单一、无 mock）：

```
DpC: functional 23/27   convention 21/27   prompt 72.6k/轮
L  : functional 23/27   convention  3/27   prompt 52.6k/轮
```

约定文件提升的是**合规**（3→21），不是解题（23=23），代价是每轮 +20k token。
n=27、单次运行、两臂，只作方向结论，不做显著性检验；这批负载下压缩未触发。
详见 `docs/notes/implemented/architecture/2026-12-05-results-v2.md`。

---

## 明确不做

- **沙箱**：没有进程隔离。只有审批 + 路径约束 + 命令黑名单 + 环境变量清理。
  bash 仍可越界，风险由审批承担。**这不是沙箱，别当沙箱用。**
- **跨会话记忆 / RAG**：记忆是"日志 + 压缩 + 注入"，不是相似度检索。
- **多租户 / 远程 / 多端客户端 / cron**：单人本地内核不追这些。
  唯一的"客户端"是 `mini_harness web` 提供的本地单机界面（绑 127.0.0.1，无鉴权，仅供本机使用）。
- **telemetry**：有单轮 trace，没有跨会话聚合。

---

## 已知偏离设计

1. 审批是同步实现（设计写 async），避免把 asyncio 摊到整个运行时。
2. 剪枝用表面替换（`tool_result.replaces_seq`），不改历史。
3. `bash` 用平台 shell：Windows 是 PowerShell/cmd，POSIX 是 sh。命令写法要跟平台走；
   PowerShell 下合并 stderr 用 `*>&1`，不是 `2>&1`。
4. `tokens` 分区是估算（字段名带 `_estimated`），只有 `cache` 是 API 真值。
5. 压缩在玩具任务上很难成功：可压缩范围往往小于摘要，`shrink_failed` 会回滚。
   机制（触发/校验/回滚）已验证，成功需要历史远大于摘要的任务。

---

## 目录

```
mini_harness/
  events.py log.py            事件与投影（第 1 层）
  loop.py plan.py goal.py tasks.py   循环与状态机（第 2 层）
  tools/ services.py          工具与装配（第 3 层）
  memory.py prompt.py compaction.py changes.py skills.py   记忆与上下文（第 4 层）
  shell.py boundary.py approval.py settings.py hooks.py jobs.py web.py mcp.py   执行与安全（第 5 层）
  runtime.py session_index.py cli.py task_runner.py webui.py   可观测与入口 / 并发 / 本地界面（第 6 层）
eval/      32 任务 · 判分 · 矩阵执行 · 报告 · 门禁
tests/     437 用例 + repro/（可独立跑的复现脚本）
docs/      notes（29 篇决策笔记）· archive（已过时的旧设计）
```

---

## 文档

- [决策笔记](docs/notes/)：`implemented/` 落地记录、`proposed/` 提案、`rejected/` 否决及理由
- [架构与层间契约](docs/architecture.md)：四层、四条契约、一次工具调用的完整路径
- [一次真实评测](docs/notes/implemented/architecture/2026-12-05-results-v2.md)：27 任务 × 2 臂的原始表与局限
- [复现脚本](tests/repro/)：每条对外声明的独立证据（不用 unittest 也能跑）
- [归档](docs/archive/)：4 份旧设计文档，已标注"已过时"
