> 已过时（2026-12-01 前）。现行文档见 README 与 docs/notes/。

---

# mini-harness 详细设计

> 配套 `mini-harness-概要设计.md`。那份回答"做什么、为什么"，这份回答"**怎么定义、怎么算、怎么测**"。
> 用法：每个模块的「接口契约」直接给 AI 生成实现；「边界与验收」用来验收 AI 的产出。
> **契约和验收标准由项目负责人（你）写，实现不由你写。**

---

## 目录

M1 事件与日志 · M2 主循环 · M3 工具层 · M4 权限审批 · M5 双载体记忆
M6 上下文压缩 · M7 守卫 · M8 子 agent · M9 可观测 · M10 评测
附录 A 测试策略 · 附录 B 里程碑验收清单

---

# M1 事件与日志

## M1.1 职责边界

**做**：定义事件类型与字段约束；只追加写入；提供唯一的 history 投影出口 `derive_messages()`。
**不做**：不做压缩决策（M6）；不做 UI 渲染；不做网络。

## M1.2 事件类型（完整字段表）

`seq` 从 1 开始单调递增，不跳号；`ts` 为 unix 秒（float）；`payload` 按 type 校验，缺字段抛 `EventSchemaError`。

| type | payload 必填字段 | 类型 | 模型可见 |
|---|---|---|---|
| `turn_start` | `turn_id: str`, `input_source: str` | — | ❌ |
| `turn_end` | `turn_id: str`, `reason: str` \| null, `steps: int` | — | ❌ |
| `user_message` | `text: str`, `source: 'user'｜'notice'｜'checkpoint'` | — | ✅ |
| | （checkpoint 额外）`shadowed_seqs: list[int]` | | |
| `assistant_message` | `text: str` \| null, `tool_calls: list[ToolCall]` | `ToolCall = {call_id, name, arguments: dict}` | ✅ |
| `tool_result` | `call_id: str`, `name: str`, `content: str`, `is_error: bool` | — | ✅ |
| | `truncated: bool`, `duration_ms: int` | | |
| `approval_asked` | `request_id: str`, `tool_name: str`, `call_id: str`, `reason: str` \| null | — | ❌ 审计 |
| `approval_decided` | `request_id: str`, `outcome: Outcome`, `decided_by: str` | — | ❌ 审计 |
| `compaction_start` | `turn_id: str` \| null | — | ❌ |
| `compaction_summary` | `summary_text: str`, `shadowed_seqs: list[int]`, `shadowed_tokens: int`, `summary_tokens: int` | — | ❌ |
| `compaction_end` | `error: str` \| null | — | ❌ |
| `notice` | `text: str`, `kind: str` | — | ✅（渲染为 user 消息）|

**设计约束**：`tool_call` **不单独成事件**，它内嵌在 `assistant_message.tool_calls` 里。理由：单一真相，避免"call 事件与 message 内容不一致"这类 bug。

## M1.3 接口契约

```python
class LogStore:
    def append(self, type: EventType, payload: dict) -> Event:
        """追加事件。校验 payload；seq = 上一条 + 1；写盘后返回。抛 EventSchemaError。"""

    def read(self) -> list[Event]:
        """按 seq 升序返回全部事件。"""

    def last_seq(self) -> int: ...

    def derive_messages(self) -> list[Message]:
        """唯一 history 出口。见 M1.4。"""

    def token_estimate(self) -> int:
        """当前 surface 的估算 token，供 M6 判断压力。"""
```

## M1.4 derive_messages 算法（逐步可执行）

```
输入：events（seq 升序）

第 1 步 收集两套集合
    shadowed     = ∪ { e.payload.shadowed_seqs for e in events
                       if e.type == "compaction_summary" }
    checkpoints  = [ e for e in events
                     if e.type == "user_message" and e.payload.source == "checkpoint" ]
    anchor_of    = { min(c.payload.shadowed_seqs): c for c in checkpoints }

第 2 步 顺序扫描，构建 surface
    surface = []
    for e in events:
        if e.seq in shadowed:            # 被压缩遮蔽的节点
            if e.seq in anchor_of:       # 它就是锚点位置
                surface.append(render(anchor_of[e.seq]))
            continue
        if e.type == "user_message":     surface.append(("user", e.payload.text))
        if e.type == "assistant_message":surface.append(("assistant", text, tool_calls))
        if e.type == "tool_result":      surface.append(("tool", call_id, content, is_error))
        if e.type == "notice":           surface.append(("user", e.payload.text))
        # 其余 type 一律跳过

第 3 步 工具结果合并
    连续的 ("tool", ...) 合并进同一个 role="tool" 消息批次
    （OpenAI 协议要求：一条 assistant 的多个 tool_calls，其 results 必须连续）

第 4 步 返回
```

**四条硬规则**

