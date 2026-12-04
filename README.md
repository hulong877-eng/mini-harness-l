# mini-harness

单机本地运行的 Agent 内核。不是产品，不是平台——是模型和工具之间那一层：
主循环、工具管线、审批、记忆、压缩、可观测、评测。

零第三方依赖（只用 Python 标准库），Python ≥ 3.11。

---

## 五分钟上手

```sh
git clone https://github.com/hulong877-eng/mini-harness-l && cd mini-harness-l

# 1. 离线自检（一次性临时工作区，6 项断言，不联网不花钱）
python -m mini_harness smoke

# 2. 全量测试
python -m unittest discover -s tests -t .

# 3. 离线门禁（三项：压缩触发 / 任务判别力 / 评分器防劫持）
python -m eval.calibrate --offline
```

跑真实模型：

```sh
export MINI_API_KEY=sk-xxx          # 也可用 MINI_API_BASE / MINI_MODEL
python -m mini_harness run "把 README 第一行改成标题"
python -m mini_harness chat         # 流式输出；# 写约定，/compact 压缩，/quit 退出
```

看一次运行花在哪：

```sh
python -m mini_harness trace --last          # 时间线：每步工具耗时/prompt/审批/压缩
python -m mini_harness trace --last --json   # 原始记录
python -m mini_harness --search "部署脚本"    # 全文搜历史会话（FTS5）
python -m mini_harness --show s20261201-193316 > session.md
```

---

## 能力清单

| 能力 | 说明 |
|---|---|
| 事件日志 | 只追加 JSONL；模型可见历史全部由它派生，可回放 |
| 主循环 | turn/step 状态机；崩溃后自动补齐缺失的工具结果 |
| 工具 | `read` `write` `edit` `apply_patch` `grep` `ls` `glob` `bash` `bash_bg` `job_*` `todo` `ask_user` `skill` `task` `team` |
| 读前编辑 | write/edit 前必须读过，且 `mtime+size+sha256` 未变 |
| 审批 | fail-closed 四元组；`~/.mini-harness/settings.json` 的 deny > allow > ask；write/edit 显示 diff |
| 上下文 | `AGENTS.md` 从 cwd 向上合并（远→近，近的覆盖）；`@path` 引用单文件 ≤64KB/轮 ≤32KB，只进本轮 |
| skill | `skills/<name>/SKILL.md`；system 只放一行清单，正文按需 `skill(load)` 进本轮 |
| subagent | `task(description)` 起独立子循环，只回传最终文本；子日志不并入父日志 |
| 并发 | `team(tasks[])` 用线程池并行跑多个子 agent；同一步的只读工具也并行 |
| 执行边界 | `readonly` / `workspace` / `full` 三档；子进程清理 `*_KEY` `*_TOKEN` |
| MCP | `.mini-harness/mcp.json` 起 stdio server，工具注册为 `mcp__<server>__<tool>` |
| 会话检索 | SQLite FTS5；`--search` 搜历史，`--show` 导出 markdown |
| 补丁编辑 | `apply_patch`：按 hunk 应用 unified diff，失败只回滚该文件并报行号 |
| 大输出 | 超 30k 字符落 `<state>/spill/<call>.txt`，上下文只留头尾 2k |
| 变更摘要 | 每轮快照对比，产出 `N files changed, +A -M`，下一轮 system 带 ≤2k diff |
| 会话格式 | `session_meta` 版本头；老日志自动迁移，未知版本明确拒绝 |
| hooks | `pre_tool` / `post_tool` / `session_start` / `session_end`，5s 超时不阻塞 |
| 压缩 | 先剪枝再摘要；三步事务；收缩校验失败则回滚 |
| 后台任务 | `bash_bg` 返回 job；输出走管道落盘；kill 杀进程组并回收 |
| 超时 | 每轮 `max_turn_seconds` 预算；子进程工具 `tool_timeout_s` 硬截止 |
| 可观测 | 每步 trace：工具耗时、token 分区、缓存命中、审批、压缩、ttft |
| 评测 | 25 个任务 × 6 臂；双布尔判分；防劫持；标定门禁 |

