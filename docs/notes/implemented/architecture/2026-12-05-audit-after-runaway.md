# 14M token 事故后的同类普查

事故根因是"安全网被豁免绕过"，所以按这个类别把所有同类点都查了一遍。

## 查到的（按严重度）

| # | 问题 | 状态 | 证据 |
|---|---|---|---|
| 1 | `RepeatGuard` 只警告不中止；且 `restart_after=("bash",)` 让每次成功的 bash 重置计数 → 148 次重复调用无人拦 | **已修** | 失败会话日志里 145 条完全相同的 bash |
| 2 | `memory(action=forget)` 会改 `AGENTS.md`，但 `tool_is_write()` 返回 False → 审批/plan 门控/写锁/崩溃 intent 全被绕过 | **已修** | DenyAll 下文件仍被改 |
| 3 | `settings.json` 解析失败时**静默返回空规则** → 用户写的 deny 全部消失（fail-open） | **已修** | 写坏文件后 `bash_policy` 变成默认值 |
| 4 | `write` 没有大小上限 | 不修 | 模型单次输出受 `max_output_tokens` 限制，实际到不了危险尺寸 |
| 5 | 20 处静默 `except: pass` | 不修 | 逐个看过，全是清理路径（unlink/close/prune） |
| 6 | 判分脚本无超时 | 已存在 | `run_check` 有 120s 超时并返回 False |
| 7 | `tampered` 只记录不判负 | 已存在 | 篡改 protected 文件后两项检查强制 False |
| 8 | 工具内部异常逃出管线 | 已存在 | `_execute_one` 有 `except Exception` 兜底 |
| 9 | subagent 共享父 guard 导致误熔断 | 不存在 | subagent 自建 AgentLoop，独立 guard |

## 修法要点
- 护栏：`hard_limit=8` 时置 `hard_stop`，loop 以 `reason="no_progress"` 中止并写 notice；
  `restart_after` 只保留轮询类工具。
- 写判据：`plan.tool_is_write` 覆盖 `memory forget`，审批与 plan 共用；
  `_intent_targets` 也给 `memory forget` 记 AGENTS.md/archive 的 hash。
- 配置：解析失败或顶层非对象 → 降级 `bash_policy="readonly"` 并打印警告。

## 误伤验证
熔断加完后跑了一次真实长任务（long-13 / DpC / flash）：15 步、`func=True`、
`reason=completed`——没有误触发。

## 测试
`tests/test_cards_47.py`：9 条（4 条熔断 + 2 条写门控 + 3 条配置降级），
其中两条是反证：参数不同不触发熔断、被拒绝后文件必须一字不变。
