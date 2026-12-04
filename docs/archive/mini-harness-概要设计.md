> 已过时（2026-12-01 前）。现行文档见 README 与 docs/notes/。

---

# mini-harness 项目概要设计

> 版本 v1.0 · 定位：**本地运行的 Agent 运行时（harness）内核**
> 核心主张：不追求"又一个成品 agent"，而是**提出一个关于记忆载体的可验证假设，并用评测集证明它**。
> 参考：DeepSeek Harness（MIT，可借鉴实现）· Claude Code（闭源，**仅借鉴公开文档描述的设计思想，不读其代码**）

---

## 1. 项目定位

### 1.1 一句话

从零实现一个本地运行的 Agent harness 内核：模型与工具之间的那一层——主循环、工具管线、权限审批、上下文压缩、可观测，并附一套评测集，用 A/B 实验回答"**Agent 的记忆应该存在日志里，还是存在文档里**"。

### 1.2 要解决的问题

现有本地 Agent 的记忆设计分成两派，各有代价：

| 路线 | 代表 | 强项 | 弱项 |
|---|---|---|---|
| **账本（事件日志）** | DSH | 可回放、可派生任意视图、压缩可自动管理 | 人不可读、不可 review、不可 git 管理 |
| **文档（约定文件）** | Claude Code | 人可编辑、可版本控制、可协作 review | 只能承载"稳定规则"，无法记录过程、无事务 |

**没人公开回答：两者叠加到底有没有用？在什么任务上有用？** 这就是本项目要测的东西。

### 1.3 核心设计假设（H1）

> **H1**：记忆载体应该分层——**日志负责"发生过什么"（易失、可压缩），文档负责"永远成立的规则"（不易失、不参与压缩）**。双载体在长任务上优于单一日志，在短任务上无显著差异或多付 token 成本。

只要 H1 被证伪（"双载体没区别"），**也是有效结论**——写成"在 N 个任务上未观察到显著差异，说明短任务场景文档载体是冗余的"，同样是合格的研究结论。**不许改数据去迎合假设。**

### 1.4 明确不做（scope out）

- ❌ 沙盒 / 容器 / 多租户 / 并发调度（平台工程，与 harness 原理无关）
- ❌ Web UI / 桌面端 / 多 provider 适配（只接一个 OpenAI 兼容协议）
- ❌ 向量库 / embedding 检索（语义记忆交给外部 MCP，本体不做）
- ❌ 插件热插拔框架（不学 Cordis，用普通模块 + 注册表）
- ❌ 多用户、鉴权、计费

---

## 2. 系统架构

```
┌──────────────────────────────────────────────────────────┐
│  CLI / REPL                                    cli.py     │
│  · 单轮对话 · # 写约定 · /compact 手动压缩 · /trace 查看   │
└───────────────────────────┬──────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────┐
│  编排层  AgentLoop                            loop.py     │
│  · turn/step 状态机 · max_steps · 异常收敛                 │
│  · ContextAssembler ── 组装本轮 prompt                     │
│  · ToolPipeline     ── 批次执行工具                        │
│  · MemoryManager    ── 决定压缩时机                        │
└───────┬───────────────────────────────┬──────────────────┘
        │                               │
┌───────▼──────────────┐   ┌────────────▼─────────────────┐
│  记忆层（双载体）      │   │  能力层                        │
│  LogStore  事件日志    │   │  ToolRegistry  工具注册表      │
│  DocStore  约定文件    │   │  Approval      fail-closed    │
│  Compactor 压缩        │   │  Guard         重复/超时      │
│    ├ Pruner  剪枝      │   │  Subagent      子任务委派      │
│    └ Summarizer 摘要   │   │                               │
└───────┬──────────────┘   └────────────┬─────────────────┘
        │                               │
┌───────▼───────────────────────────────▼──────────────────┐
│  基础层                                                    │
│  LLMClient（OpenAI 兼容）· Tracer（JSONL）· Config         │
└──────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────┐
│  评测层  eval/（独立于运行时，不进 agent 进程）              │
│  task_set · runner · scorer · report                      │
└──────────────────────────────────────────────────────────┘
```

