# 三道防线的故意触发验证

不看代码看行为：每条防线都写"应该被拦住"的攻击串，跑出来必须是拒绝。
脚本：`tests/repro/audit_safety_nets.py`（29 条，全部 OK 才算过）。

## 结果：29/29 PASS，修了 2 个真洞

### 洞 1：多空格绕过内置黑名单

```
decide("bash", "rm -rf /")    -> deny
decide("bash", "rm  -rf   /") -> None   ← 放行
```

内置清单用 `bad in text` 子串匹配，命令里多打几个空格就匹配不上。
修法：把原命令归一化空白、按 `&& || ; |` 拆段、剥掉 `sh -c '...'` 外层，
对**所有这些候选串**做匹配。

### 洞 2：full 档下显式 deny 只匹配整条命令

`full` 会关掉内置清单（设计如此），此时显式 `bash_deny` 是唯一防线。
但它用 `fnmatch(text, pattern)` 匹配**整条**命令：

```
bash_deny=["rm -rf /"]，命令 "echo hi && rm -rf /" -> 放行
```

修法同上：deny 规则也对候选串逐个比对。

## 验证过的、没问题的部分

- 审批：deny 优先于 allow；大小写（`RM -RF /`）被拦住；缺字段的规则不会变成放行
- 路径：`../`、绝对路径、中间带 `..`、`C:/Windows`、符号链接指向工作区外 —— 读写全拒
- 环境变量：`MINI_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` /
  `AWS_SECRET_ACCESS_KEY` / `GITHUB_TOKEN` / `MY_SERVICE_SECRET` / `DB_PASSWORD`
  的值和**变量名**都不出现在子进程环境里；普通变量保留

## 一条刻意的保守取舍

`rm -rf /tmp/x` 会被拦——因为它以 `rm -rf /` 开头。宁可误杀一个临时目录删除，
也不留一个"路径前缀可疑"的口子。记录为设计选择，不是遗漏。
