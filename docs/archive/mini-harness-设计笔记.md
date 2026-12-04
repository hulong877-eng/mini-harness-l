> 已过时（2026-12-01 前）。现行文档见 README 与 docs/notes/。

---

# mini-harness 设计笔记

> 来源：DeepSeek Harness（MIT）的 5 处材料，只保留你能落地的部分。
> 读法：第 1-6 节是**必须照着定的设计**，第 7-8 节是**代码骨架**，第 9 节是**评测**，第 10 节是**明确不要抄的**。
> 一句话原则：**读懂 → 合上 → 自己写 → 再对比差异**。抄代码 = 面试讲不出来。

---

## 1. 先定三个概念，否则后面全乱

| 概念 | 定义 | 为什么重要 |
|---|---|---|
| **step** | 一次模型请求 + 它触发的所有工具调用 | 你的 `for` 循环体就是一步 |
| **turn** | 零个或多个 step，从"领取输入"到"没有欠账" | 用户发一句话 = 一个 turn；一个 turn 可能跑 8 个 step |
| **surface / 事件日志** | 只追加的事件序列，模型看到的历史**从它派生** | 决定了压缩、回放、trace 全都统一 |

DSH 的核心不变量，直接抄这句当你的设计原则：

> **Model-visible ⟺ logged.** 任何进入模型请求的内容，必须能从日志重建。

好处：你的上下文压缩只需要"改日志 + 重新派生"，不需要在内存里维护第二份 history。这一个决定能省你至少两天。

**状态机（照着写）**

```
idle
 └─(claim input)─> step_start ─> model_request ─> assistant_msg
                                                    ├─(no tool)──> turn_end ─> idle
                                                    └─(tool calls)─> tool_exec ─> back to step_start
                              └─(max_steps / abort)─> turn_end
```

---

## 2. 主循环（伪代码，直接可实现）

```python
def run_turn(agent, user_input):
    log.append(UserMessage(user_input))
    steps = 0
    while steps < agent.max_steps:
        steps += 1
        msgs = derive_messages(log)          # 唯一的 history 来源
        resp = llm.stream(msgs, tools=agent.tool_schemas())

        if not resp.tool_calls:
            log.append(AssistantMessage(resp.content))
            return

        log.append(AssistantMessage(resp.content, resp.tool_calls))
        results = execute_tool_batch(resp.tool_calls)   # 见第 3 节
        for r in results:
            log.append(ToolResult(r))                   # 每个 call 必须有结果
    # 超步数：写一条终止原因，别静默返回
    log.append(Notice("max steps reached"))
```

**三个必须做对的点：**

1. **每个 tool_call 都必须有对应的 tool_result**，哪怕被拒绝、超时、找不到工具。少了这条，下一次请求会被模型 API 直接拒绝（tool_call 未配结果）。这是新手最常踩的坑，DSH 在失败步骤里专门"记录缺失的工具结果"。
2. **max_steps 要有**，并且是配置项，不是魔法数字。
3. **异常不能吃掉**：工具抛异常 → 变成 `is_error=True` 的 result 返回给模型，让它自己看到失败并改策略，而不是让整个 agent 崩掉。

---

## 3. 工具管线：分三段，别写成一坨 if

DSH 的顺序（我按你能落地的部分简化了）：

```
tool_call
  ↓
① pre_execute hooks    ← 参数校验、路径检查、权限判定、审计
  ↓ allow / deny / ask
② guards               ← 单调守卫：只许 deny 或放行，不许改写
  ↓
③ execute (工具本体)    ← 外面包 timeout / retry / metrics
  ↓
④ post_execute hooks   ← 结果截断、脱敏、追加提示
  ↓
⑤ tool_result          ← 唯一模型可见的结果
```

**关键设计（这一条最能体现你懂行）：**