1. **锚点定位法**：checkpoint 放在 `min(shadowed_seqs)` 的原位置，**不按 seq 数值比较位置**。原因：替换后 surface 里的 seq 不再单调，按数值插入会错位。
2. **`shadowed_seqs` 是权威集合**，不信 `[start, end]` 区间（区间在多次压缩后会重叠）。
3. **notice 渲染为 user 角色**，不是 system。理由：system 内容被视为不可协商的指令，而提醒是"给模型的观察"。
4. **`compaction_summary` 本身不产生消息**，它只提供 `shadowed_seqs`；可见的 checkpoint 文本来自那条 `source=checkpoint` 的 user_message。

## M1.5 token 估算

```python
def estimate(text: str) -> int:
    cjk = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
    other = len(text) - cjk
    return math.ceil(other / 4 + cjk / 1.5)
```

已知偏差（写进注释，不要假装精确）：JSON Schema、代码块会被低估约 15%。**这是启发式，不是 tokenizer。**

## M1.6 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | append 缺必填字段 | 抛 `EventSchemaError`，日志不变 |
| 2 | 连续 append 100 条 | seq = 1..100，无跳号 |
| 3 | 日志文件末尾被截断半行 | `read()` 忽略残行并记 warning，不崩 |
| 4 | 一次压缩 + derive | 被遮蔽节点消失，checkpoint 出现在原位置 |
| 5 | 两次连续压缩（二次压缩包含首次 checkpoint） | 只剩最新 checkpoint，位置正确 |
| 6 | assistant 带 3 个 tool_calls，只有 2 个 result | derive 抛 `UnpairedToolCallError`（见 M3 不变量） |
| 7 | 纯中文 1000 字 | `estimate` 在 600~750 之间 |
| 8 | 10 万条事件 | `derive_messages()` < 200ms |

---

# M2 主循环

## M2.1 状态机（完整迁移表）

状态：`IDLE` `TURN_OPEN` `BUILD_PROMPT` `WAIT_MODEL` `EXEC_TOOLS` `WAIT_APPROVAL` `CLOSING` `ABORTED`

| 当前 | 事件 | 守卫 | 动作 | 下一状态 |
|---|---|---|---|---|
| IDLE | 收到用户输入 | 非空 | append `turn_start` + `user_message` | TURN_OPEN |
| TURN_OPEN | — | steps < max_steps | 组装 prompt | BUILD_PROMPT |
| BUILD_PROMPT | — | — | 调 LLM | WAIT_MODEL |
| WAIT_MODEL | 返回无 tool_calls | — | append `assistant_message` | CLOSING |
| WAIT_MODEL | 返回有 tool_calls | — | append `assistant_message` | EXEC_TOOLS |
| WAIT_MODEL | 抛错 | retry < 2 | 退避重试（1s, 3s） | BUILD_PROMPT |
| WAIT_MODEL | 抛错 | retry ≥ 2 | append `notice` | CLOSING |
| EXEC_TOOLS | 需审批 | policy=ask | 调 M4 | WAIT_APPROVAL |
| EXEC_TOOLS | 全部完成 | — | append 全部 `tool_result` | TURN_OPEN |
| WAIT_APPROVAL | 用户答复 | — | 继续该工具或拒绝 | EXEC_TOOLS |
| WAIT_APPROVAL | 用户新输入 | — | 审批 `cancelled` | ABORTED |
| TURN_OPEN | — | steps ≥ max_steps | append `notice` + `turn_end` | CLOSING |
| CLOSING | — | — | 追加 `turn_end` | IDLE |
| ABORTED | — | — | 追加 `turn_end(reason=aborted)` | IDLE |

**不可逆约束**：`TURN_OPEN` 只能从 `EXEC_TOOLS` 或 `IDLE` 进入；任何状态下 `steps` 不得减少。

## M2.2 接口契约

```python
@dataclass
class TurnResult:
    turn_id: str
    steps: int
    reason: Literal["completed", "max_steps", "error", "aborted"]
    final_text: str | None

class AgentLoop:
    def __init__(self, log: LogStore, tools: ToolRegistry,
                 pipeline: ToolPipeline, memory: MemoryManager,
                 compactor: Compactor, tracer: Tracer, cfg: LoopConfig): ...

    def run_turn(self, user_input: str) -> TurnResult: ...

    def _build_prompt(self) -> Prompt:
        """见 M2.3。唯一组装入口。"""
```

```python
@dataclass
class LoopConfig:
    max_steps: int = 25
    max_retries: int = 2
    retry_backoff_s: tuple[float, ...] = (1.0, 3.0)
    compress_check: Literal["each_step", "before_request"] = "before_request"
```

## M2.3 prompt 组装（顺序固定，评测时唯一可变量是 arm）

```python
def _build_prompt(self):
    parts = []
    doc = self.memory.doc_text_for(self.cfg.arm)   # arm ∈ {log, doc, both}
    if doc: parts.append(doc)
    parts.append(BASE_SYSTEM_PROMPT)               # 常量，见下
    return Prompt(
        system="\n\n".join(parts),
        tools=self.tools.schemas(),
        messages=self.log.derive_messages(),
    )
```

