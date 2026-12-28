# U5 执行引擎收尾与日志漏斗代表授权健壮性

Status: implemented
Class: bug-fix

## Decision

本变更收口 `#4697`（批次 V2-Hardening-P2）后置单元 U5（来源 `#4607` P2 #8 与 `#4608` P2 #6，形态 M5），在 `#4682`（`#4701`/`#4702`）已合入 `origin/main@500418738` 且 U4 合入 `origin/main@fada7e830` 后接力实施；二次核对确认目标文件在 `500418738..fada7e830` 零漂移，`#4682` 未修复 U5 任何子项。仅改动以下文件（零新增 `STP_*` 环境变量、零新 DB 迁移、零 Protobuf 变更、未改 `agent-go/cmd/stp-agent/main.go`）：

- `agent-go/internal/engine/actions.go`（`findDeviceProcesses`）：新增 `parsePSHeaderPIDIndex` / `parsePSPID` / `looksLikeIntegerColumn`。解析 `ps` 输出时先识别并跳过表头（`PID` / `USER` / `UID` 起始行）并记录表头 `PID` 列索引；有表头时严格按该列索引取 PID；无表头时，若第 0/1 列均为数字则判定第 0 列为数字 UID、取第 1 列 PID（覆盖 `ps -A` 回退 `USER PID ...` 布局），非数字 USER 取第 1 列，显式两列 `PID ARGS` 取第 0 列。杜绝把数字 UID `10234` 误作 PID 强杀，同时不误伤 `PID ARGS` 两列输出与既有表头匹配误判。
- `agent-go/internal/engine/engine.go`（三处围栏与终态 outbox）：
  - `validateDispatch`：`GetLeaseFencingToken() == 0` 返回 `ErrInvalidDispatch`；
  - `HandleResumeResponse`：`handle.leaseFencingToken == 0 || resp.GetLeaseFencingToken() == 0 || !=` 返回 `ErrStaleFencing`，不得推进 epoch；
  - `checkFencing`：`handle.leaseFencingToken == 0 || leaseToken == 0 || !=` 返回 `ErrStaleFencing`；
  - 新增 `enqueueTerminalReportWithRetry`：对 `outbox.EnqueueAndNotify(report)` 的失败做有界重试（`terminalOutboxMaxAttempts = 4`、初始退避 `100ms` 指数翻倍），每次失败通过 `OnError` 记录 `outbox_enqueue`；退避等待与重试循环均受 `mainRootCtx.Done()` 约束，`Shutdown()` 取消后不再继续重试以保证不挂死；耗尽或停机中止时发出独立 `outbox_enqueue_exhausted` 信号并包装导出哨兵 `ErrTerminalReportNotPersisted`（含 `job_id` / `completion_id` / 尝试次数 / 根因）。重试结束后才释放 `activeJobs` / `bySerial` 登记；耗尽时仍释放登记以避免满盘后设备序列被永久占死，但先留下显性失败信号。
  - 既有全部正向测试夹具已带正整数 `LeaseFencingToken`（无需补正既有夹具）；新增 `agent-go/internal/engine/u5_hardening_test.go` 保留三处零值拒绝反例。
- `backend/services/log_funnel_v2.py`（代表授权健壮性）：
  - 新增 `DEFAULT_GRANT_RECLAIM_GRACE_SECONDS = 30`（仅常量 + 函数参数默认值，零新增环境变量）、`normalize_representative_grant_host_id`（空/全空白 fail-closed 抛 `ValueError`）与 `representative_grant_reclaim_cutoff`（`now - (ttl + grace)`，`ttl <= 0` / `grace < 0` 抛 `ValueError`）；
  - `_publish_representative_grant_or_rollback` 将 `host_id` 归一校验、`store.presign_put(...)`、`RepresentativeUploadGrant` / `Envelope` 构造、`host_command_subject(...)` 与 `bus.publish_jetstream(...)` 全部纳入 `try...except` 回滚域；任何异常（含 `presign_put` 抛错或空 `host_id`）均将 DB 中 `UPLOAD_STATE_GRANTED`（`"GRANTED"`）占位回滚为 `UPLOAD_STATE_NONE` 并清理 `is_representative` / `upload_grant_id` / `upload_bucket` / `upload_object_key` / `upload_granted_at`，再上抛原异常；
  - `_try_claim_representative_in_tx` 候选 `filters` 增加 `func.btrim(host_id, " \t\r\n\f\v") != ""`，丢弃空/全空白 `host_id` 不可投递行，避免反复选中再回滚形成活锁；派发 `host_id` 同步 `strip()`；reconcile 的 R4 兜底 `group_filters` 同步排除仅含空/全空白候选的问题组，避免占用 `limit` 名额饥饿；
  - 真实函数名核实为 `reconcile_expired_representative_grants`（规划方案原文 §3/§4.2 笔误写作 `reclaim_expired_representative_grants`，本次按真实符号实施），新增关键字参数 `grace_seconds: int = DEFAULT_GRANT_RECLAIM_GRACE_SECONDS`，到期回收 `cutoff` 由该参数计算：处于 `ttl` 与精确 `ttl + grace` 边界内的在途 `GRANTED` 不被误回收（严格 `< cutoff`），超过 `ttl + grace` 后正常回收并顺位补选。
- 测试与说明：`backend/tests/test_log_funnel_v2.py` 增加 5 例 PG 集成反例（`presign_put` 异常回滚、空/空白 `host_id` 回滚、claim 跳过空/空白候选与兜底补选不自选中空白组、grace 边界内外与参数覆盖），`tests/test_4697_u5_log_funnel_v2_grant_safety.py` 增加 11 例无 DB 纯逻辑单测接入 `pr-agent-tests`；`_FakeObjectStore` 补齐 `raise_on_presign` 注错点。

