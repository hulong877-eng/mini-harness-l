# web_search / web_fetch

## 问题
agent 不能查资料、读网页，任何"最新信息"都得靠模型记忆。

## 选择
用 DeepSeek 官方 web API（POST /tools/search、/tools/fetch），urllib 实现，
零第三方依赖。无 key 时不注册工具（readiness 门控），不注册一个永远失败的工具。

## 放弃了什么
没做匿名 HTTP fetch 兜底、没做图片 offload、没做搜索结果的 token 预算去重。

## 验证
mock server：3 条结果 + notice 首行；count=50 夹到 10；500 不重试；
无 key → web_search 不在 registry。
