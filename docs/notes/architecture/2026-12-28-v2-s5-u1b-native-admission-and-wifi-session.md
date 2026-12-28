# V2-S5 U1b：原生六阶段准入、WiFi 池安全水合与 V2AdmissionPump

Status: implemented
Class: architecture
Date: 2026-12-28
Requirement: `V2-S5-U1b`（#4683 v1.1 / #4685）
Related ADRs: [ADR-0058](../../adr/ADR-0058-planned-batch-execution.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0061](../../adr/ADR-0061-device-return-contract.md), [ADR-0066](../../adr/ADR-0066-unified-network-supply-and-usb-net.md), [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)

- **批次 / 单元**：批次 `V2-S5`（Track B）U1b（#4683 v1.1 / #4685）
- **范围**：严格限定 6 个路径（`backend/services/admission_v2.py`、`backend/scheduler/precheck_reaper.py`、`backend/services/abort_v2.py`、`backend/main.py`、`backend/tests/test_admission_v2_native_s5.py`、本 Agent Note）；零新表与 Alembic 迁移、零 OpenAPI / 前端类型漂移、与全部开放 PR 及 `#4682` 零文件重叠。

## Decision

按 #4683 v1.1 与 #4682 v1.1 §2.3 共钉的唯一规范 `v2_steps` 契约，落地原生 V2 六阶段准入引擎、WiFi 池安全水合与纯异步 `V2AdmissionPump`：

1. **原生 `workflow_version == 2` 编译（`backend/services/admission_v2.py`）**：
   - 快照含 `workflow_version == 2` 且 `v2_steps` 非空时跳过 V1 `build_lifecycle_from_snapshot`，由 `compile_v2_steps` 归一化为唯一规范元素契约：每项必须含 `step_id`、`stage`（规范 Proto 枚举名，兼容输入枚举整数与短别称）、`sort_order`、`enabled`、`action_kind`（`ACTION_KIND_BUILTIN` / `ACTION_KIND_SCRIPT`）、`action_name`（裸名）、`action_version`（builtin 恒为 `""`）、`action`（恒为裸 `<kind>:<name>`，严禁拼接 `@<version>`）与 `params`（dict）。
   - 纯 `builtin:*` 作业不再因 `expected_scripts` 为空命中 `no_expected_scripts` 致命拦截；期望脚本清单改从已启用 script 动作解析。`builtin:stop_process` 必须显式携带 `params.obligation_family`，缺省时按专项键映射补全并校验其为 8 族规范名（`mtbf` / `power-cycle` / `gpu` / `monkey` / `sleep` / `aging-ddr` / `usb_net` / `flash_integrity`，与 Go `DisarmResults` 键名同源）；无法归属时确定性失败 `stop_process_missing_obligation_family`。
   - V1（`workflow_version != 2`）路径保持原有 `build_lifecycle_from_snapshot` 与 `no_expected_scripts` 语义零回归；Phase B 维持 `PlanRun(FOR NO KEY UPDATE) → PlanRunHost → Host → Device(ORDER BY id) → ResourcePool(ORDER BY id)` 锁序与 `#4704` `.with_for_update(key_share=True)` 口径。
2. **B3 确定性欠账阻断（`backend/services/admission_v2.py`）**：
   - Phase B 复核目标设备时，若存在任意 ACTIVE `MAINTENANCE` 租约或任一 open `DeviceReturnDebt`（含 `flash_integrity`），准入必须收敛为确定性非重试 fatal `device_return_debt_open`，绝不把既有 `MAINTENANCE` 覆写为 `JOB` 租约；该判据先于可重试的 `device_busy` / `device_offline`。
3. **H1 WiFi 明文 `password` 零落盘 + 发前内存水合**：
   - Phase B 对原生 V2 快照递归剥离 `password` 键并回写脱敏后的 `plan_snapshot`；`JobInstance.pipeline_def` 与 `run_context["v2_dispatch_outbox"]` 仅保留 `network_pool_id` / `ssid` / `pool_name` / `resource_type` / `egress` 等非敏感标识，`ResourceAllocation.allocated_params` 同样不含密码。
   - `_flush_dispatch_outbox_async` Step 1 在持有 `PlanRun FOR NO KEY UPDATE` 的短事务内按 `ResourceAllocation → ResourcePool` 实时读取 `ssid` 与 `password` 到内存映射；Step 2 编码 Protobuf `StageDispatchCommand` 前仅对内存步骤参数水合凭据，绝不回写 PG。
