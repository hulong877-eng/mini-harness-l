# 默认上下文窗口 128k → 1M（并修掉 1M 下的阈值陷阱）

## 起因

"16KB 固定成本"那条取舍的前提是"窗口小、省着用"。但现代模型 1M 上下文很常见，
继续按 128k 保守配置就是浪费能力。这次把默认窗口抬到 1M。

## 改了什么

### 1. `context_window` 默认 128_000 → 1_000_000

但**不能只改数字**，否则阈值算错：

```
旧：headroom = W // 2        → 1M 时 headroom=500k，阈值=min(800k, 1M-8k-500k)=492k（浪费半窗）
新：headroom = min(W // 2, 32_000) → 1M 时阈值=min(800k, 1M-8k-32k)=800k
```

`headroom` 从"永远是半窗"改成"半窗但封顶 32k"：小窗口行为不变（40k → 20k），
大窗口不再吃掉一半。

### 2. 模型映射表（按官方 Models & Pricing，2026-12）

```python
MODEL_CONTEXT_WINDOWS = {
    "deepseek-flash": 1_048_576,     # V4.1-Flash-1017，1M
    "deepseek-v4-pro": 1_048_576,    # V4-Pro-0813，1M
    "deepseek-v4-flash": 1_048_576,  # 兼容名
    "deepseek-chat": 1_048_576,      # 兼容名，实际由 V4.1-Flash 服务
    "deepseek-reasoner": 65_536,     # R1 时代，官方 64K
}
```

V4 系列的 1M 是**输入输出共享**，单次最大输出 384K。我们的 `output_reserve=8k`
（只请求小输出）远小于 384K，所以 `threshold = W - 8k - 32k` 天然满足共享约束。

`from_env` 优先级：显式 `MINI_CONTEXT_WINDOW` > 模型映射 > 默认 1M。

### 3. AGENTS.md 上限 16KB → 64KB

对齐 DSH 的 64KB 指令预算。1M 窗口下 64KB 中文约 16k token，占 1.6%，可以接受。

## 顺带修掉一个 flaky 测试

`test_job_output_is_incremental` 在 Windows 上偶发失败（全量跑挂、单跑过）：
- FAIL 根因：固定 `sleep(0.8)` 等子进程输出，机器负载高时不够 → 改成**轮询**直到出现；
- ERROR 根因：teardown 删临时目录时后台进程句柄还开着（WinError 32/5）→ kill 后**轮询到进程真死**再返回。
连跑 5 次稳定通过。

## 验证

474 测试全绿；门禁 [1][3][4][5] 全 PASS。
新增 `tests/test_context_window_defaults.py` 6 条（1M 默认 / headroom 封顶 /
1M 阈值=800k / deepseek 映射 128k / 未知模型 1M / 显式 env 优先）。