`BASE_SYSTEM_PROMPT` 常量（短，且不含任何工具说明——工具说明走 schema，不重复）：

```
You are a coding agent running in a local workspace.
Use the provided tools to inspect and modify files. Prefer reading before editing.
When a tool fails, inspect the error before retrying with the same arguments.
Finish by stating what you changed.
```

**为什么 doc 在 system 而不是 user**：system 不参与压缩、不受 `surface_op` 影响，天然满足"常驻"语义。同时避免文档内容混进 history 被重复计入 token。

## M2.4 run_turn 伪代码

```python
def run_turn(self, user_input):
    turn_id = new_id()
    log.append("turn_start", {"turn_id": turn_id, "input_source": "user"})
    log.append("user_message", {"text": user_input, "source": "user"})
    steps = 0
    while steps < cfg.max_steps:
        if cfg.compress_check == "before_request":
            self.compactor.compact_if_needed(self, "pressure")
        steps += 1
        prompt = self._build_prompt()
        try:
            resp = self.llm.stream(prompt)          # 内部含重试，见 M2.1
        except LLMFinalError as e:
            log.append("notice", {"text": f"model error: {e}", "kind": "llm_error"})
            return self._close(turn_id, steps, "error", None)
        if not resp.tool_calls:
            log.append("assistant_message", {"text": resp.text, "tool_calls": []})
            return self._close(turn_id, steps, "completed", resp.text)
        log.append("assistant_message",
                   {"text": resp.text, "tool_calls": [c.model_dump() for c in resp.tool_calls]})
        results = self.pipeline.execute_batch(resp.tool_calls, self)   # 保证一一对应
        for r in results:
            log.append("tool_result", r.model_dump())
    log.append("notice", {"text": f"max steps ({cfg.max_steps}) reached", "kind": "max_steps"})
    return self._close(turn_id, steps, "max_steps", None)
```

## M2.5 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 模型一直返回 tool_calls | 到 max_steps 停，`reason=max_steps`，有 notice |
| 2 | 模型连续 3 次抛错 | 重试 2 次后 `reason=error`，不抛到上层 |
| 3 | 一轮内 5 个 step | 每条 assistant 都有配对 result |
| 4 | 工具批量里第 2 个抛异常 | 第 2 个是 `is_error=True`，其余正常 |
| 5 | 达到 max_steps 后用户再发对话 | 新 turn 正常开始，状态机不残留 |
| 6 | 空输入 | IDLE 拒绝，不进状态机 |
| 7 | arm=log 时不加载 doc | system 里无 doc 内容 |

---

# M3 工具层

## M3.1 五个内置工具（完整契约）

### `read`

| 项 | 规格 |
|---|---|
| 参数 | `path: str`, `offset: int = 1`, `limit: int = 2000` |
| 风险 | `read` |
| 返回 | 带行号文本：`   12→content` |
| 截断 | 单次最多 2000 行；超长按 `offset` 分页，返回尾部提示"还有 N 行，用 offset 继续" |
| 边界 | 二进制（前 8KB 含 `\x00`）→ `is_error`，提示"binary file, N bytes" |
| 边界 | 文件不存在 → `is_error`，附父目录前 10 个文件名（帮模型自己纠错） |
| 边界 | GBK/UTF-8 混杂 → 用 `errors="replace"` 读，不崩 |
| 边界 | 权限不足 → `is_error`，附 OS 错误原文 |

### `write`

| 项 | 规格 |
|---|---|
| 参数 | `path: str`, `content: str` |
| 风险 | `write`（需审批） |
| 行为 | 覆盖写；父目录不存在时创建（在 workspace 内） |
| 边界 | 路径逃出 workspace（`../`）→ **拒绝**，`is_error`，提示允许根目录 |
| 边界 | 目标已存在且 > 1MB 且内容是二进制 → 拒绝 |

### `edit`

| 项 | 规格 |
|---|---|
| 参数 | `path`, `old_string`, `new_string`, `replace_all: bool = False` |
| 风险 | `write`（需审批） |
| 匹配 | 精确字符串匹配（不做模糊/缩进归一）；`old_string` 必须**恰好出现 1 次** |
| 边界 | 出现 0 次 → `is_error`，返回"未找到"，并附最相似的 3 行（用 difflib） |
| 边界 | 出现 >1 次且 `replace_all=False` → `is_error`，附各出现位置行号 |
| 边界 | `old_string == new_string` → 拒绝，`is_error`（无效调用） |
| 边界 | CRLF 文件 | 保留原换行符，不整体改写 |

### `grep`

