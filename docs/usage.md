# 怎么用

三条命令覆盖日常：`chat` 交互、`run` 一次性、`--goal` 自动续跑。

## 配置

```sh
export MINI_API_KEY=sk-xxx
export MINI_MODEL=deepseek-flash      # 便宜；deepseek-chat 更强
export MINI_API_BASE=https://api.deepseek.com/v1
```

## 1. 交互式（推荐日常用）

```sh
python -m mini_harness --workspace ~/proj chat
```

会话里：

| 输入 | 作用 |
|---|---|
| 直接说话 | 正常对话/干活 |
| `# 用 ruff 格式化` | 写一条项目约定到 `AGENTS.md` |
| `#pin 测试用 make test-fast` | 钉住，超限也不被归档 |
| `#ttl 30d 临时约定` | 30 天后自动归档 |
| `/plan` | 进入计划模式（只读，写操作被拒） |
| `/ok` | 批准计划，恢复可写 |
| `/compact` | 手动压缩上下文 |
| `/task submit 跑测试` | 后台并发跑，不占当前会话 |
| `/task list` · `/task cancel <id>` | 看/取消 |
| `/quit` | 退出 |

审批弹窗：`y` 本次、`n` 拒绝、`a` 本会话同类全允许、`d` 看详情。

## 2. 一次性任务

```sh
python -m mini_harness --workspace ~/proj run "修好 calc.py 里的 add" --yes
```

**`--yes` 很关键**：没有它，非交互环境（IDE 终端、脚本、管道）没人能点"允许"，
所有写操作都会被静默拒绝。交互终端里可以省略。

## 3. 自动续跑（长任务）

```sh
python -m mini_harness --workspace ~/proj --goal "给所有模块加类型注解并跑通测试"
```

停止条件：`goal_met`（任务板全完成或模型显式 `goal_complete`）、
`budget`（轮数/token 用尽）、`stalled`（连续 4 轮无进展，2 轮时会先提醒一次）。

## 4. 看它干了什么

```sh
python -m mini_harness --workspace ~/proj trace --last   # 每步耗时/token/审批/压缩
python -m mini_harness --list                            # 历史会话
python -m mini_harness --search "部署"                   # 全文搜
python -m mini_harness --export-all --out out/           # 导出 markdown
```

## 5. 中断了怎么接着来

```sh
# Ctrl+C 之后
python -m mini_harness --workspace ~/proj --continue chat
```

日志里会列出"哪些文件可能已被修改"（副作用前记了 hash）。

## 常见问题

**写操作全被拒** → 没有 TTY。用 `--yes` 或改 `chat`。

**命令被黑名单拦了** → 内置清单保守（`rm -rf /` 开头一律拦）。
要放行写 `~/.mini-harness/settings.json`：

```json
{"bash_policy": "workspace", "bash_allow": ["rm -rf ./build"]}
```

**settings.json 写坏了** → 会降级成 `bash_policy=readonly` 并打印警告，
不会静默放行。

**想换模型/接口** → 三个环境变量即可，任何 OpenAI 兼容端点。
注意 `web_search`/`web_fetch` 只对 DeepSeek 端点有效（可用
`MINI_WEB_BASE` 单独指定）。