- **被拒绝的调用也要走完 ④⑤**，产生一条 `is_error=True` 的 result。理由同第 2 节——模型必须看到"这次调用失败了"，否则 history 断裂。
- **审批挂在 ① 和 ② 之间**：先让 hook 判断"要不要问人"，再让 guard 做硬拦截。顺序反了，你就有办法绕过审批。
- **结果截断放 ④**，不要放工具里。这样所有工具共享一套预算，且能统一改。

---

## 4. 权限与人工确认（面试重点）

DSH 把审批结果定义成**闭合四元组，全部 fail-closed**：

| 结果 | 含义 | 调用方行为 |
|---|---|---|
| `allowed-once` | 仅这一次放行 | 执行 |
| `rejected` | 人明确拒绝 | 拒绝 |
| `cancelled` | 请求被撤回 | 拒绝 |
| `unavailable` | **没有应答者 / 应答者抛异常** | 拒绝 |

> 只有 `allowed-once` 算通过。**"没人能回答" = 拒绝**，不是放行。你的实现必须复制这个语义——这是安全设计里最容易写错的地方。

**两级策略（会话级）**

- `ask`（默认）：交给应答者链，链走到底 = `unavailable`
- `never`：不进应答者，直接确定性返回 `rejected`（无人值守/CI 场景）

`never` 必须在**分发之前**执行，否则后注册的应答者能绕过它。

**两个容易忽略的细节**

1. **审批事件只进审计日志，不进模型 transcript**。模型看到的只有"工具结果"和"当前权限状态快照"。别把审批过程喂给模型，会污染上下文。
2. **审批请求里不要重复传工具参数**，只传 `call_id`，让 UI 去关联已经流式展示的调用。否则两份参数会漂移。

---

## 5. 上下文压缩（你项目的核心卖点）

### 5.1 触发阈值（直接用这套公式）

设 `W` = 模型窗口，`O` = 本次请求的输出预留，`B` = 余量（DSH 默认 65536）：

```
threshold = floor(min(W * 0.8, W - O - B))
retain    = 0.16 * (W - O)      # 逐字保留的近期历史预算
```

你的 mini 版可以简化成 `threshold = 0.8 * W`，但**把这三个量的关系讲出来**，比数字本身值钱。

### 5.2 两阶段缩减（顺序不能反）

```
压力 > threshold
  ↓
① 剪枝：无需模型调用，把超大工具结果做 head/middle/tail 截断
  ↓ 剪完还超？
② 摘要：调一次模型，把最旧的一段压成 checkpoint
  ↓
校验：摘要是"比被替换范围更小"吗？不是 → 回滚，不留痕
```

**先剪枝再摘要**是省钱的关键：很多情况剪完就够了，根本不用花那一次模型调用。

### 5.3 选区规则（三条硬约束）

1. **必须是"平衡"范围**：不能把 `tool_call` 和它的 `tool_result` 切开，否则历史断裂。
2. **不包含初始 system 节点**。
3. 两端按 surface **位置**取，不是按 seq 数值（替换会产生高 seq 落在旧位置的情况，这一点 DSH 文档专门警告过）。

### 5.4 替换方式（多数人写错的地方）

不是"在历史后面追加一条摘要"，而是：

- 追加一个 `compaction/summary` 事件（**只进日志，不进模型可见面**）
- 追加一条 **user message** 承载摘要，带 `surfaceOp: replace(start, end)` —— 意思是"这条新消息占据了旧范围的位置"
- 下一次模型请求时，**用当前来源重建 system head**（替换初始 system 节点，不是追加）

> 写错的后果：prompt 里同时存在旧指令和新摘要，模型行为飘、token 反而涨。

摘要承载格式（直接可用）：

```markdown
<compacted-summary>
……摘要正文……
</compacted-summary>
```

### 5.5 摘要 prompt（DSH 原文，可直译成中文用）

关键要求是**固定八段结构、每段必留、空段写 (none)**：

