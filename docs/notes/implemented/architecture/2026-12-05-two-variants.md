# 两个版本：stdlib 与 deps

## 为什么有两个

简历已经按"零第三方依赖"投出去了。为了不让简历和仓库对不上，同时又要往前走，分成两条线：

| 版本 | 位置 | 依赖 | 用途 |
|---|---|---|---|
| **stdlib** | `../mini-harness-stdlib`（分支 `stdlib`，tag `stdlib-v1`） | 只用标准库 | 匹配已投简历；只修 bug，不加功能 |
| **deps** | 本目录（分支 `main`） | `pydantic` + `httpx` | 往后开发的主线 |

两个目录是同一个 git 仓库的两个 worktree，不是两份拷贝——提交、分支、历史共享。

## 差在哪

- `events.py`：stdlib 用手写 `REQUIRED` 字典；deps 用 pydantic 模型（`PAYLOADS`），`REQUIRED` 由模型推导。
- `runtime.py` / `web.py`：stdlib 用 `urllib`；deps 用 `httpx.Client`（连接池、`Timeout`、可注入 transport）。
- `pyproject.toml`：只有 deps 有；`ci.yml` 的安装步骤也只有 deps 有。

其余（日志/投影、压缩、工具管线、锁、评测）两边完全一致。

## 同步规则

1. **修 bug**：改完 deps 后 `git cherry-pick` 到 `stdlib`；两边测试都要绿。
2. **加功能 / 换依赖**：只进 `main`，不进 `stdlib`。
3. **改文档里的事实**（工具数、测试数、任务数）：两边都要改，否则两版自相矛盾。
4. 简历：投出去的那份对应 `stdlib`；更新版对应 `main`，别混着发。

## 怎么验证

```sh
# deps 版
cd mini-harness && python -m unittest discover -s tests -t . && python -m mini_harness smoke

# stdlib 版
cd ../mini-harness-stdlib && python -m unittest discover -s tests -t . && python -m mini_harness smoke
```

## 以后怎么收敛

两条线长期并存会双倍维护。等新简历投出去之后，`stdlib` 就可以打一个只读 tag 冻结，或者直接删掉 worktree 只留分支。
