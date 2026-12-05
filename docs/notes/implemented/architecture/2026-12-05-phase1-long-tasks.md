# 阶段 1：让长任务"可判对错"

## 问题（阶段 0 记录）
6 个 long 任务 16 次真实运行全部 `func=False`、`steps=6~8`、`compactions=0`。
根因不是"任务太长"，是**任务没有对错可看**：
1. prompt 说"返回 value * N"，check 要的是 `value * (i+1)`——按字面不可解；
2. workspace 里没有可执行验收，agent 无法自检"何时算完成"。

## 修法（三步，每步都被数据推着走）
1. **把 `tests/test_acceptance.py` 生成进 workspace**（初始全红），
   prompt 只给"跑到全绿"，不给公式。→ `func=True` 立刻出现，但 `steps=7`。
2. **每个模块给不同 `TARGET`（mul/square/shift）**，正确行为不同，
   sed 一套改不完。→ 仍然 `steps=7`：模型写了个脚本批量改。
3. **prompt 要求"逐模块 read → 说明 → 修改"** + **单文件 500 行**
   （total 9k-12k 行）。→ `read×21 / edit×20`，`steps=46`，`compactions=2`。

## 结果（真实运行，LC 臂）

| 任务 | 阈值 | steps | tokens | func | conv | compactions |
|---|---|---|---|---|---|---|
| long-09 | 16k | 66 | 1.22M | ✅ | ✅ | 21 |
| long-10 | 12k | 51 | 835k | ✅ | ✅ | 22 |
| long-11 | 16k | 60 | 1.07M | ✅ | ✅ | 1 |
| long-12 | 12k | 55 | 899k | ✅ | ✅ | 27 |
| long-13 | 16k | 47 | 846k | ✅ | ✅ | 9 |
| long-14 | 12k | 51 | 833k | ✅ | ✅ | 25 |

6/6 功能与约定都过、6/6 压缩触发。

## 必须记录的偏差
- long-10/12/14 在 16k 阈值下 `comp=0`，降到 12k 才有压缩。
  **矩阵必须统一用一个阈值（12k）**，否则跨任务的压缩数据不可比。
- 门禁里"至少 2 次 bash 跑 unittest"未达成：模型选择 read→edit 逐文件核对，
  只在最后跑了一次命令。这是合理行为，记录而非掩盖。
- `TARGET` 语义让"正确行为"依赖每文件元数据；这是刻意的（逼逐个读），
  但意味着任务不能再被一条 sed 解决。

## 成本
6 + 3 次运行，prompt 合计约 7.2M token。
