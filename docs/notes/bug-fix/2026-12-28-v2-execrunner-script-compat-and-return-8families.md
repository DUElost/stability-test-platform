# V2 Go 执行器核心脚本兼容与 8 族设备归还对齐（V2-RB-U2 / #4682）

Status: implemented
Class: bug-fix
Related: #4682, #4683, ADR-0061, ADR-0073, ADR-0058

## Decision

按批次 `#4682` v1.1 §2.2 与 §2.3 的验收清单，实施 RB-U2（严格 12 路径 Scope，零改存量脚本、零改 proto、零新增迁移、零新增 `STP_*` 环境变量）：

- **执行器参数双通道（`execrunner/runner.go`）**：保留 `0600` `STP_PARAMS_FILE`，同时对 `len(json) <= 65536` 的步骤参数注入 `STP_STEP_PARAMS`；超限时仅走文件且显式 `delete(merged, "STP_STEP_PARAMS")`，防止 `CleanEnv=false` 继承父进程残留值与 `E2BIG`。
- **脚本运行时契约（`engine/actions.go`、`cmd/stp-agent/main.go`）**：
  - `STP_LOG_DIR` 改为同一 `(JobID, ExecutionEpoch)` 共享的 `<JobLogsRoot>/job-<id>-epoch-<epoch>`（`0700`，未配置时回退 `os.TempDir()/stp-agent-job-logs`），跨步保留以支撑 Stage 2 `setup_network` ↔ Stage 5A `teardown_network` 读写 `network_snapshot.json`；仅对 `>24h` 且非当前目录的历史目录做有界清理（扫描 ≤128、每次删除 ≤8）。
  - 保留 `BaseEnv` 的 `PYTHONPATH` 并前置脚本 `workDir` 以及探测到的含 `usb_net_manager.py` 的 `<agent_dir>` 和 `<agent_dir>/..`（镜像 `pipeline_engine.py` 双路径口径）；`ADBBin` 非空且子进程环境未设 `STP_ADB_PATH` 时注入 `STP_ADB_PATH`；凭据清洗路径不变。
  - `cmd/stp-agent/main.go` 在 `DefaultStepExecutor` 初始化处接线 `JobLogsRoot = <StateDir>/job_logs` 与 `ADBBin = cfg.ADBBin`（零改配置变量）。
- **输出双解析与 ADR-0061 防伪造（`actions.go`）**：`__STP_RESULT__:<json>` 优先级与既有字段语义全保留；无前缀时只解析 stdout 最后一个非空行的 JSON 对象：
  - `success == false` 时把 `ExitCode == 0` 提升为 `ExitCode = 1`，强置 `LaunchVerified=false`、`ReadbackConfirmed=false`，并把矛盾的 `disarm_result="confirmed"` 降级为 `FAILED`；
  - Stage 3 仅 `success == true && skipped != true` 置 `LaunchVerified=true`，并提取正整数 `active_pid`/`pid` 与 `segment_id`；
  - Stage 5A 支持 `disarm_result`（别名 `disarm_status`）、`readback`、`readback_summary`：`readback == "readback_failed"` 必置 `ReadbackFailed=true`，仅显式 `disarm_result == "confirmed"` 且非 `success == false` 置 `ReadbackConfirmed=true`；裸 `{"success": true}` 保持 `EXECUTED_UNVERIFIED`，末行非 JSON 不回扫前文。
- **8 族设备归还对齐（`contracts/device_return.py`、`services/device_return.py`、前端 `deviceReturn.ts`）**：
  - 登记 `aging-ddr`：`FAMILY_STEPS`（footprint `aging_ddr_setup`、disarm `aging_ddr_finish`、disarm_onboarded `aging_ddr_disarm`）与 `OBLIGATION_FAMILIES`（`footprint_disarm` / `auto_discharge_mode=none` / `remediation_mode=none` / `override_allowed=True` / `aggregate_mode="event_scoped"`）；`flash_integrity` 保持不入 `FAMILY_STEPS`（R6）。
  - `init_device_return_sync` 遍历 `FAMILY_STEPS` 时跳过 `aggregate_mode == "event_scoped"` 的族，存量 6 常驻族已 `returned` 的 V1 设备不再被写入 `aging-ddr: unverified`，聚合态保持 `returned`。
  - `_normalize_disarm_results` 改为按 `OBLIGATION_FAMILIES` 接纳已登记族，`flash_integrity` 经 Stage 1 上报进入 V2 归还结算时不再被静默过滤。
  - `_teardown_steps_from_pipeline` / `_job_step_onboarded_for_family` / `_pipeline_step_id_to_script` 识别 `pipeline_def["workflow_version"] == 2` 的唯一规范 `v2_steps` 契约（规范 proto `stage` 枚举名、`POST_5A_DISARM` 短别称、整数 `7`，以及 `action` 或 `(action_kind, action_name)` 归一化）；V2 下不再因 `_family_onboarded` 截断，命中拆分 `*_disarm` / `teardown_network` / `monkey_teardown` / `sleep_finish` / `mtbf_finish` / `builtin:stop_process`（含 `obligation_family` 核对）及 Stage 1 `flash_integrity` 返 `True`，命中旧未拆分 `*_finish@1.0.x` 返 `False`（不误建债）。V1 路径保持不变。
  - 前端将 `'aging-ddr'` 加入 `EVENT_SCOPED_FAMILIES` 与 `FAMILY_LABELS`（`Aging DDR`），不加入 `STANDING_FAMILIES`；单测同步 2/8 族断言与仅 6 常驻族 `returned` 的 V1 聚合断言。

