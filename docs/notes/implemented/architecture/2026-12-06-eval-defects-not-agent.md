# 评测缺陷，不是 agent 弱：三个任务的 before/after

## 现象

用旧批次（`cc328efc75`）统计，4 个任务在两个臂上同时失败：

```
heavy-01  L/DpC 都 func=False
long-02   L/DpC 都 __CHECK_ERROR__
long-04   L/DpC 都 func=False
long-06   L/DpC 都 func=False（旧批次）
```

"两个臂同时失败"是第一个信号：如果 agent 真的弱，通常 arm 之间会有差异；
两臂一致失败，更可能是任务本身有问题。

## 逐个查，三个是任务缺陷

| 任务 | 缺陷 | 证据 |
|---|---|---|
| long-04 | prompt 要求"引用 DATA_DIR"，判分却要求 a.py 里仍含 `'data/'` 字面量——正确重构后字面量必然消失 | 会话里模型写的是 `return DATA_DIR + 'a.txt'`，完全正确 |
| long-02 | prompt 没说非法邮箱返回 None 还是抛异常，判分规定 `is None`；模型选择抛异常 | 会话里模型写了 `raise ValueError`，规格没禁止 |
| heavy-01 | prompt 只说"运算符错了"，没说正确的是乘法；模型猜 `a + b`（helper 全是 `+`，很合理），判分要 `a * b` | 会话里模型改成了 `a + b` 并自测通过 |

第四个 long-06 是旧版判分器的假阴性：旧 `run_check` 把"模块不存在"报成
`__CHECK_ERROR__`，现在已改为判 False。

## 修完重跑：0/6 → 6/6

```
修前（缺陷任务，L/DpC 各 1 次）：0/6 通过
修后（prompt/判分对齐）：6/6 通过
```

## 教训

1. **先把任务证明成"可解"，再谈 agent 强弱。** 两个臂同时失败时，优先怀疑任务。
2. **t=0 门禁只能证明"未修改时失败"，证明不了"按 prompt 做就能通过"。** 还缺一条"参考解"验证。
3. 这正是美团白皮书说的：评测标准本身会错（SWE-bench 59% 题目有缺陷；把合理并行判成失败）。
   我们的三个缺陷是同一类问题的三个变体：**越权规定实现、规格缺失、自相矛盾**。

## 已记录

三个缺陷写进了 `eval/tasks.json` 的 `known_defects`，并附了 before/after 证据。