```markdown
你是一个压缩引擎。把上面的对话压缩成结构化 checkpoint，让另一个模型能无损接续工作。
严格按以下 Markdown 结构输出，保持顺序，用短句不用段落。空的一节写 "(none)"，绝不省略任何一节。

## Primary Request and Intent     —— 用户最初和演进中的目标，措辞重要处原样引用
## Key Technical Concepts        —— 技术栈、框架、模式、约定
## Files and Code                —— 精确路径、为何重要、关键改动
## Errors and Fixes              —— 报错：怎么解决的、相关用户反馈
## Pending Jobs                  —— 明确要求但尚未完成的工作
## Current Work                  —— checkpoint 时正在做什么
## Next Step                     —— 唯一的下一个动作，或 (none)
## Critical Context              —— 决策及理由、约束、用户偏好、未决问题

规则：
- 保留精确路径、命令、报错原文、标识符、数值、函数签名
- 忠实记录用户反馈和明确指令，尤其是纠正
- 不要提到本次压缩请求，也不要提到上下文被压缩过
- 只输出 checkpoint 文本，不要调用任何工具
- 若对话里已有 <compacted-summary>，那是上一版 checkpoint：保留仍然成立的事实，
  丢弃过时的，合并新信息成单一摘要，不要原样搬运
```

### 5.6 事务标记（崩溃安全）

压缩用 `start` / `summary` / `end` 三个日志事件括住：

- 先追加 `start`（等于加锁）
- 再生成摘要、写 `summary`
- 最后追加 `end`

**锁括住整个操作，最后才释放。** 好处：中途崩溃会留下"有 start 无 end"的可检测残留，而不是一个谎称"压缩已完成"的 end。

> 这一条是很好的面试素材：**"分布式锁的释放时机应该放在成功路径的最后，而不是 finally 里无脑释放。"**

---

## 6. 死循环检测（源码级算法，可直接抄）

DSH 的做法叫 **repeat-tool-reminder**，理念是 **observe-and-enrich, never veto**：不拦截调用，只注入提醒让模型自己发现。

```
key   = (tool_name, canonical_json(arguments))
        其中 canonical_json = 对对象做 deep key-sort 再 stringify
count = 连续相同 key 的次数
```

- 阈值分级：默认 `[3, 5, 8]` → 第 3 次温和提醒，第 5/8 次详细提醒（带工具名、次数、参数预览）
- **用户插话 → 重置计数**（跨用户消息的重复不算循环）
- **观测型工具（wait / 读 job 状态）成功后 → 重置计数**，因为它们本来就该被反复调用
- 参数预览要截断（默认 500 字符），但**检测用的 key 永远用完整参数**
- 提醒以 **user message（notice 源）** 注入，不是 system，不是错误

伪代码：

```python
def observe(agent, tool_name, args, result):
    if not result.is_error and matches_any(tool_name, restart_after):
        chains.pop(agent.id, None); return None
    if not tracked(tool_name): return None
    key = (tool_name, canonical_json(args))
    chain = chains.get(agent.id)
    count = chain.count + 1 if chain and chain.key == key else 1
    chains[agent.id] = Chain(key, count)
    if count not in thresholds: return None
    return Notice(gentle if count == thresholds[0] else detailed(...))
```

---

## 7. 代码骨架（Python 版）

```
mini_harness/
  events.py        # 事件类型：UserMessage / AssistantMessage / ToolCall / ToolResult / Notice
  log.py           # 只追加事件日志 + derive_messages()
  loop.py          # run_turn / run_step
  tools/
    registry.py    # @tool 装饰器：名字、JSON Schema、风险等级
    pipeline.py    # pre_execute → guards → execute(timeout) → post_execute
  approval.py      # ApprovalOutcome 四元组 + ask/never 策略 + 应答者链
  guard/
    repeat.py      # 第 6 节算法
    timeout.py
  compaction/
    tokens.py      # 简单估算：英文 ~4 字符/token，中文单独系数
    pruner.py      # head/middle/tail 截断（按 Unicode code point 切，别切坏代理对）
    summarize.py   # 第 5.5 节 prompt + 事务标记
  trace.py         # 每 step 记录：tokens / 耗时 / 工具 / 决策
  cli.py           # 入口
```