## Alternatives

- **所有参数改走 `STP_PARAMS_FILE`、不注入 `STP_STEP_PARAMS`**：弃——存量 V1 脚本普遍读取 `STP_STEP_PARAMS`，仅文件通道会造成 `_adb.params()` 空参数回归；双通道 + 64 KiB 上限与 V1 行为一致。
- **每次脚本执行独立 `STP_LOG_DIR`**：弃——会切断 `setup_network` 与 `teardown_network` 之间 `network_snapshot.json` 的跨步共享；per-job/epoch 共享目录既有隔离又保留跨步快照，且通过 mtime 刷新与 24h 清理避免泄漏。
- **V2 下对所有 `*_finish` 一律返 `False`**：弃——`sleep`/`mtbf` 的唯一 teardown 脚本就是 `sleep_finish`/`mtbf_finish`，一律拒绝会让两族 5A 失败永远停在 `unverified`；按是否存在独立拆分 disarm 脚本区分，既能覆盖 8 族又不给旧 `powercycle_finish@1.0.x` / `gpu_finish@1.0.x` / `aging_ddr_finish` 误建债。
- **把 `flash_integrity` 加入 `FAMILY_STEPS` 或仅在 `_normalize_disarm_results` 特判**：弃——前者逆 R6 合约，后者会绕开 V2 Stage 1 识别；改用 `OBLIGATION_FAMILIES` 过滤并在 V2 路径按 Stage 1 FLASH 步骤识别。

## Verification

- Go：`cd agent-go && go vet ./... && go test -race -count=1 ./internal/execrunner ./internal/engine ./cmd/stp-agent`（覆盖 `STP_PARAMS_FILE` `0600`/`STP_STEP_PARAMS` 64 KiB 边界与超限 `delete` 父残留、共享 `STP_LOG_DIR` 跨步快照、`PYTHONPATH`/`STP_ADB_PATH`/凭据清洗、`success=false` 提权、矛盾 confirmed 防伪造、Stage 3 `skipped:true`、裸 `success:true` 与末行非 JSON 不回扫）。
- 隔离 PG：`.venv/bin/python scripts/run_pytest.py tests/test_obligation_family_contract.py backend/tests/test_proto_v2_contract.py backend/tests/services/test_b18_u2_device_return_closure_4409.py backend/tests/test_v2_device_return_compat.py`（新增测试覆盖 V1 6 族 `returned` init 零 `aging-ddr` 键、V2 8 族 + `builtin:stop_process` 5A 失败建债、V2 旧 `*_finish@1.0.x` 不误建债、V1 6 族零回归）。
- 前端：`cd frontend && npx vitest run src/components/device/deviceReturn.test.ts src/components/device/DeviceReturnOverrideDialog.test.tsx && npx tsc --noEmit`。
- 门禁：`.venv/bin/python scripts/run_gates.py check:quick`、`tools/dev/check-internal-ip-leak.py --check`、`env_inventory.py --check`、`lint-imports`、`check_sync_db_ratchet.py`（结果见 PR 描述/复核记录；本地成功不替代 required CI）。

## Revisit

- **N3 前端弹窗**：`DeviceReturnOverrideDialog.tsx` 仅在 `hasOpenFlashIntegrity` 时展示 `REGISTERED_FAMILIES`，仅含 `aging-ddr` 欠账时无法单选该族（勾选「全部专项」仍可放行）；本单元按方案不改该文件，留独立小单收口。
- **独立部署态 `PYTHONPATH` 边界**：自动前置的 `<agent_dir>`/`<agent_dir>/..` 依赖从 `ScriptsRoot` 或脚本 `workDir` 向上探测 `usb_net_manager.py`；若目标主机将 `STP_SCRIPTS_ROOT` 指向与 `agent/` 树解耦的独立目录，`setup_network`/`teardown_network` 仍依赖宿主进程 `BaseEnv` 的 `PYTHONPATH` 显式包含 `usb_net_manager.py` 所在目录，部署验收前须确认。
- **跨批衔接**：V2-S5 U1b 产出规范 `v2_steps`/`pipeline_def` 后，应以真实编译产物联跑本单 `_job_step_onboarded_for_family`（8 族与旧 finish 边界）与执行器双协议解析；如 `pipeline_def` 字段形态调整须同步校验。
