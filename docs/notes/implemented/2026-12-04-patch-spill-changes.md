# 补丁编辑、大输出、变更摘要——三个"别把上下文打爆"的手段

## apply_patch

按 hunk 应用 unified diff（*** Begin Patch / Update File / @@ 锚点）。任一 hunk
不匹配就整个文件回滚，报错带 hunk 序号 + 期望行 + 附近真实行。精确匹配优先，
退化到"去空白匹配"时在结果里标注。

## spill

输出超过 30k 字符落盘，上下文只留头尾各 2k。关键顺序：spill 必须在"按工具预算
截断"**之前**发生——否则落盘的是被砍过的版本，5MB 原文没保住。

## workspace-changes

轮首快照、轮末 diff，产出 "N files changed, +A -M"。下一轮 system 带 ≤2k diff。
文本只对 ≤64KB 文件保留，总量 8MB 上限：这是摘要，不是备份。