**分层原则**：上层只依赖接口，不依赖实现。记忆层与能力层之间无横向依赖。

---

## 3. 模块设计

### 3.1 模块清单

| # | 模块 | 文件 | 职责 | 依赖 | 估时 |
|---|---|---|---|---|---|
| M1 | 事件与日志 | `events.py` `log.py` | 事件类型、只追加日志、`derive_messages()` | — | 2d |
| M2 | 主循环 | `loop.py` | turn/step 状态机、上下文组装、工具批次调度 | M1 M3 M4 M5 | 3d |
| M3 | 工具层 | `tools/` | 注册表、JSON Schema、5 个内置工具、结果截断 | M1 | 3d |
| M4 | 权限审批 | `approval.py` | 四元组、ask/never 策略、应答者链、中断恢复 | M1 M3 | 1.5d |
| M5 | 记忆管理器 | `memory/` | 双载体（DocStore/LogStore）、组装策略、压缩触发 | M1 | 1d |
| M6 | 压缩 | `compaction/` | 剪枝 → 摘要 → 事务标记 → 收缩校验 | M1 M5 | 3d |
| M7 | 守卫 | `guard/` | 重复检测、超时策略 | M3 | 1d |
| M8 | 子 agent | `subagent.py` | 隔离子上下文、只回传结论 | M2 | 1.5d |
| M9 | 可观测 | `trace.py` | 每 step 结构化落盘 JSONL、运行汇总 | M1 | 1d |
| M10 | 评测 | `eval/` | 24 任务、runner、scorer、A/B 报告 | 全部 | 3d |

合计约 20 人日 → **12h/天 × 12 天**，留 2 天缓冲 = **2 周**。

### 3.2 关键接口契约

先定签名，再让实现填空。**契约由我（项目负责人）写，不由 AI 生成。**

```python
# ---------- M1 事件与日志 ----------
class Event(BaseModel):
    seq: int
    ts: float
    type: Literal[
        "turn_start", "turn_end",
        "user_message", "assistant_message",
        "tool_call", "tool_result",
        "approval_asked", "approval_decided",
        "compaction_start", "compaction_summary", "compaction_end",
        "notice",
    ]
    payload: dict

class LogStore:
    def append(self, type: str, payload: dict) -> Event: ...
    def read(self) -> list[Event]: ...
    def derive_messages(self, cfg: DeriveConfig) -> list[Message]:
        """唯一 history 出口。applied compaction 的 replace 在此生效。"""

# ---------- M2 主循环 ----------
class AgentLoop:
    def run_turn(self, user_input: str) -> TurnResult: ...
    def run_step(self) -> StepResult: ...

# ---------- M3 工具层 ----------
@dataclass
class ToolSpec:
    name: str
    schema: dict          # JSON Schema
    risk: Literal["read", "write", "danger"]
    handler: Callable

class ToolRegistry:
    def register(self, spec: ToolSpec) -> None: ...
    def schemas(self) -> list[dict]: ...

class ToolPipeline:
    def execute_batch(self, calls: list[ToolCall], agent) -> list[ToolResult]:
        """不变量：len(返回) == len(calls)，每个 call 必有一条 result（含被拒/异常）"""

# ---------- M4 审批 ----------
Outcome = Literal["allowed-once", "rejected", "cancelled", "unavailable"]

class Approval:
    async def request(self, agent, tool_name: str, call_id: str,
                      reason: str | None) -> Outcome:
        """fail-closed：无应答者 => unavailable => 调用方按拒绝处理"""

# ---------- M5/M6 记忆 ----------
class DocStore:
    def load(self) -> str:      # workspace/AGENTS.md + ~/.mini-harness/NOTES.md
        ...
    def append_note(self, text: str) -> None: ...

class MemoryManager:
    def assemble(self, log: LogStore, doc: DocStore, arm: Arm) -> Prompt:
        """arm ∈ {log, doc, both}，仅评测时切换，生产固定 both"""

class Compactor:
    def compact_if_needed(self, agent, trigger: Literal["pressure", "overflow"]
                          ) -> CompactResult | None: ...
```

