# 会话版本头与 hooks

## session_meta

session.jsonl 第一行是 `{"type":"session_meta","v":1,...}`。老日志（无 meta 行）
打开时自动补头，正文一行不动；未知版本抛 LogFormatError，报出实际版本与支持版本。
版本头不进事件列表，所以 derive_messages 看不到它。

## hooks

四时机：pre_tool / post_tool / session_start / session_end。JSON 从 stdin 收，
非 0 退出拒绝（仅 pre_tool）。单条超时 5s 强制终止。

一个判断：hook 超时按"放行 + notice"处理，不按拒绝。hook 是增强手段，
不该变成新的死锁点。
