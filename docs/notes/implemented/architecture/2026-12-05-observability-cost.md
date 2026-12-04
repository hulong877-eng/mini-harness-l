# trace 与成本入账

## 问题
"这轮花了多少、花在哪"只能靠猜。

## 选择
每步 trace 记录：工具耗时/成败、prompt 分区估算（system/doc/history/tools）、
cache hit/miss（API 真值）、审批、压缩、ttft/llm_ms、turn_elapsed_s。
summary 再加 wall_ms、cache_hit/miss、tokens_by_section。

成本：report 表 5 用 settings.json 的 pricing 算估算成本；没配就明确跳过，不编数字。

## 放弃了什么
跨会话聚合（telemetry）不做——用户已定。

## 验证
一次真实运行后能回答"token 花在哪"；cache_hit+miss 与 prompt_tokens 偏差已报；
ttft/wall 不再为 None（非流式用 llm_ms 估算，字段名标注）。