| 项 | 规格 |
|---|---|
| 参数 | `pattern: str`（正则）, `path: str = "."`, `include: str` \| null |
| 风险 | `read` |
| 返回 | `path:line:content` |
| 截断 | 最多 250 条；超限时返回"前 250 条，共 N 条"，并建议缩小 `include` |
| 边界 | 正则语法错误 → `is_error`，附 Python re 的错误原文 |
| 边界 | 跳过 `node_modules` `.git` `__pycache__` `.venv` `dist` `build` |

### `bash`

| 项 | 规格 |
|---|---|
| 参数 | `command: str`, `timeout_ms: int = 60000` |
| 风险 | `danger`（需审批，且默认每次问） |
| 返回 | `exit_code` + `stdout` + `stderr` 合并文本 |
| 截断 | 输出超 30000 字符 → 头 18000 + `\n...[truncated N chars]...\n` + 尾 12000 |
| 超时 | 到点 `SIGKILL`，`is_error`，返回已产生的部分输出 |
| 边界 | cwd 限定在 workspace；命令里含 `cd /` 允许，但工作目录仍是 workspace |
| 边界 | 退出码非 0 但 stderr 为空 → 仍 `is_error`，附 `exit_code` |

## M3.2 结果截断策略（统一在 `post_execute`，不在工具内部）

```python
def truncate(content: str, budget: int) -> tuple[str, bool]:
    if len(content) <= budget: return content, False
    head = int(budget * 0.6); tail = budget - head - 40
    return (content[:head]
            + f"\n...[truncated {len(content)-head-tail} chars]...\n"
            + content[-tail:]), True
```

预算：`read` 30000、`grep` 20000、`bash` 30000、`write`/`edit` 2000（回执很短）。

**为什么不写在工具里**：预算随上下文压力动态变化（M6 会二次剪枝），工具不该感知上下文。

## M3.3 接口契约

```python
class ToolRegistry:
    def register(self, spec: ToolSpec) -> None: ...
    def schemas(self) -> list[dict]:
        """OpenAI function-calling 格式；只含 name/description/parameters。"""
    def get(self, name: str) -> ToolSpec:
        """未知名称抛 UnknownToolError。"""

class ToolPipeline:
    def execute_batch(self, calls: list[ToolCall], agent) -> list[ToolResult]:
        """
        不变量（CI 断言）：
          len(返回) == len(calls)
          每个 call_id 恰好一条 result
          任何异常路径都产出 is_error=True 的 result
        并发：只读工具（read/grep）可并发，写类（write/edit/bash）串行。
        """
```

## M3.4 边界与验收（每个工具至少 6 条）

见 M3.1 各表的"边界"行，全部转成单元测试。**工具层的测试数量应占全项目 40%**——这是收益最高的地方。

---

# M4 权限审批

## M4.1 结果语义（闭合四元组，全部 fail-closed）

| 值 | 含义 | 调用方行为 |
|---|---|---|
| `allowed-once` | 仅本次放行 | 执行 |
| `rejected` | 明确拒绝 | 不执行，产出 `is_error` result |
| `cancelled` | 请求被撤回（用户打断/超时） | 不执行，产出 `is_error` result |
| `unavailable` | **无应答者 / 应答者抛异常 / 返回值非法** | 不执行，产出 `is_error` result |

**唯一放行值是 `allowed-once`。** `unavailable` 必须等价于拒绝，不能静默放行。

## M4.2 策略

| policy | 行为 |
|---|---|
| `ask`（默认） | 交给应答者链；链走完无人应答 → `unavailable` |
| `never` | **不调用应答者**，确定性返回 `rejected`（无人值守/CI） |

`never` 必须在分发**之前**判定，否则后注册的应答者能绕过。

## M4.3 接口契约

```python
Answerer = Callable[[ApprovalRequest], Awaitable[Outcome | None]]
# 返回 None = 我不处理，交给下一个；返回 Outcome = 我拍板

class Approval:
    def __init__(self, answerers: list[Answerer], policy: Policy = "ask"): ...

    async def request(self, agent, tool_name: str, call_id: str,
                      reason: str | None = None,
                      timeout_s: float = 300) -> Outcome:
        """
        1. append approval_asked（审计，不进模型可见面）
        2. policy == "never" → outcome = "rejected"，跳 3-5
        3. 依序调用 answerer，第一个返回非 None 的胜出
        4. 全部 None / 超时 / 抛异常 / 返回值不在四元组内 → "unavailable"
        5. append approval_decided
        6. 返回 outcome（无论哪个分支，审计对必须成对）
        """
```

## M4.4 CLI 应答者（唯一内置实现）

```
⚠ 危险操作请求：bash
   command: rm -rf build/

允许？ [y] 仅本次  [n] 拒绝  [a] 本会话内该工具全部允许  [d] 查看详情
```

- `y` → `allowed-once`
- `n` → `rejected`
- `a` → 写入本会话的 allowlist，后续同工具直接 `allowed-once`
- `d` → 打印完整参数，**然后重新提问**（不能因为看了详情就默认允许）
- Ctrl+C / 新输入到达 → `cancelled`

