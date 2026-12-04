# 待实现：plan mode / session 检查点 / goal loop

卡 35（plan mode）、卡 36（副作用前检查点）、卡 39（goal loop）尚未实现。
设计已定：

- plan：进入后只允许只读工具，产出计划经人确认再执行；
- checkpoint：工具副作用前写 tool_intent，崩溃后能说清"哪些可能已生效"；
- goal：GoalState/GoalEvaluation/StopDecision，靠 board 的 all_done()/progress() 判达成。

实现后再把这篇拆成三篇 implemented。
