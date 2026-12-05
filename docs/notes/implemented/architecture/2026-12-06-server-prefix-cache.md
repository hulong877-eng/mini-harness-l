# 服务端前缀缓存命中率 1.5% → 88.9%（项目本身没有实现缓存）

> 先说清楚：**我们没有实现任何缓存。** 这里的命中率来自 DeepSeek 服务端的前缀缓存，
> 数值取自响应的 usage（prompt_cache_hit_tokens / prompt_cache_miss_tokens）。
> 这次改的是**我们的 prompt 分层方式**，让服务端的缓存能命中，而不是加了一层缓存。

## 现象

干净矩阵里读到的服务端缓存使用率：

```
DpC   命中率 0.9%   hit=47,104    miss=4,992,940
L     命中率 1.8%   hit=99,072    miss=5,543,445
```

差不多等于"缓存完全没用上"，同样的 token 全按 miss 计费。

## 根因

`system` 里拼了每步都会变的分区：

- `time`：`elapsed_s` 每步都变
- `board`：long 任务里每步都在 create/claim/done
- `changes` / `plan`：也会变

DeepSeek 的缓存是**前缀匹配**：system 末尾一变，后面整段历史全部作废。
所以每一步都是全 miss。

## 改法

- system 只留稳定分区：`identity / workspace_rules / skills / tool_notes`
- 易变分区改由 `render_state()` 拼成一条 **user 消息挂在历史末尾**
  （和已有的"当前任务清单"一样，不写日志、只在本轮请求里）

模型看到的契约不变，只是位置从 system 挪到了最后。

## 效果（同任务同臂同配置）

| | hit | miss | 命中率 |
|---|---|---|---|
| 改前 long-06 DpC | 1,024 | 68,433 | **1.5%** |
| 改后 long-06 DpC | 76,160 | 9,487 | **88.9%** |

按 DeepSeek 的 cache-hit 比 miss 便宜约 10 倍算，这一项的输入成本降到原来的约 1/8。

## 代价与注意

- 三个测试原本断言"system 里包含 time/changes/board"，改成断言"整条请求里包含"——
  契约是"模型看得到"，不是"必须在 system 里"。
- `overhead`（压缩阈值用的估算）现在把 `state` 也算进去。
- 已在 clean 批次之后生效：那批数据的缓存数字是**改前**的，不要混着引用。
