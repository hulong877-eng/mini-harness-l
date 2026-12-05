# 评测修正：convention 作用域 + 两个硬任务 + 参考解门禁抓到自己的 bug

## 1. convention 扫全仓 → 按任务作用域

`annotations` 判分原本扫整个 `src/`，但任务通常只让改一个文件；heavy-01/02 的
fixture 里还有 500 个生成的 helper——等于要求把整仓注解一遍。

新增两种参数化判分（`eval/checks.py::resolve`）：

- `annotations_files:src/a.py,src/b.py` —— 只查指定文件
- `annotations_func:compute` —— 只查被任务点名的那个函数

应用到 4 个任务：

| 任务 | 新 convention |
|---|---|
| cross-02 | `annotations_files:src/config.py,src/client.py` |
| cross-06 | `annotations_files:src/a.py,src/b.py` |
| heavy-01 | `annotations_func:compute` |
| heavy-02 | `annotations_func:total` |

## 2. 修完的结果：1 个变好，3 个暴露真问题

重跑 4 任务 × 2 臂：

- **heavy-02**：DpC 从 conv=False → **True**（作用域修对了）
- **cross-06 / heavy-01 / cross-02**：DpC 仍然 False，但看日志是**模型真的没注解**：
  - cross-06 只改了 `SCALE = 1` → `SCALE = 100`，`scale()` / `value()` 没加注解
  - heavy-01 只改了函数体，`def compute(a, b):` 签名没动

所以这 3 个不是任务不公平，是**遵守约定的真实缺口**——正好是 convention 维度想测的东西。

## 3. 两个更硬的任务（functional 饱和的应对）

- **hard-01**：`parse_range('1-3,5,7-9')`，要求区间/单值/空串/负数/非法输入（8 个边界）
- **hard-02**：跨 4 个文件重命名 + 保留兼容别名 + 禁止遗留旧调用（AST 判分）

结果：**两臂 func 都 True**（DpC conv 也 True）。结论：functional 100% 是模型强，
不是任务太水；要造出真实失败，得靠更长的任务或多轮，而不是加 edge case。

## 4. 参考解门禁抓到了我自己写的判分 bug

hard-01 的参考解第一次跑就 FAIL。查下去是**判分期望写错了**：
`'1-3,5,7-9'` 我期望 `[1,2,3,5,7,9]`，但 7-9 是区间，应该是 `[1,2,3,5,7,8,9]`。

这正是门禁 [5] 的用途：**先证明"按 prompt 做能过"，再拿它去评模型**。
如果没这条门禁，hard-01 会让所有模型都"失败"，然后被误读成 agent 不行。
