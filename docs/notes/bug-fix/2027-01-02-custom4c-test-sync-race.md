# Agent Note: 修复 `custom4c_test.go` 首轮上传失败信号竞态

Status: implemented
Class: bug-fix

背景：PR #4775（仅后端改动）在 `a181bbdc6` 上的 `pr-agent-go-tests` 偶发失败（Run `53254818254` / Job `164920146558`），报错位于 `TestCustom4CInterleave4CTickAnd5BDrain/skip5B_force_abort_never_drains_and_leaves_disarm_debt_untouched`（`custom4c_test.go:1067`）：断言 `summary.UploadErrors == 1`，实际得到 `0`。

## Decision

在 [custom4c_test.go](../../../agent-go/internal/engine/custom4c_test.go) 中，将 3 处「在 `uploader.fn` 返回错误前关闭 channel」的同步方式统一改为等待 `custom4CKVRecorder.notify`（与同文件既有 `schedule_b_tick_verified_false_then_5b_drain_retries_and_succeeds` 一致）：

- `TestCustom4CInterleave4CTickAnd5BDrain/skip5B_force_abort_never_drains_and_leaves_disarm_debt_untouched`
- `TestCustom4CInterleave4CTickAnd5BDrain/drain_deadline_bounded_and_defaults_are_90s_and_klane_2`
- `TestCustom4CDoesNotBlockShutdownGrace/shutdown_during_5b_drain_keeps_clean_teardown_and_log_stream_complete`

根因：`syncCustom4CStep`（[custom4c.go](../../../agent-go/internal/engine/custom4c.go) 第 638–648 行）在 `UploadFileRaw` 返回后先检查 `if ctx.Err() != nil`，随后才执行 `st.uploadErr++`；而 `publishCustom4CKVLocked`（第 892–898 行）只在 `!syncCancelled && ctx.Err() == nil` 时写入 `job4c` KV。此前测试在 `uploader.fn` 返回前即发出信号并紧接着调用 `HandleAbort`，可能早于 `st.uploadErr++` 取消 `ctx`，导致 `UploadErrors` 为 `0`。改为等待 `kvRec.notify` 后，channel happens-before 保证首轮上传失败计数已完成并落盘到 KV。

不修改任何生产代码。

## Alternatives

- 在 `uploader.fn` 外加 `sleep`：引入固定延迟且仍无法给出 happens-before 保证，不采用。
- 修改 `syncCustom4CStep` 在 `ctx.Err() != nil` 时也累计 `st.uploadErr`：改变取消路径既有语义，超出测试竞态治理最小范围，不采用。
- 在 `custom4CHook` 新增 `after_tick_sync` 钩子：已有 `custom4CKVRecorder.notify` 同步原语且同文件相邻用例已使用，无需侵入生产代码。

## Verification

- 在隔离 worktree `.wt/fix-custom4c-test-sync-race`（基于 `origin/main@c73e0c817`）执行：
  - `gofmt -l agent-go/internal/engine/custom4c_test.go`：无输出（格式一致）。
  - `go vet ./...`：通过。
  - `go test -race -count=1 ./internal/engine`：通过（`11.884s`）。
  - `go test -race -count=50 -run '^TestCustom4CInterleave4CTickAnd5BDrain$/^(skip5B_force_abort_never_drains_and_leaves_disarm_debt_untouched|drain_deadline_bounded_and_defaults_are_90s_and_klane_2)$' ./internal/engine`：通过（`4.221s`）。
  - `go test -race -count=50 -run '^TestCustom4CDoesNotBlockShutdownGrace$/^shutdown_during_5b_drain_keeps_clean_teardown_and_log_stream_complete$' ./internal/engine`：通过（`1.116s`）。
  - 上述两个 `-run` 模式均以 `-v -count=1` 复核命中全部 3 个子用例并 `PASS`。
- `/home/debian13/stability-test-platform/.venv/bin/python scripts/run_gates.py check:quick`：`env-inventory`（373 个读取名）与 `ruff` 通过；`schema-at-head` 因未设 `DATABASE_URL` 跳过；`eslint` 因新建 worktree 未安装 `frontend/node_modules` 失败（本 PR 未改前端，依赖 CI `lint`）。
- 完整 `agent-go` 其他包测试与 required CI：pending（待 PR 触发）。

## Revisit

- 若后续在 `custom4c_test.go` 中新增依赖「首轮 tick 上传完成后再取消/终止」的用例，应继续复用 `kvRec.notify` 或同等 post-return 同步信号，不得在 `uploader.fn` 返回前关闭 channel。
