# 压缩为什么在真实任务里 0 触发（卡 38 复盘）

## 现象
10 模块任务、阈值 16k 和 56k 两臂，`compactions` 都是 0；把阈值压到 3k 也还是 0。

## 三个原因（按发现顺序）

1. **实验用错了臂**。`compaction_enabled = ARMS[arm][1]`，`L` 臂本来就是关压缩的。
   换成 `LC` 后才可能触发——这是我脚本的错，不是产品的错。

2. **阈值比的是 surface 估算，不含 system + 工具 schema**。
   实测同一步：`prompt_tokens_estimated=878`，`prompt_tokens_api=3959`。
   差值 ≈ 2k 全是 system + 19 个工具的 schema。估算永远碰不到阈值。

3. **估算对代码/JSON 系统性低估约 25%**，就算加上 overhead 也不够准。

## 修法
- `compact_if_needed(overhead=, baseline=)`：
  `estimate = max(surface + overhead, 上一次请求的真实 prompt_tokens)`。
- loop 每步把 system + tools 的估算作为 overhead、上次 usage.prompt_tokens 作为 baseline 传进去。

## 修完之后的新事实
同一任务（阈值 2k、arm LC）：`compaction_attempts=8`，`compactions=0`，
日志里 `compaction_end: error=shrink_failed`。

也就是说**压缩现在会触发，但每次都被收缩校验拦下**：可压缩的历史范围太小，
摘要不可能比它更小，于是回滚。这是设计的正确行为（宁可这次不压，也不把上下文变大），
不是 bug。要真正压缩成功，任务得产生远大于摘要的历史（比如先读几十 KB 的规格文件）。

## 结论
阈值调参解决不了玩具任务上的压缩；能解决的是把它压到"能触发"，之后
是否成功取决于**历史规模与摘要规模之比**。这一点已如实记录，不粉饰。
