# mini-harness

本地运行的 Agent 运行时内核：主循环、工具管线、权限审批、双载体记忆、上下文压缩、
可观测、评测。零第三方依赖，只用 Python 标准库。

---

## 快速开始

```sh
# 离线自检（一次性工作区，带 6 项断言，失败返回 1）
python -m mini_harness smoke

# 测试（168 个用例，含评测契约、fuzz、四张卡的验收）
python -m unittest discover -s tests -t .

# 标定门禁（4 项；非 PASS 一律 exit 3，SKIP 不等于 PASS）
python -m eval.calibrate

# 接真实模型
export MINI_API_KEY=sk-xxx          # 或 MINI_API_BASE / MINI_MODEL
python -m mini_harness run "把 README 的第一行改成标题"
python -m mini_harness chat         # # 写约定 / /compact 手动压缩

# 评测（先 --mock 验管道，再全量）
python -m eval.runner --mock --arms L --tasks short-01
python -m eval.runner --reps 1
python -m eval.report
```

---

## 工具与 CLI

| 工具 | 说明 |
|---|---|
| `read` / `write` / `edit` / `grep` | 文件操作；`.env`、`*.pem`、`*.key`、`.ssh/**` 读取需要审批 |
| `ls` / `glob` | 目录树与文件匹配；避免让模型去 shell 里拼 `ls -la` |
| `bash` | 按当前 shell 的 argv 执行（不再 `shell=True`），超时杀整个进程组 |
| `todo` | 任务清单，写进事件日志，崩溃后从日志重建 |

```sh
python -m mini_harness chat              # 新会话（流式输出 + 成本行）
python -m mini_harness chat --list       # 历史会话
python -m mini_harness chat --continue   # 接着最近一个
python -m mini_harness chat --resume <id>
```

`AGENTS.md` 从 cwd 向上逐级合并（远 → 近，子目录覆盖父目录，system 标注来源路径）；
消息里写 `@src/a.py` 会把文件内容作为附加上下文注入一次（32KB / 5 个上限）。

审批规则持久在 `~/.mini-harness/settings.json`，顺序 `deny > allow > ask`；
write/edit 的审批界面会显示 unified diff（超过 40 行截断）。

## 六个实验臂

约定内容放哪儿 × 压缩开不开：

| 臂 | 约定在哪 | 压缩 | 作用 |
|---|---|---|---|
| `L` | 无（连文件都不放） | ❌ | 空账本基线 |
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

## 目录

```
mini_harness/        11 类事件 / 日志与投影 / 主循环 / 工具 / 审批 / 记忆 / 压缩 / 守卫 / 运行时 / CLI
eval/
  tasks.json         16 任务 = 4 类 × 4，每个任务都带 functional 与 convention 两项判分
  checks.py          命名判分片段（annotations / no_print / httpx_only / app_error）
  runner.py          矩阵执行 + 双布尔判分 + 防劫持 + trace 归档
  report.py          聚合（分母=运行次数，mock 默认过滤）
  calibrate.py       4 项门禁
tests/               94 个用例（含 test_eval_contract.py 的 8 条契约测试）
```

判分源码在**工作区之外**，且用 `python -I -P` 执行——工作区里放一个 `ast.py`
也劫持不了判分（有测试守着）。`AGENTS.md` 跑后被改则判失败。

---

## 复核报告 v2 的修复状态

| 编号 | 问题 | 状态 |
|---|---|---|
| P0-1 | doc 效应只有 n=2 | ✅ `shared_doc` 对 16 个任务全生效 |
| P0-2 | `convention_ok` 75% 自动 True | ✅ 缺失返回 `None`，聚合按非 None 计分母 |
| P0-3 | conv-02 的 functional 免费过关 | ✅ 16 个任务 t=0 两项均判失败（门禁 [3]） |
| P0-4 | 评分器被工作区 `ast.py` 劫持 | ✅ `-I -P` + `sys.path.append`（门禁 [4]） |
| P0-5 | 没 key 时门禁放行 | ✅ 三态，SKIP 计入阻塞，exit 3 |
| P0-6 | 每次 run 泄漏临时目录 | ✅ trace 复制进 results，`rmtree` 清理 |
| P0-7 | 报告分母/过滤错 | ✅ 分母=运行次数；mock 默认过滤 |
| P1-1 | `doc_tokens_injected` 压缩后仍算全量 | ✅ 改为按内容判断是否还在 surface |
| P1-2 | 双写者产生重复 seq | ⚠️ 打开时 fail fast；**未加文件锁**，单写者假设写在日志里 |
| P1-3 | 崩溃修复静默 | ✅ `repaired_calls` 进 trace 与记录 |
| P1-4 | `append_note` 丢换行 | ✅ 同 edit 的 EOL 保留逻辑 |
| P1-5 | `repr` 泄漏 api_key | ✅ `repr=False` |
| P1-6 | `output_reserve` 一字段两用 | ✅ 新增 `max_output_tokens` |
| P1-7 | 重试耗尽丢 status | ✅ 原样 `raise last_error` |
| P1-8 | BOM / 未使用导入 / 长行 | ✅ 全部 LF+无 BOM；`.editorconfig` |
| P1-9 | `examples/` 随执行漂移 | ✅ smoke 改用一次性临时工作区 |
| P1-10 | 靠中文提示词识别压缩调用 | ✅ `purpose="main" / "compaction"` 显式传参 |
| P1-11 | 无 git / CI / LICENSE | ⚠️ git + LICENSE + pyproject + .gitignore 已就位；**CI workflow 未加** |

---

## 仍未做

| 项 | 说明 |
|---|---|
| **正式实验** | 需要 `MINI_API_KEY`。目前只有离线管道与门禁，**没有任何真实数据** |
| 文档一致性 | 三份 md（概要/详细/笔记）仍描述 4 臂、144 次、8 任务，与代码不符 |
| 任务规模 | 16 个任务；convention 类 4 个 → doc 效应 n=4。要进简历建议再扩到 24 |
| 单写者锁 | 只做了重复 seq 检出，没有 `.lock` 排它锁 |
| 工具并发 | `execute_batch` 串行 |
| `bash` 路径逃逸 | `cd ..` 可绕过 `safe_path`；评测侧尚未加命令白名单 |

---

## 三条不变量

1. **Model-visible ⟺ logged**：模型看到的历史只能从日志派生。
2. **每个 `tool_call` 必有一条 `tool_result`**：写入期 `execute_batch` 保证对齐；
   读取期 `derive_messages` 抛 `UnpairedToolCallError`；崩溃留下的缺口由
   `repair_dangling_calls()` 打开时补齐（幂等、只追加）。
3. **只有 `allowed-once` 放行**：`unavailable`（没应答者/抛异常/返回值非法）视同拒绝。

---

## 已知偏离设计

1. 审批同步实现（设计写 async）。
2. 剪枝用表面替换：`tool_result.replaces_seq` 指向被替换的 seq。
3. `bash` 用平台 shell（Windows 是 `cmd.exe`）。
4. 约定文件上限 16KB（参照 DSH 的 64KB 取 1/4，控制每轮固定成本）。
5. `doc_mode=none` 的臂会删除 `AGENTS.md`——"文档是否存在"就是自变量。
