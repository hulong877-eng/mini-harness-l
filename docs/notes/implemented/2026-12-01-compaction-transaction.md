# 压缩为什么要三步事务

## 结论

`compaction_start` → `compaction_summary` → `compaction_end`，锁在成功路径的最后释放。

## 为什么

压缩是唯一会"改写模型可见历史"的操作。如果中途崩溃：

- 无锁：不知道压缩做到哪一步，只能猜；
- 先释放再写：崩溃会留下"声称完成"的日志，比没做更糟。

现在的顺序保证：有 `start` 无 `end` = 可检测的孤儿锁；此时 `summary` 还没写，
surface 完好，下一次可以直接重试。

## 取舍

- 摘要必须比被遮蔽范围**更小**，否则回滚（`shrink_failed`）——宁可这次不压，
  也不能把上下文变大。
- 先剪枝再摘要：剪枝不花模型调用。

## 验证

`tests/test_units.py` 的 `CompactionTests`（回滚、孤儿锁、收缩校验），
`tests/test_projection_invariants.py`（checkpoint 只出现一次）。
