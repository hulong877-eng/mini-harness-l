# 卡 46 现状：任务集就绪，但"单轮跑长任务"不成立

## 已完成
- `eval/generate.py`：确定性生成 18-24 个模块 × 3000 行，`setup_from` 描述符
  让 tasks.json 只增加 2KB 而不是 700KB。
- 6 个新 long 任务（long-09..14），每个都满足"未修改时两项检查均失败"的契约。
- `eval.runner` 支持 `MINI_EVAL_MAX_STEPS / MINI_EVAL_WINDOW` 覆盖，
  并把 `compactions / compaction_attempts / tokens_saved` 写进结果。

## 实测（真实模型，12 + 4 次运行）
```
long-09 LC  steps=7   func=False conv=True  comp=0
long-12 LC  steps=7   func=False conv=True  comp=0
long-09 L   steps=8   func=False conv=False comp=0
long-12 L   steps=6   func=False conv=False comp=0
```

## 结论：两个前提都不成立
1. **模型会提前收尾**：20+ 个文件需要 ≥40 步（读+改各一次），但模型 6-8 步就
   判 `completed`。`max_steps=100` 不是约束，模型自己的停止判断才是。
2. **压缩不会触发**：7 步的累积历史离 16k 阈值还远，`comp=0` 是必然结果。

所以卡 46 的验收（"真实模型跑 LC 一次 → compactions ≥ 1 且功能正确"）
**在当前单轮执行模型下不成立**，不是参数没调对。

## 要达成它，需要先解决"长任务执行"
- 用 goal loop 跨轮推进（"每轮只改 5 个模块，board 上记进度"），而不是单轮；
- 或者把任务拆成 board 上的子任务，让 `all_done()` 驱动续跑；
- 这正好是 43（并发）+ 34（board）+ 39（goal）的组合用途。

在此之前，门禁 [1] 的真实压缩证据来自 20 文件只读任务
（attempts=18 / summaries=17 / saved=153k），那个任务不需要模型改 20 个文件。
