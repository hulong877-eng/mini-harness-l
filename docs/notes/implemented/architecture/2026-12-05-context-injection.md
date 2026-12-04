# 上下文注入的三件事（@引用 / prompt 分区 / skill）

## 问题
上下文组装是最容易"悄悄变坏"的地方：注入了什么、注入了多久、下一轮还在不在。

## 选择
1. `@path` 引用：正文只进本轮 messages，日志只记附件快照（path/size/sha256 + 落盘文件）。
   拼进 user_message 会永久留在历史里、每轮重复付费。
2. system prompt 分区（identity / rules / skills / board / changes / plan / time / tool_notes），
   每区可单独关闭，带分隔注释，顺序可断言。
3. skill：system 只放一行清单，正文靠 skill(load) 按需进本轮，下一轮自动消失。

## 放弃了什么
没做引用内容去重/摘要；skill 正文不做增量更新（一次 32KB 上限）。

## 验证
引用只出现一次、下一轮不重复、分区顺序稳定、skill 加载后本轮可见下轮消失。