## Alternatives

- **`ps` 解析仅按固定列号 `fields[1]` 取 PID**：会破坏合法两列表头 `PID ARGS` 或未知表头布局；若仅用 `len(fields)==2` 启发式又仍可能被 USER/PID 忽略。放弃，采用表头 `PID` 列索引优先 + 无表头时双列数字按 UID/PID 处理的分层规则，并保留显式两列输出兼容。
- **outbox 写失败时无限重试直到成功**：盘满时会在 `Shutdown()` 的 `ShutdownGrace` 窗口内阻塞停机或永久占住任务 goroutine。放弃，采用最大次数 + 指数退避 + `mainRootCtx` 取消约束；每次失败与最终耗尽均经 `OnError` 显性记录并包装哨兵错误。
- **outbox 重试耗尽后保留 `activeJobs` 登记**：`Shutdown()` 的 `wg` 不等待已结束的 job goroutine，保留登记会让 `ActiveJobCount` 虚高且 `bySerial` 永久占住设备序列、后续更高 epoch 派发恒 `ErrDeviceBusy`，比释放更糟。放弃，采用「重试到界 → 发出 `outbox_enqueue_exhausted` → 释放登记」。
- **将 grace 做成新的 `STP_*` 环境变量或写入 `v2_infra.py`**：违反本批零新增环境变量硬约束。放弃，采用函数参数 + 模块常量默认值，便于调用方显式覆盖与单测验证。
- **在 `_publish_representative_grant_or_rollback` 只包住 `bus.publish_jetstream`**：恰是本次缺陷根因，`presign_put` 与空 `host_id` 异常会遗留 `GRANTED` 占位占住部分唯一索引槽位。放弃，采用整个签发/消息构造/发布链路统一回滚域。

## Verification

- 先红后绿（基线 `origin/main@fada7e830`；U5 目标路径在 `500418738..fada7e830` 无变更）：
  - Go 基线先红（`go test -count=1 -run TestU5 ./internal/engine/` 失败）：`findDeviceProcesses` 对 `USER PID ... 10234 5678 ...` 返回 `pids=[10234] want [5678]`，`stop_process` 实际发出 `kill -TERM 10234`；`validateDispatch(zero lease token)` 返回 `nil want ErrInvalidDispatch`；outbox 失败仅 `calls=1 stored=0 want 3 calls`、耗尽信号为空。修复后 `TestU5*` 全部通过（含 `shutdown_cancels_retry_wait_without_blocking`：`Shutdown()` 立即返回、`calls==1`、发出包装 `ErrTerminalReportNotPersisted` 的耗尽信号）。
  - Python 基线先红（`unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret ./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_log_funnel_v2.py -q -k u5`）：5 failed（`presign_put` 异常后占位未回滚、空/空白 `host_id` 仍可发布或未回滚、claim 选中空 `host_id` 行发布空 host 授权、grace 窗口内 `t0+929s` 被误回收 `(1, 1) != (0, 0)`）。修复后 `-k u5` 5 passed；
  - 根纯逻辑单测 `tests/test_4697_u5_log_funnel_v2_grant_safety.py` 11 passed（含 `grace=30` 常量、边界严格 `<` 判定、显式 `grace_seconds` 覆盖与非法窗口拒绝、空/空白 host fail-closed）。
- 全量命令（在本 worktree 实际运行通过）：
  - `cd agent-go && go vet ./... && go test -race -count=1 ./...`（16/16 包全部 `ok`）；
  - `unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret ./scripts/project_python.sh scripts/run_pytest.py backend/tests/test_log_funnel_v2.py -q`（14 passed，1 warning）；
  - `unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret ./scripts/project_python.sh scripts/run_pytest.py tests/test_offline_subset_guard.py tests/test_agent_import_boundary.py -q`（16 passed）；
  - `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`（通过：5100 个文件无真实内网主机地址）；
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`（19 道门禁全绿；首次运行因主 checkout `frontend/node_modules` 陈旧缺 `openapi-typescript` 致 `knip`/`openapi-drift` 失败，仅在本 worktree 内移除 `frontend/node_modules` 软链后执行 `npm --prefix frontend ci --prefer-offline --no-audit --no-fund` 安装 526 包、未改 lockfile，重跑 19/19 通过）。

## Revisit

- 若生产盘满持续超过本批重试窗口（约 700ms 内 4 次）导致终态仅留下 `outbox_enqueue_exhausted` 告警而未落盘，可在后续评估将 `terminalOutboxMaxAttempts` / 退避常量提升为 `ManagerConfig` 可配置项（本次为避免扩大 `main.go` 接口面保持常量）。
- `DEFAULT_GRANT_RECLAIM_GRACE_SECONDS = 30` 与 `stp_v2_log_funnel_grant_ttl_seconds` 的匹配需结合真实 `complete-upload` 网络耗时观察；若日后单次回执核验 SLA 变长，应通过 `reconcile_expired_representative_grants(grace_seconds=...)` 调用方显式覆盖，而不是新增 `STP_*` 环境变量。
- 若未来 Android 厂商 `ps` 输出出现非 `PID`/`USER`/`UID` 起始的新表头布局，应在 `parsePSHeaderPIDIndex` 扩展已知表头 token 与 `PID` 列识别，而不要回退到「第 0 列即 PID」旧逻辑。