4. **H2 `wifi` 池事务分配与 `DeviceNetworkSession` 预留（`admission_v2.py` / `abort_v2.py`）**：
   - 当 `run_context` 或快照（含步骤参数）请求 `network_pool_id` 时，Phase B 在 `Device` 锁之后按 `ResourcePool.id ASC FOR UPDATE` 加锁并校验：池存在、活跃且 `resource_type == "wifi"`（`usb_net` 等其他类型确定性拒单 `network_pool_type_unsupported`）；目标设备当前无活跃 `DeviceNetworkSession`（否则可重试 `DEVICE_BUSY` / `active_network_session`）；按 `DeviceNetworkSession ∪ ResourceAllocation` 联合去重核容量（满额可重试 `RESOURCE_BUSY` / `wifi_pool_full`）。
   - 同事务写入非敏感 `ResourceAllocation` 与 `DeviceNetworkSession(resource_type="wifi", source="job", status="RESERVED")`，防止纯 WiFi 作业在 5A 被误建 `usb_net` 欠账锁机。
   - `abort_v2.py` Set A 未发布 outbox 内联取消路径在 `Device` 之后、`DeviceLease` 之前按 id 预锁活跃 `DeviceNetworkSession`，并同事务调用 `settle_job_network_session_async` 释放 `RESERVED` 会话，保持 `Device → DeviceNetworkSession → DeviceLease` 的 I5 锁序；随后既有逻辑复位 `BUSY` 设备状态。
5. **H5 + U1a C2 纯异步 `V2AdmissionPump` 与 V2 `PRECHECK` 独占回收**：
   - `backend/scheduler/precheck_reaper.py::reconcile_stale_precheck_v2` 扫描增加 `func.coalesce(PlanRun.run_context["execution_engine"].astext, "") != "v2"`，排除 V2 Run 并保留 `run_context IS NULL` 与 V1 Run。
   - `V2AdmissionPump` 仅认领 `QUEUED` 且 `execution_engine == "v2"` 的作业；每轮先独占回收超时 V2 `PRECHECK`（`precheck_started_at < now - PRECHECK_ACTIVE_STALE_SECONDS`，按 `admission_requeue_attempts` 有界重排回 `QUEUED`，达 `max_admission_requeue_attempts` 收敛为 `FAILED` 并写审计），再逐条调用 `admit_plan_run_v2`；单轮与单条异常均严格隔离，不因坏数据退出后台循环。
   - 暴露 `get_v2_admission_pump_status()`，固定字段：`running`、`last_tick_at`、`queued_depth`、`consecutive_failures`、`last_error_code`；其中 `consecutive_failures` 为连续含异常轮次计数，干净轮清零，`last_error_code` 记录本轮异常或 fatal 原因并在干净轮清空。
   - `backend/main.py` lifespan 在 `is_nats_enabled() and is_admission_v2_enabled()` 门控下启动准入泵（不耦合 `STP_V2_WS_ENABLED`）；`_lifespan_cleanup` 必须在 `close_nats_bus()` 之前停止 `V2AdmissionPump`。

## Alternatives

- **在准入 Phase B 直接把已有 `MAINTENANCE` 欠账租约转为 `JOB` 租约**：违反 ADR-0061 欠账保护与 #4683「绝不覆写 `MAINTENANCE → JOB`」；欠账清偿/人工放行属于 `device_return` 职责，准入只做确定性阻断 `device_return_debt_open`，因此不采用。
- **把 WiFi `password` 随 `plan_snapshot` / `pipeline_def` / `outbox` 落盘，仅在 API 出口脱敏**：违反 H1「零落盘」与纵深防御，且会把凭据扩散到 PlanRun 历史/Job 历史与导出面；改在 `_flush_dispatch_outbox_async` Step 1 按 `ResourceAllocation → ResourcePool` 读内存凭据、编码后即丢弃，代价是发送前多一次同事务只读查询。
- **让 V2 `PRECHECK` 继续由同步 `precheck_reaper` 回收**：`precheck_reaper` 走同步 `SessionLocal` 与 SAQ 假定，V2 准入没有 SAQ 任务且要求纯异步链路；因此 `precheck_reaper.py` 显式排除 V2，由 `V2AdmissionPump` 独占回收并保持单一回收者。
- **准入泵只在显式触发时运行或直接复用 V1 准入泵**：V1 准入泵以 `coalesce != 'v2'` 排除 V2 且依赖 SAQ/同步事务，无法满足原生 V2 纯异步与 NATS 派发语义；因此实现独立纯异步 `V2AdmissionPump`，且仅由 `is_nats_enabled() and is_admission_v2_enabled()` 门控。