**关键接口签名（先把这些定死，再让 AI 填实现）**

```python
# log.py
def append(event: Event) -> None
def derive_messages(log) -> list[Message]          # 唯一 history 出口

# pipeline.py
def execute_tool_batch(calls: list[ToolCall], agent) -> list[ToolResult]
def pre_execute(call) -> Decision                  # allow | deny | ask
# 不变量：返回列表长度 == calls 长度，每个 call 必有一条 result

# approval.py
ApprovalOutcome = Literal["allowed-once", "rejected", "cancelled", "unavailable"]
async def request(agent, tool_name, call_id, reason) -> ApprovalOutcome  # fail-closed

# compaction/summarize.py
def compact_if_needed(agent, trigger: Literal["pressure", "overflow"]) -> Result | None
# 事务：append(start) → summarize → validate(shrink) → append(summary) → append(end)
```

**分层判据**：如果某个函数超过 60 行，说明你把策略混进了机制——拆出去挂到 hook 上。

---

## 8. Trace 记什么（一行一次 step）

```
[step 3] in=4820 out=312  llm=2.1s tool=read_file 0.03s approved=- 
[step 4] in=5132 out=118  llm=1.8s tool=edit_file 0.41s approved=yes(user)
```

一次运行结束汇总：`总 tokens / 总耗时 / step 数 / 工具调用数 / 审批次数 / 压缩次数`。
**这套东西就是你评测数据的来源**，别只打印不落盘——落成 JSONL，评测脚本直接读。

---

## 9. 评测集设计（你的数据来源）

**24 个任务，分三类（每类 8 个）**

| 类型 | 例子 | 考察 |
|---|---|---|
| 单文件改 | 改函数返回值、修一个 if 边界 | 基本工具循环 |
| 跨文件改 | 改接口后同步调用方 | 上下文管理、多步 |
| 长任务 | 读 5 个文件后重构 + 跑测试 | 压缩是否生效 |

**跑两组配置做 A/B**

- A：关闭压缩
- B：开启压缩（阈值 0.8）

**记录四个数**：任务成功率、平均 input tokens、平均 step 数、平均耗时。

**报告模板（简历直接用）**

> 24 任务评测集，A/B 对比：平均 input token −38%，长任务（≥8 step）成功率 62% → 83%，单任务平均耗时 +11%（压缩的代价）。

> ⚠️ 一定要报"代价"。只报收益的数字，面试官一眼看出是编的。

---

## 10. 明确不要抄的部分

| 不要抄 | 原因 |
|---|---|
| Cordis 插件框架 | 认知负担极高，跟"harness 原理"无关，两周能把你拖死 |
| session JSONL 版本迁移那一整套 | 产品化需求，你没有老数据要兼容 |
| session projection / 客户端增量渲染 | 这是 UI 层 |
| 类型品牌（Branded<Id>） | TS 产品级严谨性，Python 里加个 `NewType` 意思一下就行 |
| 多 provider 适配层 | 接一个 OpenAI 兼容协议就够 |
| i18n / 文档预算 / 100% 覆盖率 | 大厂 CI 要求，跟你项目无关 |

---

## 11. 三个可以写进简历的"我做了取舍"

这些是读完实现才能说出来的话，比功能列表值钱：

1. **"审批失败必须 fail-closed：没有应答者等于拒绝，不是放行。"**
2. **"压缩用日志事务（start/summary/end）括住，锁在成功路径最后释放，崩溃留下可检测残留而不是谎报完成。"**
3. **"剪枝先于摘要：不花模型调用就能把上下文拉回阈值，只有剪完还不够才摘要。"**

---

*参考来源：DSH `docs/architecture.md`（turn flow）、`docs/subsystems/approval.zh.md`、`docs/tool-execution-pipeline.zh.md`、`docs/subsystems/compaction.zh.md`、`packages/compaction/compaction-basic/README.zh.md`、`packages/guard/repeat-tool-reminder/src/index.ts`（MIT License, DeepSeek-AI）。*
