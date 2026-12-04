# subagent 与 MCP client

## subagent
子循环用独立 LogStore（不继承父历史），只给 read/grep/glob/ls。
`task()` 只回传最终文本，5 步子任务在父日志里只留 1 条 tool_result。
超步数回传已得结论 + truncated；子崩了父拿 is_error 而不崩。

## MCP
stdio JSON-RPC：initialize -> tools/list -> 注册成 `mcp__<server>__<tool>`。
传输层纯 ASCII：子进程 stdin 编码跟随区域设置，cp1252 下中文会丢字节。
生命周期挂在 AgentLoop.close()。

## 放弃了什么
subagent 只有一层（没做 team 的 DAG 协作）；MCP 无重连/OAuth/server 侧。

## 验证
子 5 步父只多 1 条结果；危险工具被拒；MCP 工具注册/调用/close 后进程消失。