### 3.3 核心不变量（写进 CI 断言）

1. **Model-visible ⟺ logged**：任何进入模型请求的内容都能从日志重建。
2. **每个 `tool_call` 必有一条 `tool_result`**，包括被拒绝、超时、工具不存在的情况。
3. **只有 `allowed-once` 放行**；`unavailable` 视同拒绝。
4. **被拒绝的调用仍然走完 `post_execute` 与 `tool_result`**（否则 history 断裂，API 会拒下一次请求）。
5. **日志只追加**；压缩是追加替换事件，不是删除旧事件。
6. **DocStore 内容只出现在 system prompt**，日志里仅记一条 `notice` 审计，不重复注入正文。

---

## 4. 关键设计决策

这张表是面试的主战场。每行都要能独立讲三分钟。

| # | 决策 | 选择 | 放弃的 | 理由 / 代价 |
|---|---|---|---|---|
| D1 | history 来源 | 从事件日志派生 | 内存里维护消息数组 | 单一真相；压缩只需改日志+重新派生。代价：每次组装有投影开销 |
| D2 | 隔离方式 | 进程内 + 工作目录约束 + 权限拦截 | 容器 / MicroVM | 威胁模型是"自己用自己的机器"；上容器是平台工程，收益与成本不成比例 |
| D3 | 记忆载体 | **双载体（H1）** | 单一日志 / 单一文档 | 生命周期不同；假设本身待评测验证 |
| D4 | 压缩顺序 | 先剪枝、再摘要 | 直接摘要 | 剪枝不花模型调用；很多情况下剪完就够，直接省掉一次调用 |
| D5 | 压缩归属 | 独立事务（start/summary/end） | 直接改写 history | 崩溃安全：残留可检测，不会谎报完成；锁在成功路径最后释放 |
| D6 | 压缩后系统提示 | **重建 system head** | 追加一条摘要消息 | 追加会导致旧指令与新摘要并存，模型行为飘、token 反涨 |
| D7 | 审批结果语义 | fail-closed 四元组 | 布尔值 | "没人能回答"必须等于拒绝；布尔会让未配置场景静默放行 |
| D8 | 死循环处理 | 注入提醒（不拦截） | 直接中断 | 模型常能自行纠正；硬中断会浪费已完成的步骤。代价：可能多跑几步 |
| D9 | 工具结果截断位置 | `post_execute` 钩子 | 写在每个工具内部 | 统一预算、统一改；工具无需感知上下文大小 |
| D10 | 插件机制 | 普通模块 + 注册表 | Cordis 式插件树 | 认知成本；本项目要的是机制可解释，不是可热插拔 |

---

## 5. 关键流程

### 5.1 一轮对话

```
run_turn(user_input)
 ├─ log.append(turn_start)
 ├─ log.append(user_message)
 ├─ loop: steps < max_steps
 │   ├─ prompt = assemble(system=doc, tools, history=derive(log), arm)
 │   ├─ resp = llm.stream(prompt)
 │   ├─ if no tool_calls: log.append(assistant_message); break
 │   ├─ log.append(assistant_message with tool_calls)
 │   ├─ results = pipeline.execute_batch(calls)   # 每个 call 一条 result
 │   ├─ for r in results: log.append(tool_result)
 │   └─ compactor.compact_if_needed(agent, "pressure")
 └─ log.append(turn_end)
```

### 5.2 工具执行（含审批）

```
tool_call
  ↓ ① pre_execute 钩子：参数校验 / 路径检查 / 判定 allow|deny|ask
  ↓ ② if ask: outcome = approval.request(...)   # fail-closed
  ↓ ③ guards：重复检测 / 超时（只 deny 或放行，不改写）
  ↓ ④ execute（timeout 包裹，异常 → is_error 结果）
  ↓ ⑤ post_execute：结果截断 / 脱敏 / 附加提醒
  ↓ ⑥ tool_result（唯一模型可见结果）
```

### 5.3 压缩事务

