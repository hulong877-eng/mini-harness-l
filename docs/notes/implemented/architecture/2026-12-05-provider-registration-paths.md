# 两条注册路径（加工具前先读这篇）

## 事实
现在有两个 `PROVIDERS`：

1. `mini_harness/tools/__init__.py::PROVIDERS = (fs, shell, meta)`
   —— 只负责**往 ToolRegistry 注册工具**，`default_registry()` 用它。
2. `mini_harness/services.py` 的 `CoreProvider / FsProvider / ShellProvider / MetaProvider /
   WebProvider / BoardProvider / McpProvider / HooksProvider`
   —— 负责**装配 Services**，其中 Fs/Shell/Meta/Web/Board 会顺手调用工具注册。

后果：`default_registry()` 里**没有** board / mcp / web。
它们只在 `assemble()` 时由 service provider 注册。

## 加工具时怎么放
- 只是一个新的**内置工具**、不依赖新服务 → 放进 `tools/providers/<组>.py` 的 `register()`，
  并确保障组已在 `tools.PROVIDERS` 里。
- 需要**新服务**（比如 jobs 那种要在 Services 上挂对象）→ 新建 service provider，
  在 `contribute()` 里注册工具 + 返回字段，并把 provider 加进 `mini_harness/PROVIDERS`。

## 为什么不合并
`default_registry()` 被 subagent 用来构造"只有只读工具"的独立 registry，
它不该拉起 MCP 子进程或创建任务板。两条路径是有意的：一条纯工具，一条带服务。

## 代价
数工具数时容易数错（`default_registry()` 是 16 个，full assembly 是 19 个）。
测试 `test_assembly` 已经把这两个数字钉住。
