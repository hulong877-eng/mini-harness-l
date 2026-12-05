# 提交记录（按阶段整理）

共 91 条提交，2026-11-30 → 2026-12-05。这里按叙事分组，`git log` 保持原样——重写已发布历史会让所有 hash 失效，不值得。

每个阶段末尾打了 tag，可以直接 checkout 到那个状态跑测试。

## 阶段 1 · 内核与评测骨架

_事件日志、循环、工具、评测管道、CI 落地_

- `5dba0f5` 11-30 mini-harness: harness kernel + eval pipeline (v3)
- `f8c659b` 11-30 v3: shared doc, 16 tasks, hijack-proof scorer, tri-state gate
- `f14ed8c` 11-30 chore: force LF via .gitattributes
- `e37947a` 11-30 v4: close R1-R4 (home notes, env fingerprint, audit isolation, path guard) + shuffle + CI
- `e163a83` 11-30 chore: normalize example AGENTS.md and pyproject to LF
- `696b8ed` 11-30 fix: offline gate must not claim full calibration
- `de7b34a` 11-30 v5: session archive, plan fingerprint, 24 tasks (6/6/6/6)
- `c250e1a` 11-30 v6: AST checks, batch_id, doc-only conventions, smoke_check, env overrides
- `1a0c430` 11-30 v7: real runs, positive controls, heap tasks, disable broken conv-06
- `2a3cb55` 11-30 fix(projection): render checkpoint only at its anchor position
- `33e22cc` 11-30 test(p1): cover compaction turn_id, hijack guard, system injection
- `f3c10a3` 11-30 test(p2): 200-round projection fuzz + mutation harness (20/20)
- `9dd2003` 12-01 feat: four cards — shell/ls/glob, streaming+interrupt, settings+diff, sessions+cost
- `e7f9dc7` 12-01 fix(calibrate): accept on_text in the scripted fake
- `c7b0706` 12-01 feat: cards 5-7 — todo/plan, hierarchical context, richer trace
- `bfd9844` 12-01 feat: cards 8-10 — read-before-edit, ref limits, background jobs
- `5b46026` 12-01 feat: cards 11-13 — job lifecycle, trace viewer, ask_user
- `8c05ef0` 12-01 fix(ci): resolve workspace root before relative_to; reap killed jobs
- `0bf8a5d` 12-01 fix(jobs): pipe + read1 pump; shell-aware test commands
- `e7504b7` 12-01 fix(cli): utf-8 stdout fallback for cp1252 consoles
- `760ce1d` 12-01 chore: strip BOM from .gitattributes; check index line endings in CI
- `64d7c99` 12-01 feat: cards 14-15-17-23-24
- `62f3304` 12-01 feat: cards 16-19-21 — context mentions, skills, execution boundary
- `a3acebb` 12-01 feat: cards 18-20-22 — session search, subagent, MCP client
- `6c1207a` 12-01 fix(mcp): ascii-safe wire and close pipes
- `0ab030f` 12-03 perf(tests): reclaimable check, explicit cleanup, 60s budget

## 阶段 2 · 工具与装配

_卡 26–31 + 工具包重构 + Services 拓扑装配_

- `c2f3d25` 12-04 feat: cards 26-31 — hard timeouts, apply_patch, spill, changes, format version, hooks
- `a5c0023` 12-04 fix: Chinese short-query search, job cleanup, mutation M10; feat: concurrency
- `b7e12a0` 12-04 refactor(tools): split 1441-line tools.py into a registration-based package
- `4c60722` 12-04 refactor(services): typed container + contribution-based assembly

## 阶段 3 · 卡 32–46

_web / board / spill / export / plan / goal / intent / 并发 / 记忆 / 长任务_

- `dd0534c` 12-04 feat: card 32 — web_search / web_fetch (DeepSeek web API)
- `2e0b18a` 12-04 fix: card 33 — pwsh stderr semantics + trace wall/ttft
- `1266476` 12-04 feat: card 34 — persistent task board (TaskStore + board tool)
- `df131ec` 12-04 fix(test): full assembly now has 18 tools (+board)
- `bee4def` 12-04 feat: card 37 — spill token budget + present tool
- `6f2389e` 12-04 feat: card 40 — session export-all + list pagination
- `73882f7` 12-04 docs: card 41 — archive stale design docs, notes for web/board/spill, README non-goals
- `0f8d077` 12-04 fix(test): marker-based readiness for job reclaim tests
- `619d2b0` 12-04 fix(test): use -X utf8 for CJK spill fixture
- `7f3579a` 12-04 feat: card 35 — plan mode
- `3af9d91` 12-04 feat: card 39 - goal loop
- `3297b07` 12-04 feat: card 36 - tool intent checkpoints; docs for 35/36/39
- `9f64c9b` 12-04 fix(web): decouple web tools from the chat provider base_url
- `c562234` 12-04 docs: notes for cards 16-26 (context injection, session search, subagent/MCP, observability/cost, test discipline)
- `83334fa` 12-04 fix(compaction): count system+tools in the threshold, use last API prompt as baseline
- `ad5df03` 12-05 fix: crash consistency + board boundaries (card 42)
- `a959942` 12-05 fix: intent path base + goal stalled/goal_complete + export errors + web 429
- `c730e7b` 12-05 docs: delivery pass 1 - repro scripts, README rewrite, resume notes
- `f16eca9` 12-05 feat: card 43 - in-process task concurrency (queue, priority, cancel, write lock)
- `90852ec` 12-05 feat: card 44 - memory notes (dedupe, TTL, pinned, archive instead of truncation)
- `4bd20c0` 12-05 fix: card 45 remainder - approval timeout and bash-vs-guard hole
- `d4c49ad` 12-05 feat: card 45-7 - real compaction gate (and the data it produced)
- `cfb8655` 12-05 feat: card 46 - six real long tasks via a deterministic generator
- `b772817` 12-05 feat: card 46 - eval runner overrides + honest status note
- `53b8c4f` 12-05 fix(calibrate): use setup_of so generated tasks do not KeyError