```
pressure > threshold
 ├─ ① prune：截断超大工具结果（无模型调用）
 ├─ ② 仍超阈值？ → 选最旧的"平衡范围"（不拆 tool 配对、不含 system）
 ├─ ③ log.append(compaction_start)        # 加锁
 ├─ ④ summarize（一次模型调用，八段结构）
 ├─ ⑤ 校验：摘要是否比被替换范围更小？否 → 回滚，写 compaction_end(error)
 ├─ ⑥ log.append(compaction_summary)      # 只进日志，不进可见面
 ├─ ⑦ log.append(user_message, surfaceOp=replace(start,end))
 └─ ⑧ log.append(compaction_end)          # 成功路径最后释放
```

---

## 6. 评测方案（项目的灵魂）

### 6.1 实验设计

| 项 | 设定 |
|---|---|
| **自变量** | 记忆载体 `arm ∈ {log, doc, both}` |
| **控制变量** | 同一主循环、同一工具集、同一模型、同一任务、temperature=0 |
| **任务集** | 24 个任务，三类各 8 个 |
| **重复** | 每 arm 每任务跑 2 次（降噪），共 24×3×2 = **144 次运行** |
| **指标** | 成功率、input tokens、step 数、wall time、压缩次数 |

**任务分类**

| 类 | 例子 | 考察 |
|---|---|---|
| 短任务（≤3 step） | 改一个函数返回值、修边界条件 | 文档载体是否带来冗余成本 |
| 跨文件任务 | 改接口后同步 3 个调用方 | 上下文管理 |
| 长任务（≥8 step） | 读 5 文件后重构 + 跑测试 | 压缩是否生效、双载体是否占优 |

### 6.2 执行纪律

- **先跑 8 任务 pilot**，验证 runner/scorer 正确，再全量——否则你会在 144 次跑完才发现评分脚本是错的。
- 用**便宜模型**跑评测（任务设计成小模型也能做），控制成本。
- 结果落 `eval/results/<arm>/<task>/<run>.json`，报告由脚本生成，**不手改数字**。

### 6.3 报告模板（简历直接用）

> 24 任务 × 3 组 × 2 次 = 144 次运行。双载体 vs 单日志：长任务成功率 62% → 83%，input token −9%；短任务 token +12%（文档载体的固定开销）。结论：按任务长度自适应装载约定文件。

> ⚠️ **必须同时报收益和代价。** 只报收益的数字，面试官一眼看出是编的。

### 6.4 消融实验（可选加分）

- 关闭压缩 → 量化压缩的贡献
- 关闭重复检测 → 量化死循环治理的贡献
- 关闭审批 → 不测（安全项，无法用成功率衡量）

---

## 7. 技术栈与目录

```
mini-harness/
  pyproject.toml
  AGENTS.md                 # 本项目的约定文件（DocStore 读取对象）
  src/mini_harness/
    events.py               # M1
    log.py                  # M1
    loop.py                 # M2
    context.py              # M2 ContextAssembler
    tools/
      registry.py           # M3
      pipeline.py           # M3
      builtin/
        read.py write.py edit.py grep.py bash.py
    approval.py             # M4
    memory/
      doc_store.py          # M5
      manager.py            # M5
    compaction/
      tokens.py             # 估算：英文 ~4 字符/token，中文单独系数
      pruner.py             # M6 head/middle/tail
      summarizer.py         # M6 + 事务
    guard/
      repeat.py             # M7
      timeout.py            # M7
    subagent.py             # M8
    trace.py                # M9
    llm.py                  # 基础层
    config.py
    cli.py
  eval/
    tasks/                  # 24 个任务定义（yaml）
    runner.py
    scorer.py
    report.py
  tests/
  docs/design.md            # 本文件
```

**技术选型**：Python 3.11+ / `pydantic` 做 schema 与事件校验 / `httpx` 调 LLM / 标准库 `subprocess` 跑 bash / 无 Web 框架 / 无 DB。

---

## 8. 里程碑（2 周 / 12h 每天）