## M4.5 为什么是四元组而不是布尔

布尔只有两个状态，会把三件不同的事压平：
- "人拒绝了"（rejected）
- "人根本没看到/来不及看"（cancelled）
- "系统里没配审批通道"（unavailable）

后两者在布尔下都会变成"false → 拒绝"，**看起来行为一致，但审计和排障完全不同**：你需要知道是"人不同意"还是"没人管"。而且一旦有人写成 `if not approved: pass`（把拒绝当成跳过而不是终止），漏洞就出来了。

## M4.6 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 无应答者 | `unavailable`，工具产出 `is_error` result |
| 2 | 应答者抛异常 | `unavailable`，不向上抛 |
| 3 | 应答者返回 `"ok"`（非法值） | 归一化为 `unavailable` |
| 4 | policy=never + 有应答者 | 应答者**不被调用**，返回 `rejected` |
| 5 | 审批中用户发新消息 | 返回 `cancelled`，该 call 有 `is_error` result |
| 6 | 审批被拒后继续下一轮 | history 完整（assistant 有 3 call，就有 3 result） |
| 7 | 每次审批 | `approval_asked` / `approval_decided` 严格成对 |
| 8 | 审计事件 | 不出现在 `derive_messages()` 结果里 |

---

# M5 双载体记忆

## M5.1 载体定义

| 载体 | 介质 | 生命周期 | 谁写 | 进 prompt 的方式 |
|---|---|---|---|---|
| **DocStore** | `AGENTS.md`（workspace）+ `NOTES.md`（`~/.mini-harness/`） | 跨会话持久 | 人 + `#` 命令 | 拼在 **system** 开头 |
| **LogStore** | 只追加事件日志 | 单会话 | 运行时自动 | `derive_messages()` 进 messages |

## M5.2 arm 语义（评测自变量，生产固定 `both`）

| arm | system 含 doc | messages 含 history | 用途 |
|---|---|---|---|
| `log` | ❌ | ✅ | 对照 A（纯账本） |
| `doc` | ✅ | ✅ | 对照 B（文档 + 历史，但不压缩） |
| `both` | ✅ | ✅ + 压缩 | 实验组（目标态）|

> 注：`log` 与 `doc` 的差别只是"有没有约定文件"；压缩开关单独作为消融项（见 M10.4），不与 arm 混在一起。**一个实验只动一个变量。**

## M5.3 接口契约

```python
class DocStore:
    MAX_BYTES = 32_000            # 超限截断并告警，防止 doc 吃掉全部预算
    def load(self) -> str:
        """顺序拼接：workspace/AGENTS.md → ~/.mini-harness/NOTES.md，各加来源标注。"""
    def append_note(self, text: str) -> None:
        """追加到 workspace/AGENTS.md 末尾，带时间戳注释。"""
    def stats(self) -> dict:
        """{path, bytes, tokens} —— 用于在 trace 里单独计量 doc 的 token 成本。"""

class MemoryManager:
    def doc_text_for(self, arm: str) -> str:
        return self.doc.load() if arm in ("doc", "both") else ""
```

## M5.4 `#` 命令的写入语义（容易写错）

用户输入 `# 总是先跑 pnpm typecheck`：

1. `doc.append_note(text)` —— 内容进 `AGENTS.md`
2. `log.append("notice", {"text": f"已记录约定：{text}", "kind": "note_saved"})` —— **只记一条审计**
3. **不把约定正文注入 history**

**为什么**：正文已在 system 里常驻，再注入一次 = 同一句话占两份 token，且压缩时可能只删掉其中一份造成不一致。

## M5.5 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 无 AGENTS.md | `load()` 返回 `""`，不抛错 |
| 2 | doc 超 32000 字节 | 截断到上限，trace 记 `doc_truncated=true` |
| 3 | arm=log | system 里不含 doc，`stats().tokens` 仍被记录（用于算成本） |
| 4 | `#` 写入后下一轮 | system 里出现新约定，history 里**没有**重复正文 |
| 5 | 两个文件都有内容 | 拼接顺序 workspace → user，来源标注清晰 |
| 6 | doc 含工具说明 | 不冲突：工具 schema 走独立字段，不解析 doc |

---

# M6 上下文压缩

## M6.1 触发阈值

```python
W = model_context_window        # 例：128000
O = request_max_output_tokens   # 例：8000
B = headroom_tokens             # 默认 65536

threshold = math.floor(min(W * 0.8, W - O - B))
retain    = 0.16 * (W - O)      # 逐字保留的近期尾部预算
```

`W - O - B` 可能为负（小窗口模型）→ **启动时校验并报错**，不要静默用负数。

## M6.2 两阶段缩减（顺序不可反）

```
token_estimate() > threshold
  ↓
① prune（无模型调用）
   对每个 tool_result 按 budget 重新截断（budget = 2000）
   重新估算
  ↓ 仍 > threshold ?
② summarize（一次模型调用）
```

