# 工具参数 pydantic 化 + 重试抖动（对齐 DSH）

## 1. 工具参数模型（deps 版主线）

设计文档 `概要设计.md:328` 原话："pydantic 做 schema 与事件校验"。事件校验已完成；
这一半做工具参数。

**机制**（`tools/core.py`）：

- `ToolSpec` 增加可选字段 `args_model`。
- `registry.schemas()`：有 `args_model` 时用 `model_json_schema()` 生成 schema，
  否则退回手写 `parameters` —— 所以是渐进式，不要求 23 个工具一次迁完。
- `ToolPipeline._execute_one`：在 plan / 审批 / intent 之前先 `model_validate`；
  校验失败转 `is_error`（带 pydantic 错误文本）回给模型，不抛原生异常。
  校验通过后 handler 收到 `model_dump(exclude_unset=True)`（类型收敛 + 填默认值，
  但不多塞调用方没传的字段）。

**已迁**：`board`（`BoardArgs`，`extra="allow"`，`action` 是 `Literal`）。

**未迁（22 个）**：read / write / edit / apply_patch / grep / ls / glob / bash / bash_bg /
job_* / todo / ask_user / skill / task / team / present / web_search / web_fetch /
goal_complete / memory。迁法统一：定义 `XxxArgs(BaseModel)`，注册时传 `args_model`，
删掉手写 `parameters`。每迁一个跑一次 `python -m unittest discover -s tests -t .`。

## 2. 重试抖动（读 DSH `llm/llm/src/retry-policy.ts` 后）

DSH 的可重试码 + 有界指数退避（初始 0.5s、上限 10s、对称抖动 0.1、maxRetries 5）。

我们的对齐与分歧：

| 点 | DSH | mini-harness |
|---|---|---|
| 分类 | 错误码（RATE_LIMIT / SERVER / TIMEOUT / TRANSPORT…） | HTTP 状态（408/409/425/429/5xx），等价 |
| 退避 | 指数 + 对称抖动 | 固定 tuple `(1.0, 3.0)` + 对称抖动（`retry_jitter=0.1`） |
| 重试上限 | 5 | `max_retries=2`（本地工具，5 次太久） |
| `INVALID_TOOL_ARGUMENTS` | 在 LLM 层重试请求 | **分歧**：我们把校验失败转 `is_error` 让模型自己改，不盲重试（更省） |

新增配置：`Config.retry_jitter: float = 0.1`（`loop._complete_with_retry` 里对退避乘
`uniform(1-jitter, 1+jitter)`）。
