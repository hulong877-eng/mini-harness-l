# 评测方法论对齐（美团 Agent 评测白皮书 → mini-harness）

## 对齐结果

| 方法论要点 | 我们 |
|---|---|
| 评测集 + task（明确输入 + 成功标准） | 32 任务四类，双布尔判分 |
| rubric 二元化（只回答对/错） | functional / convention 各一个布尔 |
| 确定性 grader（规则/代码） | python 断言 + 防劫持（`-P`、不加载工作区模块） |
| 离线评测（固定集回测） | `tasks_sha256` 指纹 |
| 评测体系自身要校准 | **标定门禁**：t=0 必须失败、压缩必须触发、判分不可劫持 |
| trace = 全链路、最小可归因 | 每步工具/耗时/token/审批/压缩，`trace --last` |
| 端到端 + **过程** 都要评 | 新增「表 7 · 过程评测」 |
| **pass@k / pass^k** | 新增「表 6 · 稳定性」 |
| 黄金集 + **错题集** | 新增「表 9 · 错题集」+ `origin` 标签 |
| **必须项（一票否决）** | 新增「表 9 · 硬约束」：tampered → 不合格 |
| **留出集防过拟合** | 新增「表 8 · 留出集 vs 调优集」+ `holdout` 标记 |

## 本轮新增的四个评测维度

1. **pass@k / pass^k**（`report.stability`）：按 `(臂, 任务)` 分组，k=最少重跑数。
   pass@k=至少成功一次（能力上限），pass^k=k 次全成功（稳定性）。k=1 时两者都等于单次通过率。
2. **过程评测**（`report.process_rubric`）：从会话日志数"读前未改 / shell 绕过 / shell 调用 / 安全写"。
3. **留出集**（`tasks.json.holdout`）：8 个任务不参与调优，只报泛化。
4. **一票否决 + 错题集**（`report.veto_status` + `tasks.json.origin`）：
   tampered 即不合格；`origin: defect:*` 的任务来自真实失败，单列通过率。

## 错题集里的第一道题

`spec-check-mismatch`：long-09 的 prompt 写 "value * N"，判分要 `value*(N+1)`，
任务按字面不可解；且 workspace 没有可执行验收。修法：prompt 改成"让 tests 全绿"，
生成器在 workspace 内放 `tests/test_acceptance.py`（初始全红）。

## 局限（报告里必须一起说）

- 留出集只有 8 个任务，n 小，只作方向。
- 过程评测只覆盖"工具层能拦下的违规"；更细的过程（如"先想后做"）还判不了。
- 一票否决目前只认 `tampered`；安全和越界写还没有独立 rubric。
