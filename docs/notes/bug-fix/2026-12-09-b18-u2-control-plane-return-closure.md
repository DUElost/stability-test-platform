# B18 U2：控制面全族归还闭环、return_state 双向一致与 #3837 入口修正

Status: implemented
Class: bug-fix

## Decision

按 `#4406`（批次 B18 v1.3）§3 U2 与 `#4409` 完成控制面设备归还义务全族可达性闭环、双向 `return_state` 一致性、`cancel` 作用域收窄、`#3837` 按步骤角色区分、前端 Schema 类型同步及停摆告警指标（同时覆盖 `#4398` 与 `#3837`）：

- **写入源 Fail-Closed**：`_upsert_open_debt_sync/async` 拒绝未登记在 `OBLIGATION_FAMILIES` 的族；`backend/services/finishing_guard.py` 复用共享常量 `FLASH_INTEGRITY_FAMILY`；
- **全族人工放行与 D6.5 门禁**：`DeviceReturnOverrideIn` 新增 `confirm_no_residual_flash_process: bool = False`，`apply_override_sync` 目标族改读 `OBLIGATION_FAMILIES`（`override_allowed=True`）；`families=None` 取全部常驻族与当前设备存在 open 欠账的事件屏障族（不污染未刷机设备）；当本次放行将关闭任一条 open `flash_integrity` 欠账且未确认无残留刷机进程时返回 HTTP `422`（`code="FLASH_RESIDUAL_PROCESS_CONFIRM_REQUIRED"`），确认放行后写入 `unverified` 并将确认标记写入审计 `details`；
- **`return_state` 双向一致性（D5.10）**：`close_flash_integrity_debts_sync` 支持可选 `device` / `job_id` / `source_job_id` / `target_state`；C15.2 核销关闭全设备 open `flash_integrity` 行并同步写入 `return_state["flash_integrity"] = {"state": "returned", "source": "job", "job_id": job.id, ...}`；`_recompute_return_state_from_open_debts` 在无 open 欠账时清理残留 `"debt"` 标记（事件屏障族移出，常驻族降回 `unverified`）；
- **`cancel_pre_registration_sync` 隔离**：`PRE_REGISTERED` 与 `GRANTED` 撤销分支均按 `source_job_id=job.id` 收窄关闭，仅当设备剩余 0 条 open `flash_integrity` 欠账时清理本 Job 写入的 `"debt"` 标记；
- **`#3837` 按 Job 实际步骤角色判别**：`_apply_job_disarm_to_debt_sync/async` 与 `init_device_return_sync` 处理 `result="failed"` 时，经 `_job_step_onboarded_for_family` + U1 `is_split_disarm_step_for_family` 校验实际 teardown 步骤（`job.pipeline_def` / `entry["step_id"]`），未拆分旧脚本（如 `gpu_finish@1.0.8`）落 `unverified` 而非 `DEBT`，`incomplete`/`not_executed` 仍记 `DEBT`；
- **聚合态、心跳筛选、API 类型对齐与停摆告警**：`device_aggregate_return_state` 改读 `OBLIGATION_FAMILIES`（事件屏障族仅存在时参与聚合）；`open_debts_for_host_sync` 仅下发 `auto_discharge_mode == "agent_disarm_script"` 族（保留 `disarm_only_unverified` 停服能力）；`agent_completion.py` 在 `UNKNOWN → RUNNING (late_completion_recovery)` 及终态转换覆写 `status_reason` 前捕获初始状态与既有 `status_reason`，写入 `job_terminalized` 审计 `details`（`recovered_from_unknown`、`prior_status_reason`），避免 `UNKNOWN` 恢复后终态 `FAILED` 丢失中断信号；`GET /devices/{id}/return-debts` 新增只读派生字段 `discharge_capability` 与 `discharge_blocker_reason`，经 `classify_open_debts_sync` 从 `JobInstance`、`PlanRun.run_context`、`finishing_guard`、`StepTrace(RUN_COMPLETE)` 与 `AuditLog` 提取真实中断信号对齐 `_flash_remediation_blocker`；`frontend/src/utils/api/types.ts` 同步 `DeviceReturnDebtItem` 与 `DeviceReturnOverrideRequest`（`discharge_capability` 与 `discharge_blocker_reason` 在 TS 侧设为可选以保持 U4 前现有 `DeviceReturnPanel.test.tsx` 兼容）；`refresh_device_return_debt_gauges` 覆盖全部 `OBLIGATION_FAMILIES`（消除 `flash_integrity` 落 `"unknown"`）并新增 `stp_device_return_debt_stalled{family, reason}` 指标与 `StabilityDeviceReturnDebtStalled` 告警（附 `promtool` 场景）。