**收益**：剪枝能解决的情况占比很高，直接省掉一次 LLM 调用（也是评测里 token 下降的主要来源）。

## M6.3 选区规则（三条硬约束）

1. **平衡范围**：不能切开 `assistant.tool_calls` 与对应 `tool_result` 的配对。
2. **不含系统消息**：system 由 M2 组装，不在 surface 里。
3. **从最旧开始**：取 surface 头部、满足 (1)(2) 的最长一段，且其 token ≥ 总量的 30%（太小没意义）。

```python
def select_range(surface, need_tokens) -> list[int]:
    """返回要遮蔽的 seq 列表（按 surface 顺序）。"""
    # 从头部累积，遇到"切开 tool 配对"的位置就后退一格
```

## M6.4 摘要

一次 `llm.stream()`，输入 = 系统提示 + 被遮蔽的消息 + 压缩指令，`purpose="compaction"`，`max_tokens=cfg.summary_max_tokens`（默认 4096）。

**压缩指令（固定八段，空段写 (none)）**

```
你是一个压缩引擎。把上面的对话压缩成结构化 checkpoint，让另一个模型能无损接续工作。
严格按以下 Markdown 结构输出，保持顺序，用短句不用段落。空的一节写 "(none)"，绝不省略任何一节。

## Primary Request and Intent   —— 用户最初和演进中的目标，措辞重要处原样引用
## Key Technical Concepts      —— 技术栈、框架、模式、约定
## Files and Code              —— 精确路径、为何重要、关键改动
## Errors and Fixes            —— 报错：怎么解决的、相关用户反馈
## Pending Jobs                —— 明确要求但尚未完成的工作
## Current Work                —— checkpoint 时正在做什么
## Next Step                   —— 唯一的下一个动作，或 (none)
## Critical Context            —— 决策及理由、约束、用户偏好、未决问题

规则：
- 保留精确路径、命令、报错原文、标识符、数值、函数签名
- 忠实记录用户反馈和明确指令，尤其是纠正
- 不要提到本次压缩请求，也不要提到上下文被压缩过
- 只输出 checkpoint 文本，不要调用任何工具
- 若对话里已有 <compacted-summary>，保留仍成立的事实，合并新信息，不要原样搬运
```

## M6.5 事务与回滚

```
① log.append("compaction_start")              # 加锁
② summary = summarize(range)                  # 失败 → 跳到 ⑥(error)
③ 校验：summary_tokens < shadowed_tokens       # 不满足 → 跳到 ⑥(shrink_failed)
④ log.append("compaction_summary", {...})      # 只进日志
⑤ log.append("user_message", {
       "text": f"<compacted-summary>\n{summary}\n</compacted-summary>",
       "source": "checkpoint",
       "shadowed_seqs": range})
⑥ log.append("compaction_end", {"error": err})  # 成功路径也要走，锁最后释放
```

**孤儿锁检测**：启动或 resume 时若发现 `compaction_start` 无匹配 `compaction_end` → 记 warning，视该次压缩失败（surface 未变，因为 ④⑤ 未执行）。

## M6.6 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 压力未达阈值 | 返回 `None`，**日志零写入** |
| 2 | 剪枝后回到阈值内 | 不做摘要，仅 prune |
| 3 | 摘要比原文长 | 回滚，`compaction_end(error=shrink_failed)`，surface 不变 |
| 4 | 摘要调用抛异常 | 回滚，锁释放，下一轮可重试 |
| 5 | 选区边界落在 tool 配对中间 | 自动后退到配对边界，不切开 |
| 6 | 压缩后立即 derive | checkpoint 出现在原位置，被遮蔽节点消失 |
| 7 | 连续压缩两次 | 第二次选区包含第一次的 checkpoint 时，最终只剩一个 checkpoint |
| 8 | 进程在 ③ 后崩溃 | 重启检测到孤儿锁，surface 完好 |
| 9 | 中文摘要 | token 估算误差 < 20% |

---

# M7 守卫

## M7.1 重复调用检测

```python
key = (tool_name, canonical_json(arguments))
# canonical_json = 对 dict 做 deep key-sort 再 json.dumps(sort_keys=True)
```

**必须 deep key-sort**：否则 `{"a":1,"b":2}` 与 `{"b":2,"a":1}` 会被当成两次不同调用，检测失效。

| 项 | 规格 |
|---|---|
| 阈值 | `[3, 5, 8]`，第 3 次温和提醒，第 5/8 次详细提醒 |
| 重置（用户插话） | 新的 `user_message(source=user)` → 清空计数 |
| 重置（观测型工具） | `restart_after = ["bash"]` 中任一次**成功**调用 → 清空计数 |
| 不计数 | 子 agent 内的调用（`exec.parent is not None`） |
| 参数预览 | 截断到 500 字符；**检测 key 永远用完整参数** |
| 产出 | `notice`（渲染为 user），**不是** error，**不拦截** |