## 阶段 4 · 阶段化评测

_冻结基线 → 让长任务可判对错 → 第一批真实数据_

- `79a808d` 12-05 chore: phase 0 - baseline, tag pre-eval, drop duplicate resume call
- `c44b64b` 12-05 feat: phase 1 - long tasks become judgable (6/6 func+conv, 6/6 compaction)
- `f0f5c25` 12-05 docs: resume - add the failed-experiment narrative with real data
- `51e6af3` 12-05 feat: results-v1 - 6 long tasks x 2 arms, first real comparison
- `7d413b6` 12-05 chore: default experiments to deepseek-flash; record the single-cell check

## 阶段 5 · 事故与审计

_14M token 跑飞 → 熔断缺失；同类问题普查_

- `e88c638` 12-05 fix: no-progress circuit breaker (root cause of the 14M-token runaway)
- `a8b5e28` 12-05 fix: memory forget was writing AGENTS.md without approval
- `5a5a981` 12-05 fix: settings fail-closed + audit for the same bug class as the runaway
- `4daa330` 12-05 fix(boundary): close two deny-list bypasses found by adversarial audit

## 阶段 6 · Web 前端

_从 CLI 到浏览器：审批、流式、回放、设置页_

- `aef910d` 12-05 feat(eval): record the code version in every run
- `31d48dd` 12-05 feat(cli): --yes for non-interactive runs; void results-v1; usage guide
- `95f327d` 12-05 feat: web UI (browser front-end) + fix change capture hanging on big workspaces
- `04bce8a` 12-05 feat(web): v2 - workspace/model/effort/key selectors, sessions, trace, permission presets
- `6a3d2c8` 12-05 feat(web): real streaming + session replay
- `0bde8a5` 12-05 test(web): end-to-end coverage for the layer that had none
- `7b58425` 12-05 feat(web): smoother streaming - 150ms polling, blinking caret, sticky scroll
- `8141f8d` 12-05 feat(web): memory panel - see and write AGENTS.md conventions in the UI
- `b7ff394` 12-05 feat(web): persist the UI config so the workspace is fixed across restarts

## 阶段 7 · 对齐 DSH

_会话标题/置顶/重命名/归档、轨迹页、发送=停止_

- `3b3dd62` 12-05 feat(web): settings page, markdown, real trace, task concurrency, stop, 30min approval
- `a8c780f` 12-05 feat(web): session list matches DSH - title, current highlight, relative time
- `20da42c` 12-05 feat(web): DSH-aligned shell - send/stop toggle, per-session drafts, trace tab
- `297d77a` 12-05 fix(tests): repair setUp after the config-isolation patch
- `97598e7` 12-05 feat(web): reuse blank sessions instead of piling up empty ones
- `deabfb3` 12-05 feat(web): session rename, pin and archive (event-sourced like DSH)

## 阶段 8 · 拷打清单 P0–P2

_原子写、可取消、锁心跳、压缩退避、超限兜底、判分隔离、坏日志、归档_

- `574e02b` 12-05 fix(log): fsync the events recovery depends on
- `641ae52` 12-05 feat: P0-1 atomic writes, P0-2 cancellable tools
- `4a54dc5` 12-05 feat(P1-7): judge isolation attacks + separate grader failures from wrong answers
- `63db0b6` 12-05 feat(P1-5): back off after a failed compaction
- `6ae2dba` 12-05 feat(P1-6): fall back on context overflow - force one compaction and retry once
- `f6da8f5` 12-05 feat(P1-4): lock heartbeat - tell 'working' from 'wedged'
- `6f0a144` 12-05 docs(P0-3/P2-8): results-v2 tables and the architecture page
- `18fd96f` 12-05 fix(tests): platform-neutral long command in the cancel test
- `709264d` 12-05 feat(P2-9): corrupted-log reporting and a repair command
- `0083629` 12-05 feat(P2-10): archive command for finished session logs
- `9bb3f86` 12-05 docs: sync README with code (23 tools, 32 tasks, 437 tests, local web UI; cancel semantics)
- `bc99e21` 12-05 docs: clarify six-module view vs four-layer contract

