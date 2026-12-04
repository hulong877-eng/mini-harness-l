# 任务板（TaskStore + board 工具）

## 问题
todo 是"本轮临时清单"，撑不起跨轮长任务；也没有依赖关系。

## 选择
一任务一文件、原子写、版本号、.lock 文件互斥。claim 用 CAS，依赖全 done 才可 claim。
一个 board 工具 + action 枚举（不再一动作一工具），守住 schema token 预算。

## 放弃了什么
没做 DSH agent-team 的"change waits"（任务间等文件变化）；没做 owner 抢占。

## 验证
依赖未完成 claim 被拒、跨进程持久、环被拒、并发 claim 恰好一个成功、坏 json 跳过。
