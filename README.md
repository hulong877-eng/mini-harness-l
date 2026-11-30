# mini-harness

本地运行的 Agent 运行时内核。**不是**又一个成品 agent，而是模型与工具之间的那一层：
主循环、工具管线、权限审批、双载体记忆、上下文压缩、可观测、评测。

零第三方依赖，只用 Python 标准库。测试用 `unittest`，不需要 `pip install` 任何东西。

---

## 快速开始

```sh
# 1. 离线自检（带断言，失败返回 1）
python -m mini_harness --workspace examples/demo-workspace smoke

# 2. 测试（83 个用例）
python -m unittest discover -s tests -t .

# 3. 标定门禁（三项必须 PASS 才允许跑正式实验）
python -m eval.calibrate

# 4. 接真实模型
export MINI_API_KEY=sk-xxx
export MINI_API_BASE=https://api.deepseek.com/v1
export MINI_MODEL=deepseek-chat
python -m mini_harness --workspace . run "把 README 的第一行改成标题"

# 5. 评测（先 --mock 验管道，再全量）
python -m eval.runner --mock --arms L --tasks short-01
python -m eval.runner --reps 2
python -m eval.report
```

---

## 六个实验臂（评审 §3.2 的修正）

约定内容放哪儿 × 压缩开不开，这才是能检验 H1（"常驻 vs 易失"）的设计：

| 臂 | 约定在哪 | 压缩 | 作用 |
|---|---|---|---|
| `L` | 无 | ❌ | 空账本基线 |
| `LC` | 无 | ✅ | 压缩单独效应 |
| `Dv` | 首条 user 消息（**会被压缩摘掉**） | ❌ | 信息量控制组 |
| `Dp` | system（**免疫压缩**） | ❌ | 信息量对照 |
| `DvC` | 首条 user 消息 | ✅ | 关键格 |
| `DpC` | system | ✅ | 目标态 |

检验量是 difference-in-differences：

```
分层效应 = (DpC − DvC) − (Dp − Dv) > 0
```

`D − L` 只证明"多给相关信息有用"（常识）；上面这个差分才证明"分层是必要的"。

---

## 目录结构

```
mini_harness/
  events.py       11 类事件 + 载荷校验（tool_call 内嵌在 assistant_message）
  log.py          只追加日志 + derive_messages + 崩溃修复 + 投影缓存
  loop.py         turn/step 主循环 + 6 臂组装 + 计量汇总
  tools.py        注册表 + 三段管线 + read/write/edit/grep/bash
  approval.py     fail-closed 四元组 + ask/never + 参数级白名单
  memory.py       DocStore（none / volatile / persistent 三种注入点）
  compaction.py   剪枝→摘要 + 事务 + 收缩校验 + token 级剪枝
  guard.py        重复检测（连续链 + 滑动窗口，覆盖 A→B→A→B）
  runtime.py      配置 / LLM（含重试分类、max_tokens）/ Tracer
  cli.py          chat / run / note / smoke
eval/
  tasks.json      8 个任务（short / crossfile / long / convention）
  runner.py       矩阵执行 + 双布尔判分 + 防篡改校验
  report.py       聚合报告（配对比较，不做显著性声明）
  calibrate.py    三项标定门禁
tests/            83 个用例，含 24 条针对评审意见的回归测试
```

状态文件落在 `<workspace>/.mini-harness/`（`session.jsonl` + `traces/<run_id>.jsonl`）。

---

## 评审意见的修复状态

