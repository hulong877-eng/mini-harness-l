# 单轮 token 预算：DSH / CC 都没有，我们补上（附两边源码结论）

## 失控案例

`reps2` 矩阵里 `L long-14 rep1`：**80 步全是 bash，15,622,589 token**，reason=max_steps。
其中 97% 命中缓存（miss 只有 48 万），所以钱没爆，但这是个明确的失控：**没有任何东西拦住它**。

## DSH 怎么做（读源码）

- `guard/timeout-policy`：工具自己声明 `timeoutMs`，wrapper 用 `AbortSignal` 起
  `deadline`，超时后把结果替换成结构化 `TOOL_TIMEOUT`（`isError`，模型可见）。
  → 解决"单个工具卡住"，不解决"很多步都没进展"。
- `guard/repeat-tool-reminder`：连续重复 **3/5/8** 次分级提醒；`restartCountAfter`
  让 job_output 这类"本来就该反复调"的工具不计数；**只提醒、不否决**。
  → 和我们的 `RepeatGuard` 同源（我们甚至更狠：8 次硬停）。
- agent-loop **没有** token/步数硬预算，交给调用方（客户端）；上下文靠 compaction 管。

## CC 教程怎么做

`max_turns`：goal 级全局上限，到顶后 `status="max_turns"`，并明确写
"global max_turns reached; the goal remains active"（可以接着跑）。

## 为什么我们的重复守卫没拦住

`RepeatGuard` 的 key 是"工具名 + 完全相同的参数"，8 次触发 `no_progress` 硬停。
那次 80 步 bash **每条命令参数都不同**，链永远断。这不是守卫写错，是它的判据太窄。

## 补的东西

`Config.max_turn_tokens`（默认 200 万，0 = 关闭）：`run_turn` 每步开头累计
`prompt + completion`，超了就在**两步之间**收尾——

- 写 `notice(kind="budget")` 说明超了多少；
- `reason="budget"`，历史保持配对（不会出现"有 call 没 result"）；
- 子 agent 把 `budget` 也算进 `truncated`。

## 验证

`tests/test_turn_budget.py`：

- 每步 120 token、预算 300 → 第 4 步开始前停，`steps=3`、`reason="budget"`、notice 有 `budget`；
- 预算 0 → 不触发（可以显式关闭）。

448 测试全绿。

## 取舍

- 默认 200 万是"够长任务、但拦住 1500 万那种"的量级：现有长任务单次 40–90 万，留了余量。
- 没有抄 DSH 的"只提醒不否决"：本地单机、成本自己付，提醒拦不住就升级成停。
