# mini-harness

[![CI](https://github.com/hulong877-eng/mini-harness-l/actions/workflows/ci.yml/badge.svg)](https://github.com/hulong877-eng/mini-harness-l/actions/workflows/ci.yml)
[![tests](https://img.shields.io/badge/tests-459%20passing-brightgreen)](tests/)
[![python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)](pyproject.toml)

单机本地运行的 Agent 内核。不是平台、不是产品——是模型和工具之间那一层：
主循环、工具管线、审批、记忆、压缩、崩溃一致性、可观测、评测。

> **两个版本**：`main`（本分支）用 `pydantic` 做校验、`httpx` 做 HTTP；
> `stdlib` 分支（tag `stdlib-v1`）是只用标准库的版本。
> 两者共用同一套日志/压缩/工具管线/锁/评测，差别只在依赖。不用任何 Agent 框架，
> 循环、压缩、锁、调度都是手写的。

依赖：`pydantic`（事件载荷与配置校验）、`httpx`（HTTP 客户端）；Python ≥ 3.11。

```sh
pip install -e .        # 或 pip install pydantic httpx
```

---

## 五分钟上手

```sh
git clone https://github.com/hulong877-eng/mini-harness-l && cd mini-harness-l

# 1. 离线自检：一次性临时工作区，6 项断言，不联网不花钱
python -m mini_harness smoke

# 2. 全量测试（459 个用例，约 80s）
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

# 日志维护：坏了能修，长了能归档（都是显式命令，不自动动你的数据）
python -m mini_harness repair                # 报坏行行号 + 缺结果的 call_id，可 --rewrite
python -m mini_harness archive --all-finished  # gzip 到 .mini-harness/archive/
```

---

## 本地 Web 界面

`python -m mini_harness web --port 8777` → http://127.0.0.1:8777

绑 127.0.0.1、无鉴权、只服务本机。它解决的是终端做不好的三件事：

| 能力 | 说明 |
|---|---|
| **审批** | 弹卡片展示**完整参数**（不是只给工具名）+ 风险徽章（只读/会改文件/执行命令/危险），四个按钮：本次允许 / 总是允许 / 拒绝 / 本会话全允许。30 分钟不答就一直等 |
| **会话** | 左侧列表：标题取首条消息、当前会话高亮、相对时间；悬停可重命名 / 置顶 / 归档；空白会话复用而不是重复新建 |
| **轨迹** | 独立标签页，按时间戳列出每一步：`我 →` / `工具 → 参数` / `← 结果`（含报错）/ `AI` / `回合结束` |

外加：设置弹窗（工作区 / 模型 / 思考强度 / 权限档位 / API key，落盘到 `~/.mini-harness/webui.json`）、
每会话独立草稿、发送键在运行中变成「停止」。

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

跑一次干净矩阵（`--out` 是**结果根目录**，不是文件）：

```sh
export MINI_API_KEY=... MINI_MODEL=deepseek-chat
export MINI_EVAL_WINDOW=24000 MINI_EVAL_HEADROOM=4000 MINI_EVAL_MAX_STEPS=80
python -m eval.runner --arms L DpC --reps 1 --out eval/results/clean-YYYY-MM-DD
python -m eval.report --results eval/results/clean-YYYY-MM-DD
```

报告输出九张表：按臂 / 留出集 vs 调优 / 一票否决与错题集 / pass@k 与 pass^k /
过程评测 / 配对矩阵 / 差分 / 服务端缓存命中 / 工具耗时。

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
tests/     446 用例 + repro/（可独立跑的复现脚本）
docs/      notes（29 篇决策笔记）· archive（已过时的旧设计）
```

---

## 怎么自查（每条声明的证据）

被问"你凭什么这么说"时，直接指到测试：

| 声明 | 测试 |
|---|---|
| 写文件是原子的，崩在中间不留半截 | `tests/test_cards_50.py`（把 `os.replace` 打成抛异常，断言原文件一字不变） |
| 取消能打断正在跑的命令 | `tests/test_cards_51.py`（30 秒命令，取消后 <2.5s 返回） |
| 崩溃后能说出哪些文件可能已改 | `tests/test_cards_36.py` + `repro_crash_recovery.py` |
| 陈旧锁可接管、活锁仍阻塞 | `tests/test_cards_42.py` + `test_cards_55.py`（心跳） |
| 压缩失败会退避，不每步重试 | `tests/test_cards_53.py` |
| 上下文超限会强制压缩并重试一次 | `tests/test_cards_54.py` |
| 判分劫持不了，评分器坏了不算学生 0 分 | `tests/test_cards_52.py` |
| 网页端真的能用（发消息→审批→回放） | `tests/test_cards_49.py`（起真 HTTP 服务走完整链路） |
| 坏日志能定位到行号 | `tests/test_cards_56.py` |
| 归档后仍可列出与回放 | `tests/test_cards_57.py` |
| 两臂差分的原始数字 | `docs/notes/implemented/architecture/2026-12-05-results-v2.md` |

`tests/repro/` 里另有 6 个**不依赖 unittest** 的脚本，直接 `python tests/repro/xxx.py` 就能看到结论。

---

## 提交历史

91 条提交按阶段整理在 [CHANGELOG.md](CHANGELOG.md)，每个阶段末尾有 tag：

```
v0.1-kernel  内核 + 评测骨架
v0.2-tools   工具包 + Services 装配
v0.3-eval    卡 32-46（web/board/spill/plan/goal/并发/记忆）
v0.4-web     Web 前端可用
v1.0         P0-P2 拷打清单全部完成
```

没有重写历史——重写已发布提交会让所有 hash 失效，reviewer 反而更难对照。

---

## 文档

- [决策笔记](docs/notes/)：`implemented/` 落地记录、`proposed/` 提案、`rejected/` 否决及理由
- [架构与层间契约](docs/architecture.md)：四层、四条契约、一次工具调用的完整路径
- [一次真实评测](docs/notes/implemented/architecture/2026-12-05-results-v2.md)：27 任务 × 2 臂的原始表与局限
- [复现脚本](tests/repro/)：每条对外声明的独立证据（不用 unittest 也能跑）
- [归档](docs/archive/)：4 份旧设计文档，已标注"已过时"

---

## 已知边界（主动交代，不是遗漏）

| 没做 | 为什么 |
|---|---|
| 沙箱（进程级写隔离）/ 多租户 | 第一层已做：write/edit 锁 workspace、bash 锁 cwd + 超时 + 清 env + 可选断网（`sandbox_network`，Linux unshare）；真正的写隔离/容器未做 |
| 跨会话长期记忆 | 单项目场景收益低；现有的是"会话内上下文压缩 + 项目级约定文件" |
| 层级摘要（摘要的摘要） | 链式压缩已保证投影有界；层级摘要是优化项，非必需 |
| 增量投影 | 每轮 append 后全量重放一次（`derive_blocks` 带 per-turn 缓存），千轮会变慢 |
| 评测上限 | functional 两臂 100%（模型强、任务偏简单）；评测评的是分层与稳定性，不是能力上限 |

这些是**主动取舍**：单机、单用户、教学/内核定位下，复杂度不划算。需要时再上。