详细提醒文本：

```
检测到重复调用：
- tool: {name}
- consecutive_calls: {n}
- arguments: {preview}
这些重复调用没有推进任务。不要再用完全相同的参数调用它。
检查最近一次结果，换一个动作、换参数，或如果证据足够就结束任务。
```

## M7.2 超时

| 层级 | 默认 | 说明 |
|---|---|---|
| 单个工具 | 60s（bash 由参数覆盖） | 超时 → `is_error` + 已产生输出 |
| 单次 LLM 调用 | 180s | 超时按 M2 重试 |
| 单轮 turn | 无硬上限 | 由 `max_steps` 间接约束 |

## M7.3 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 同工具同参数 3 次 | 第 3 次注入温和提醒 |
| 2 | 参数仅键序不同 | 判定为**相同**调用（key 归一化生效） |
| 3 | 两次之间用户插话 | 计数重置 |
| 4 | 重复 8 次 | 注入详细提醒，且**不中断**执行 |
| 5 | 被拒绝的调用重复 | 仍然计数（模型死磕被拒操作也是循环） |
| 6 | 子 agent 内重复 | 不影响父 agent 计数 |

---

# M8 子 agent

## M8.1 设计

| 项 | 规格 |
|---|---|
| 上下文 | **全新 LogStore**，不继承父 history |
| 输入 | 一段任务描述文本（父 agent 生成） |
| 输出 | **只有最终文本**，作为一个 `tool_result` 回父 |
| 步数 | `sub_max_steps = 12`（小于主循环） |
| 权限 | 继承父的 `Approval`（危险操作仍要问人） |
| 工具 | 默认只给只读工具（`read` / `grep`），写类需显式开启 |
| 日志 | 子日志落盘，但**不合并**进父日志 |

## M8.2 接口契约

```python
class Subagent:
    def run(self, task: str, tools: list[str], max_steps: int = 12) -> SubResult:
        """返回 {text, steps, tokens, success}；父只拿到 text。"""
```

## M8.3 为什么"只回传结论"

父上下文是本轮最贵的资源。子 agent 的价值就是**把 N 次工具调用的噪声压缩成一句结论**。
反例：把子 agent 的完整 trace 塞回父 → 等于没隔离，还多付一份 token。

## M8.4 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 子 agent 跑 10 步 | 父日志只多 1 个 `tool_result` |
| 2 | 子 agent 抛异常 | 父收到 `is_error` result，不崩 |
| 3 | 子 agent 内触发危险操作 | 仍走父的审批链 |
| 4 | 子 agent 超 max_steps | 返回已得结论 + 截断标记 |

---

# M9 可观测

## M9.1 step 记录（每 step 一行 JSONL）

```json
{"run_id":"r-20261130-01","turn":1,"step":3,
 "ts":1764500000.12,
 "prompt_tokens":4820,"prompt_tokens_doc":312,"prompt_tokens_history":4508,
 "completion_tokens":312,"llm_ms":2100,
 "tools":[{"name":"read","ms":30,"ok":true,"truncated":false}],
 "approvals":[{"tool":"bash","outcome":"allowed-once"}],
 "compaction":{"fired":false}}
```

**`prompt_tokens_doc` 单独计量**——这是 H1 成本侧的唯一证据来源，必记。

## M9.2 运行汇总

```json
{"run_id":"...","turns":1,"steps":7,
 "prompt_tokens":31200,"completion_tokens":2100,
 "llm_calls":7,"tool_calls":11,"approvals":2,
 "compactions":1,"prunes":2,
 "wall_ms":48200,"result":"completed"}
```

## M9.3 接口契约

```python
class Tracer:
    def step(self, rec: dict) -> None: ...
    def summary(self, rec: dict) -> None: ...
    def path(self) -> str: ...   # .mini-harness/traces/<run_id>.jsonl
```

落盘位置：`.mini-harness/traces/<run_id>.jsonl`（不写进 workspace 根，避免污染被测项目）。

## M9.4 边界与验收

| # | 用例 | 期望 |
|---|---|---|
| 1 | 一次完整运行 | step 行数 == steps，summary 1 行 |
| 2 | 运行中崩溃 | 已写的行可解析（每行一次 flush） |
| 3 | 并发两个 run | 文件按 run_id 分离，不串写 |
| 4 | doc 为空 | `prompt_tokens_doc` 为 0，不省略字段 |

---

# M10 评测

## M10.1 任务定义格式

`eval/tasks/<id>.yaml`

```yaml
id: short-03
category: short            # short | crossfile | long
prompt: "把 src/util.py 里 parse_date 的返回值从 str 改成 datetime"
setup:                     # 初始文件树（相对 workspace 根）
  src/util.py: |
    def parse_date(s): return s.strip()
check:                     # 自动判分脚本，exit 0 = 成功
  run: "python -c \"from src.util import parse_date; import datetime;
        assert isinstance(parse_date(' 2026-01-01 '), datetime.datetime)\""
timeout_s: 120
```