| 编号 | 问题 | 状态 | 证据 |
|---|---|---|---|
| 死穴 2 | 崩溃后会话永久损坏 | ✅ 修 | `test_reopen_repairs_missing_result` |
| 死穴 3 | Windows 上 edit 改写整个文件换行 | ✅ 修 | `test_edit_preserves_lf` / `_crlf` |
| B1 | `compactions` 恒为 0 | ✅ 修 | `test_compactions_are_counted` |
| B2 | 摘要调用的 token 未记账 | ✅ 修 | `test_compaction_usage_is_recorded` |
| B3 | prune 不幂等，日志膨胀 | ✅ 修 | `test_prune_is_idempotent` |
| B4 | prune 把 token 当字符 | ✅ 修 | `test_prune_respects_token_budget_for_cjk` |
| B5 | grep 没匹配算错误 | ✅ 修 | `test_grep_no_match_is_not_an_error` |
| B6 | 400/401 也重试 | ✅ 修 | `test_deterministic_failure_is_not_retried` |
| B7 | 负预算校验写反 | ✅ 修 | `test_negative_budget_always_raises` |
| B8 | turn_id / request_id 跨进程重复 | ✅ 修 | `test_turn_ids_unique_across_processes` |
| B9 | 请求里没有 max_tokens | ✅ 修 | `test_max_tokens_is_sent` |
| B10 | guard 接线不符设计 | ✅ 修 | `test_wiring_matches_design` |
| B11 | 交替循环检测不到 | ✅ 修 | `test_alternating_loop_is_detected` |
| B12 | smoke 不是自检 | ✅ 修 | smoke 6 项断言 |
| B13(a) | 裸 assert 守不变量 | ✅ 修 | `execute_batch` 改 raise |
| B13(b) | bash 中文输出乱码 | ✅ 修 | 字节捕获 + 多编码解码 |
| B13(d) | 审批死代码 | ✅ 修 | 删除 `_session_allow` |
| B13(e) | 白名单只按工具名 | ✅ 修 | 白名单键改为（工具, 命令/路径） |
| B13(g) | compaction_start 的 turn_id 恒 None | ✅ 修 | 透传 turn_id |
| B13(i) | checkpoint 没有说明 | ✅ 修 | 加 CHECKPOINT_PREAMBLE |
| B13(k) | 每 step derive 3-5 次 | ✅ 修 | 按 last_seq 缓存 |
| B13(l) | 注释说 12 类实际 11 类 | ✅ 修 | 已改 11 |
| B13(m) | 非 doc 臂记录了没付出的成本 | ✅ 修 | 拆 injected / available |
| §3.2 | 实验测不出 H1 | ✅ 修 | 6 臂 + 差分检验量 |
| §3.3 | 摘要器能否看到 doc 混杂 | ✅ 修 | 路 A：所有臂都给同一份 |
| §3.4 | 判分焊成一个布尔 | ✅ 修 | functional / convention 分开 |
| §3.5 | 标定只写在文档里 | ✅ 修 | `eval/calibrate.py` 三项门禁 |

**仍未做（P2 / P3）**

| 项 | 说明 |
|---|---|
| 文档一致性 | 三份 md 仍描述 4 臂 / 144 次，代码是 6 臂。**合并成一份**列入 P2 |
| `bash` 路径逃逸 | `cd ..` 可绕过 `safe_path`；README 明说 bash 不受路径约束，评测应给命令白名单 |
| 工具并发 | `execute_batch` 仍串行（设计 M3.3 要求 read/grep 并发） |
| 正式实验 | 需要 API key 才能跑 192 次；目前只验过 `--mock` 管道与标定门禁 |
| git / CI / LICENSE | 未初始化 |

---

## 三条不变量（`tests/` 里都有断言守着）

1. **Model-visible ⟺ logged**：模型看到的历史只能从日志派生。
2. **每个 `tool_call` 必有一条 `tool_result`**：写入期由 `execute_batch` 保证对齐；
   读取期 `derive_messages` 抛 `UnpairedToolCallError`；崩溃留下的缺口由
   `repair_dangling_calls()` 在打开日志时补齐（幂等）。
3. **只有 `allowed-once` 放行**：`unavailable`（没应答者、应答者抛异常、返回值非法）视同拒绝。

---

## 已知偏离设计

1. **审批是同步的**：设计写 `async`，同步实现避免把 asyncio 摊到整个运行时。
2. **剪枝用表面替换**：`tool_result.replaces_seq` 指向被替换的 seq，derive 时在原位置渲染新内容。
3. **`bash` 用平台 shell**：Windows 是 `cmd.exe`，跨平台用例请写 `python -c "..."`。
4. **约定文件上限 16KB**：参照 DSH 的 64KB 指令预算取 1/4，避免每轮固定成本压死短任务。
5. **`compaction_start.turn_id` 只在压缩发生在 turn 内时有值**：离线手动压缩传 `None`。