---

## 明确不做

- **沙箱**：没有进程隔离。只有审批 + 路径约束 + 命令黑名单。
- **跨会话记忆 / RAG**：记忆是日志+压缩+注入，不是相似度检索。
- **多租户 / 团队编排平台**：不追 DSH 的账号/网关/客户端。
- **telemetry / 远程 / Web 桌面客户端 / cron**：单人本地内核不需要。

- **沙箱**：没有进程隔离。只有审批 + 路径约束 + 命令黑名单 —— 见
  [沙箱边界](docs/notes/implemented/2026-12-01-sandbox-boundary.md)。
- **多租户 / 沙盒池 / 弹性扩缩容**：那是平台工程，不是 harness。
- **向量记忆 / RAG**：记忆是"日志 + 压缩 + 注入"，不是相似度检索。
- **Windows ACL 自研**：Claude Code 放弃、DSH 标注 partial，不值得。

---

## 已知偏离设计

1. 审批是同步实现（设计写 async），避免把 asyncio 摊到整个运行时。
2. 剪枝用表面替换（`tool_result.replaces_seq`），不改历史。
3. `bash` 用平台 shell：Windows 是 PowerShell/cmd，POSIX 是 sh。命令写法要跟着平台走。
4. 压缩在小任务上不触发：单次请求约 1k token，阈值 56k —— 已如实记录，不粉饰。
5. `tokens` 分区是估算（字段名带 `_estimated`），只有 `cache` 是 API 返回的真值。

---

## 结构

```
mini_harness/
  events.py     事件词汇与校验（11 类）
  log.py        只追加日志 + derive_messages + 崩溃修复
  loop.py       turn/step 主循环 + 预算 + trace 落盘
  tools/        注册式装配：core（管线/注册表）、paths（路径安全）、
                providers/{fs,shell,meta}（各自 register，加工具不再动装配中心）
  shell.py      探测 pwsh → powershell → cmd（POSIX: bash → sh）
  approval.py   fail-closed 四元组 + settings + diff 预览
  settings.py   deny > allow > ask，pricing
  memory.py     AGENTS.md 层级合并 + @引用展开
  prompt.py     system prompt 分区（identity / rules / time / tool_notes）
  compaction.py 剪枝 + 摘要 + 事务 + 收缩校验
  guard.py      重复调用检测（连续链 + 滑动窗口）
  context.py    @引用解析 + 附件快照（只进本轮）
  boundary.py   执行边界三档 + 环境变量清理
  skills.py     skill 索引（front matter + 32KB 上限）
  subagent.py   子循环：独立日志、只读工具、只回传最终文本
  mcp.py        MCP stdio client
  session_index.py  FTS5 会话索引 + markdown 导出
  jobs.py       后台任务：管道 + 泵线程 + 硬截止 + 回收
  patch.py      hunk 补丁解析与应用（失败整文件回滚）
  changes.py    每轮变更快照与 diff
  hooks.py      pre/post/session hooks
  boundary.py   执行边界三档
  runtime.py    配置 / LLM（含 SSE 流式）/ trace
  console.py    UTF-8 输出兜底
  cli.py        run / chat / trace / note / smoke
eval/
  tasks.json    25 个任务（short/crossfile/long/convention）
  checks.py     命名判分（AST 实现，不做子串匹配）
  runner.py     矩阵执行 + 双布尔判分 + 防劫持 + trace 归档
  report.py     按臂 / 矩阵 / DiD / 工具耗时 / 缓存与成本
  calibrate.py  四项门禁（离线三项 + 真实模型约定检查）
tests/          210 个用例
```

---

## 文档

- 卡 16/18/19/20/21/22 的实现细节见 `docs/notes/implemented/`
- [决策笔记](docs/notes/)：`implemented/` 已落地、`proposed/` 提案、`rejected/` 否决及理由
- 评测口径：`eval/report.py` 的输出自带样本量与"不做显著性声明"的说明