涉及文件：`backend/services/device_return.py`、`backend/services/finishing_guard.py`、`backend/services/agent_completion.py`、`backend/api/schemas/device.py`、`backend/api/routes/devices.py`、`backend/core/metrics.py`、`deploy/prometheus/alerts-stability-platform.yml`、`deploy/prometheus/alerts-stability-platform.test.yml`、`frontend/src/utils/api/types.ts`、`backend/tests/services/test_b18_u2_device_return_closure_4409.py`、`backend/tests/api/test_device_return_debts_u6_3731.py`、`backend/tests/services/test_planner_legacy_history_success.py`、`backend/tests/services/test_agent_completion_replay_u5_3730.py`、`backend/tests/services/test_b13_u2_network_return.py`。

## Alternatives

1. 在 `DeviceReturnDebtOut` 新增字段但把 `frontend/src/utils/api/types.ts` 留到 U4 同步：会直接触发 `tests/test_api_response_shape_contract.py::test_model_fields_are_declared_in_ts` 阻断 `pr-agent-tests` 门禁；规划者已在 `#4406` v1.3 将 `types.ts` 的契约字段同步划入 U2，并将 `DeviceReturnDebtItem` 新字段声明为可选以兼容 U4 改造前的既有前端单测。
2. 对历史 B6/B13 测试夹具中的未拆分 `powercycle_finish`（`failed`）继续特例映射为 `DEBT`：与 ADR-0061 D2.9/D8.4 及 `#3837` 契约直接矛盾，且会导致 `gpu_finish@1.0.8` 同类旧脚本继续误锁全机队；经 `#4406` v1.3 确认后将 3 处历史测试夹具中模拟「已接入拆分版失败」的步骤统一升级为 `powercycle_disarm@1.0.8`。

## Verification

- 受影响后端隔离 PG 测试（17 个测试文件）：
  `TESTING=1 JWT_SECRET_KEY=test-secret venv/bin/python scripts/run_pytest.py backend/tests/services/test_b18_u2_device_return_closure_4409.py backend/tests/services/test_agent_completion_replay_u5_3730.py backend/tests/api/test_device_return_debts_u6_3731.py backend/tests/services/test_device_return_u3_3728.py backend/tests/services/test_device_return_lock_order_3728.py backend/tests/services/test_device_return_timezone_3793.py backend/tests/services/test_init_device_return_cli_3728.py backend/tests/services/test_finishing_atomic_d_atomic_u4_4206.py backend/tests/services/test_disarm_metrics_u2_3727.py backend/tests/services/test_disarm_results_u2_3727.py backend/tests/services/test_planner_legacy_history_success.py backend/tests/services/test_b13_u2_network_return.py backend/tests/api/test_disarm_policy_u8_3752.py backend/tests/api/test_init_return_u4_3729.py backend/tests/api/test_init_return_i5_u4_3729.py backend/tests/integration/test_finishing_atomic_pg_interleaving_u4_4206.py backend/tests/services/test_cross_contract_u10_4206.py -q`
- 根契约与 Prometheus 告警测试（5 个文件，含 `promtool`）：
  `venv/bin/python scripts/run_pytest.py tests/test_api_response_shape_contract.py tests/test_obligation_family_contract.py tests/test_prometheus_alerts_contract.py tests/test_alert_count_claims_are_live.py tests/test_alert_metric_producers.py -q`
- 快速门禁：
  `venv/bin/python scripts/run_gates.py check:quick`

## Revisit

- `#4411`（U4）落地 `DeviceReturnPanel.tsx` / `DeviceReturnOverrideDialog.tsx` UI 消费后，可将 `DeviceReturnDebtItem.discharge_capability` 视前端测试同步情况收紧为必填，并清零 `tests/test_obligation_family_contract.py` 的 `FRONTEND_PENDING_FAMILIES`。
- 后续若重启受控原子重刷自愈（原 Phase 2），在 `classify_open_debts_sync` 中按实际配置打开 `remediation_enabled` 时需复核 `_build_source_job_terminal_info` 信号覆盖与 `#4406 §8.1` 的 `_atomic_group_evidence_verified` 全成员校验。