## M10.2 runner

```python
def run_one(task, arm, run_index) -> RunRecord:
    ws = tempfile.mkdtemp(prefix=f"mh-{task.id}-{arm}-{run_index}-")
    materialize(ws, task.setup)
    agent = build_agent(workspace=ws, arm=arm, approval=AutoApprove(), trace=...)
    result = agent.run_turn(task.prompt)
    ok = subprocess.run(task.check.run, cwd=ws, shell=True).returncode == 0
    return RunRecord(task, arm, run_index, ok, result, trace_summary)
```

**纪律**：每个 run 独立临时目录；`approval` 用固定应答者（不弹交互）；`temperature=0`；记录完整 trace 路径。

## M10.3 规模与矩阵

| 项 | 值 |
|---|---|
| 任务 | 24（short 8 / crossfile 8 / long 8） |
| arm | 3（log / doc / both） |
| 重复 | 2 |
| 合计 | **144 次运行** |
| Pilot | 先跑 8 个任务 × 3 arm × 1 次 = 24 次，验证评分脚本 |

## M10.4 指标与消融

**主指标**：成功率、`prompt_tokens`、`steps`、`wall_ms`。

**消融（可选，各为独立一次实验）**

| 消融项 | 对比 | 回答 |
|---|---|---|
| 压缩 | both vs both−compaction | 压缩值多少 token |
| 重复检测 | both vs both−guard | 死循环治理贡献 |
| doc 上限 | doc 32KB vs 8KB | 约定文件是否越长越好 |

## M10.5 报告（脚本生成，禁止手改）

```
arm      success   tokens(avg)  steps  wall_ms
log      15/24     41300        6.2    41200
doc      16/24     44100        6.0    42100
both     20/24     37600        7.1    46800

by category:
  short    log 8/8  doc 8/8  both 8/8      tokens: log 18200 / doc 21400 / both 21900
  crossfile log 5/8 doc 6/8  both 7/8
  long     log 2/8  doc 2/8  both 5/8      tokens: log 61200 / doc 64800 / both 47300
```

**结论句式必须同时含收益与代价**：

> 双载体在 long 类任务上成功率 2/8 → 5/8，`prompt_tokens` −23%；在 short 类任务上 token +20%（doc 固定开销）。**按任务长度自适应装载约定文件**是后续优化方向。

---

# 附录 A 测试策略

| 层 | 数量目标 | 说明 |
|---|---|---|
| 工具层 | ≥ 30 用例 | 覆盖 M3.1 全部"边界"行，占全项目测试 40% |
| 日志/投影 | ≥ 10 | M1.6 全部 + 两次压缩叠加 |
| 状态机 | ≥ 8 | M2.5 全部 |
| 审批 | ≥ 8 | M4.6 全部 |
| 压缩 | ≥ 9 | M6.6 全部 |
| 守卫 | ≥ 6 | M7.3 全部 |
| 评测框架 | ≥ 4 | pilot 能跑通、评分能判错 |

**不写**：UI 测试、性能基准（除 M1.6 的 10 万条事件一项）。

---

# 附录 B 里程碑验收清单（可勾选）

**D1-2 · M1 + 骨架**
- [ ] 一条命令跑完"读文件→回答"
- [ ] 日志可 `cat` 读懂
- [ ] M1.6 的 8 条用例全绿

**D3-5 · M3 + M2**
- [ ] 5 个工具各自边界用例全绿
- [ ] 连续 10 轮不崩
- [ ] CI 断言：`len(results) == len(calls)` 永不失败

**D6-7 · M5 + M4**
- [ ] 危险操作会挂起，拒绝后 history 完整
- [ ] `#` 写入后 history 无重复正文
- [ ] M4.6 的 8 条用例全绿

**D8-10 · M6 + M7 + M9**
- [ ] 30k token 任务能跑完
- [ ] 压缩回滚路径有测试（摘要过长 / 调用失败 / 崩溃残留）
- [ ] trace 里能看到 `prompt_tokens_doc`

**D11 · M8**
- [ ] 子 agent 不污染父 history
- [ ] 子 agent 内危险操作仍走审批

**D12-13 · M10**
- [ ] pilot 24 次跑通，评分脚本经人工抽检
- [ ] 全量 144 次完成，报告由脚本生成

**D14 · 收尾**
- [ ] demo 录屏（3 分钟内讲完一轮 + 一次压缩）
- [ ] 简历四行定稿
- [ ] 答辩自测：M4、M6、M7 的"为什么"能各讲 3 分钟

---

*参考：DeepSeek Harness（MIT）的 turn/step 与工具管线设计、压缩事务与收缩校验、repeat-tool-reminder 算法；Claude Code 公开文档的约定文件分层、渐进加载、压缩可配置思想。Claude Code 为闭源产品，本项目不引用其代码。*
