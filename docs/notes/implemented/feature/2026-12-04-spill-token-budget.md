# spill 改 token 预算 + present

## 问题
spill 用字符阈值（30k）：中文高密度输出（如 2 万汉字）不触发，上下文照样被撑爆。

## 选择
改成 estimate_text_tokens 的 token 预算（8k）。CJK ≈1.5 字符/token，其余 ≈4。
新增 present 工具，把"交付了哪些文件"显式写进日志（deliverable 事件）。

## 放弃了什么
estimate_text_tokens 是启发式，对 JSON Schema 和代码低估约 15%——已知，不粉饰。

## 验证
2 万汉字触发 spill；小输出不触发；present 写事件、缺文件 is_error。
