# 子 agent 的三条纪律：只读、深度、记账

## 起因

审子 agent 时发现三处"说一套、做一套"：

1. `task` 工具描述写 "The subagent only has read/grep/glob/ls"，
   实际 `run_subagent` 用 `build_agent` 装配的是**全量 23 个工具**（含 write/bash/task/team）；
2. `default_registry(only=...)` 有过滤机制、注释写着"子 agent 只拿读类工具"，
   但**没有任何调用方传 `only`** —— 死代码；
3. 子 agent 的 token 记进 `subagents_run`（有账），但不进父轮 `max_turn_tokens`（没限）。

后果：子 agent 能写文件、能再派子 agent（无深度限制，递归）、花费在预算外。

## 对齐对象

DSH `subagent/src/depth.ts`：
- 委派深度存在**会话头**里（`header.delegationDepth`），`Math.max(header, runtime)`
  ——运行时只能加深、不能降低；注释明确写"恢复的子会话若从 0 计数会无限委派"。

CC `s06_subagent`：spawn 一个子 agent，只回 final text，子 agent 工具集受限。

## 改了什么

1. `tools/core.py`：`ToolRegistry.restrict(names)`；
   新增常量 `SUBAGENT_TOOLS = ("read", "grep", "glob", "ls")`；
2. `Config`：`subagent_depth: int = 0`、`subagent_max_depth: int = 1`；
3. `AgentLoop.__init__`：`subagent_depth > 0` 时 `registry.restrict(SUBAGENT_TOOLS)`
   —— 工具描述现在是真的，且**没有 task/team，递归天然不可能**；
4. `run_subagent`：`depth = 父深度 + 1`，超过 `max_depth` 直接返回
   `error="delegation depth N exceeds max_depth M"`（DSH depth 的等价物）；
5. 预算：`spent = 主 prompt + 主 completion + Σ子 agent token`，超了照常 `reason="budget"` 收尾。

## 验证

`tests/test_subagent_guards.py` 4 条：

- 子 agent 工具集**恰好等于** `{read,grep,glob,ls}`；
- 顶层仍保留 write/bash/task/team；
- 深度超限被拒（grandchild 不允许）；
- 子 agent 花 1000 token、父轮预算 300 → 下一轮开头就 `reason="budget"`、`steps=1`。

455 测试全绿；门禁 [1][3][4][5] 全 PASS。

## 注意

`team` 仍然可以一次并发最多 8 个子 agent（池 4）——这是**顶层**的能力；
每个子 agent 现在都是只读、12 步、token 计入父预算，所以"一次 team 8 个"的成本是可见且有限的。
