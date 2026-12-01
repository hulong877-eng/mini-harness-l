# 这不是沙箱，是能力边界

## 结论

本项目的 bash 只有"审批 + 路径约束 + 命令黑名单"，**没有进程隔离**。
README 里必须这么写，不能叫沙箱。

## 为什么

DSH 的 sandbox 是 OS 级的（bwrap / Seatbelt / Windows ACL 受限令牌），
代码约 1.1 万行；Claude Code 用 Seatbelt/bubblewrap + SOCKS 代理管网络，
且在原生 Windows 上直接不支持。

单人本地场景的威胁模型不是"别人的代码"，而是"agent 自己的误操作 + 仓库内容注入"。
对这个威胁模型，可回滚 > 不可执行；容器/微VM 的成本远大于收益。

## 取舍

- 不做 Windows ACL 自研：Claude Code 放弃、DSH 标 `partial`，不值得。
- 不做网络隔离：本地场景下 `curl` 的风险由审批承担。
- 保留 `safe_path` 与命令黑名单，但它们降低概率，不构成边界。

## 验证

`tests/test_cards.py` 的 `SensitiveReadTests`、`tests/test_cards_8_10.py` 的路径越界用例。
