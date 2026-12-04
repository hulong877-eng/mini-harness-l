# 复现脚本（可被质疑的证据）

这些不是单元测试，是**独立可跑的复现脚本**：每个都对应一条对外声明，
跑一遍就能看到"结论是怎么来的"。

```sh
python tests/repro/repro_duplicate_checkpoint.py   # P0：检查点在投影里只出现一次
python tests/repro/repro_crash_recovery.py         # 崩溃后"哪些文件可能已被修改"
python tests/repro/repro_lock_takeover.py          # 陈旧锁可接管，活锁仍阻塞
python tests/repro/repro_compaction_experiment.py  # 压缩阈值实验（需要 MINI_API_KEY，花钱）
python tests/repro/repro_mutation.py               # 20 变异体，跑全套测试（约 10 分钟）
```

约定：
- 退出码 0 = 结论成立；非 0 = 结论不成立（脚本会打印 FAIL）。
- 只有 `repro_compaction_experiment.py` 需要网络和 key，其余离线可跑。
- 这些脚本不参与 `unittest discover`（目录没有 `__init__.py`，文件名也不是 `test_*.py`）。
