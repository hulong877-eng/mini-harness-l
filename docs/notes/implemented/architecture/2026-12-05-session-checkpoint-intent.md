# 副作用前检查点（tool_intent）

## 问题
崩溃后只能补一条"无结果"，说不清副作用到底发生了没有。

## 选择
副作用工具执行前写 tool_intent（call_id + 目标文件当前 sha256）。
重启时找"有 intent 无 result"的调用，重算目标文件 hash：
变了就报"可能已修改"，没记录目标就报"无法确认，建议 git status"。

## 放弃了什么
没做自动回滚（拿不到崩溃前的完整内容，只有 hash）。

## 验证
intent 后改文件 -> 重启列出 changed；read 不产生 intent；bash 无目标 -> 无法确认。