| 阶段 | 交付 | 验收判据 |
|---|---|---|
| **D1-2** | M1 + CLI 骨架 + 一个 `read` 工具，端到端跑通一次"读文件→回答" | 一条命令能跑完一轮，日志可读 |
| **D3-5** | M3 五个工具 + M2 主循环完整 | 连续 10 轮不崩，每个 call 都有 result |
| **D6-7** | M5 双载体 + M4 审批（含中断恢复） | 危险操作会挂起，拒绝后 history 不断裂 |
| **D8-10** | M6 压缩全链路 + M7 守卫 + M9 trace | 压到 3 万 token 的任务能跑完，`/compact` 可用 |
| **D11** | M8 子 agent | 主上下文不被子任务污染 |
| **D12-13** | M10 评测：pilot → 全量 144 次 | 报告由脚本生成 |
| **D14** | 文档 + demo 录屏 + 简历定稿 + 答辩自测 | 每个决策能讲三分钟 |

**卡点不放水**：D2 的端到端跑不通，停下来重新评估，不要往下堆功能。

---

## 9. 风险与降级

| 风险 | 概率 | 影响 | 应对 |
|---|---|---|---|
| 工具质量被低估（文件编码/二进制/超长输出） | 高 | 高 | 预留 3 天做脏活；每个工具先写 20 个边界用例 |
| 评测成本超预算 | 中 | 中 | 小模型 + 先 pilot 8 任务；任务全部设计成可自动判分 |
| **H1 被证伪（双载体无差异）** | 中 | 低 | 如实报告，改叙事为"验证了冗余性"，仍是有效结论 |
| AI 写的代码讲不出来 | 高 | **高** | 每周答辩自测：让 AI 扮演面试官追问代码 10 层，答不上就重写 |
| 范围蔓延（想加 UI / 沙盒） | 中 | 高 | 回看 1.4 节的 scope out，一律不动 |
| 压缩实现拖期 | 中 | 中 | 降级：先只做剪枝，不做摘要；摘要作为 v1.1 |

---

## 10. 简历与答辩要点

### 10.1 简历描述（定稿方向）

```
项目：mini-harness —— 本地 Agent 运行时内核
· 实现 turn/step 状态机与三段式工具管线，工具调用与结果严格配对，
  拒绝/异常均产生 is_error 结果，保证 history 不断裂
· 设计双载体记忆：只追加事件日志（可回放、自动压缩）+ 项目约定文件
  （常驻 system prompt、可版本控制），压缩后重建 system head
· 实现 fail-closed 审批（四元组，无应答者即拒绝）与压缩事务
  （start/summary/end，崩溃留下可检测残留）
· 自建 24 任务评测集，3 组 × 2 次 A/B：长任务成功率 62%→83%，
  input token −9%，短任务 token +12%
```

### 10.2 必答的三分钟

1. **为什么 history 从日志派生，而不是内存维护？** → D1
2. **为什么压缩后要重建 system head？** → D6，说清"追加会双份指令"
3. **为什么审批用四元组而不是布尔？** → D7，说清"没人回答≠放行"
4. **为什么不上容器沙盒？** → D2，说清威胁模型
5. **H1 的结论是怎么来的？** → 评测设计 + 代价数据

### 10.3 一句话定位（面试开场用）

> "我做了一个本地 Agent 运行时内核，重点不是功能多，而是**每个设计决策都有取舍记录，记忆方案有 A/B 数据支撑**。"

---

## 附录 A：与参考实现的边界

| 借鉴 DSH（MIT） | 借鉴 Claude Code（仅公开文档思想） |
|---|---|
| turn/step 划分 | 约定文件分层（项目/local/user） |
| 三段式工具管线 | 渐进加载（常驻 vs 按需） |
| 压缩事务与收缩校验 | 压缩指令可配置（"压缩时保留 X"） |
| 重复调用检测算法 | `/init`、`#` 快速记录 |
| 审批四元组 fail-closed | 常驻 system prompt 不被压缩 |

**合规红线**：Claude Code 闭源——不读代码、不抄实现，只借鉴文档描述的行为设计。DSH 为 MIT，可借鉴并保留版权声明。

## 附录 B：详细技术笔记

实现细节（阈值公式、摘要 prompt、重复检测伪代码、代码骨架）见同目录 `mini-harness-设计笔记.md`。