## Verification

- 隔离 PG + 隔离 `nats:2.15.3-alpine -js` 单测（`unset TEST_DATABASE_URL`，经 `scripts/run_pytest.py` 套 cgroup 内存硬顶）：
  - `scripts/run_pytest.py backend/tests/test_admission_v2_native_s5.py -q`：**37 passed**。
  - `scripts/run_pytest.py backend/tests/test_admission_v2_native_s5.py backend/tests/test_admission_v2.py backend/tests/test_abort_v2.py backend/tests/test_v2_s5_v1_isolation.py backend/tests/test_v2_device_return_compat.py -q`：**113 passed, 1 skipped**。
  - 相邻回归 `scripts/run_pytest.py backend/tests/test_v2_lease_renewal_and_status.py backend/tests/scheduler/test_precheck_reaper.py backend/tests/services/test_admission_queue_step2.py backend/tests/services/test_admission_queue_step4.py -q`：**109 passed**。
  - 覆盖：原生 `workflow_version=2` 纯 `builtin:*` 准入与规范契约；真实编译产物直喂 U1a `is_vbus_flash_snapshot` / `resolve_run_offline_policy` 与 RB-U2 异步 `handle_job_lease_release` 的 8 族 5A 建债及 `powercycle_finish` / `gpu_finish` / `aging_ddr_finish` 不误建债、`sleep_finish` / `mtbf_finish` 正常建债；`MAINTENANCE` 租约与 open `DeviceReturnDebt`（含 `flash_integrity`）确定性 `device_return_debt_open`；PG 三处与 `allocated_params` 零明文密码且真实 NATS Protobuf 步骤参数含水合密码；WiFi 池联合去重满额、并发串行、活跃会话拦截、`usb_net` 拒单、`DeviceNetworkSession(wifi, RESERVED)` 预留与 `abort_v2` Set A 释放及设备态复位；`precheck_reaper` 忽略 V2 且保留 V1/NULL；准入泵坏行隔离、结构化状态指标、陈旧 V2 `PRECHECK` 独占回收与 `main.py` 先于 `close_nats_bus()` 关停。
- 静态与治理门禁：
  - `scripts/run_gates.py check:quick`：**19 gates 全绿**（含 ruff、eslint、tsc、knip、compileall、lint-imports C1–C5 `5 kept, 0 broken`、inner-imports `602 / 602`、sync-db-ratchet `77 / 77`、openapi-drift `282 路径 / 587 Schemas` 零漂移）。
  - `tools/dev/check_governance_surface.py --check --base origin/main`：通过（阻塞项 S1–S15、S5x 全绿）。
  - `tools/dev/export_openapi.py --check --require-live`：通过（live-backend；282 路径 / 587 Schemas 零漂移）。
  - `tools/dev/check-internal-ip-leak.py --check`：通过（5096 个文件无真实内网主机地址）。
  - `PYTHONPATH=. lint-imports --no-cache`：C1–C5 **5 kept, 0 broken**；`tools/dev/check_sync_db_ratchet.py`：**77 / 77** 零涨棘轮。

## Revisit

- 批次 `V2-S5` U2 / U3 落地 `trigger_v2.py` 后，需在联合验收中确认触发方写入 `plan_snapshot` / `run_context` 的 `network_pool_id` 位置与本单元的全来源收集口径一致，并确认 `v2_dispatch_outbox` 投影保持脱敏。
- 本批仅放行 `resource_type == "wifi"`；`usb_net` 池 V2 原生触发留待 `stp-agent-priv` V2 `usb_net` 账本专题验收后，再评估开放 `network_pool_type_unsupported` 闸门。
- 若后续出现非 WiFi 步骤亦使用名为 `password` 的参数，`_strip_password_keys` 的宽松递归剥离需要按动作白名单收窄，避免误删无关脚本参数。
- `V2AdmissionPump` 的状态指标目前仅模块内暴露，未接入监控/HTTP 面；若运维需要纳管，可在监控聚合端点中只读引用 `get_v2_admission_pump_status()`。
