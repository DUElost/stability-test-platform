# V2-S4 U2：纯异步分级 force 中止与前端 OpenAPI/v2Client/useRealtimeV2 契约底座

Status: implemented
Class: architecture
Date: 2026-12-21
Requirement: `V2-S4-U2`（#4576 v1.5 / #4573）
Related ADRs: [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 V2-S4（Track B）U2（#4576 v1.5、#4573）
- **范围**：纯异步后端中止写面、OpenAPI/TS 契约刷新、前端 `v2Client`/`queryKeys`/`useRealtimeV2`；零新建表/迁移、零同步 DB 调用、零改动 `types.ts` 与 V1 `useSocketIO`。

## Decision

按 #4576 v1.5 §1 I3 与 §3 U2 落地：

1. **纯异步分级 force 中止（I3）**：新增 `backend/services/abort_v2.py`、`backend/api/schemas/abort_v2.py`、`backend/api/routes/abort_v2.py` 并挂载 `POST /api/v2/plan-runs/{plan_run_id}/abort`（登录态 `get_current_active_user`）。
   - 入参强校验：`skip_disarm=true` 必须 `force=true`，`disarm_timeout_seconds` 仅允许 5..30，违反返回 422；
   - 通过 U1 的 `classify_plan_run_engine(session, plan_run_id=...)` 做**单 Run** 判定：纯 `v1` 或尚未进入 Phase B 的 `QUEUED`/`PRECHECK` Run 返回 409 引导既有 V1 入口，不受根树 `mixed` 阻断；
   - 单异步事务按 `PlanRun → JobInstance → V2JobStreamState → DeviceLease` 锁序执行，持锁期间零 NATS I/O；重复中止写 `run_context["abort_requested"]` 时采用与 Go Agent `lanes.go:applyAbort` 一致的单调升级语义（`force |=`、`skip_disarm |=`、`disarm_timeout_seconds = min(...)`，仅升不降）；
   - `PENDING` 双子态分流：仍在 `run_context["v2_dispatch_outbox"]` 的未发布作业原子 pop outbox、置 `ABORTED`/`ended_at`、释放活跃 `DeviceLease(JOB)`、收敛预种 `V2JobStreamState`（`terminal_status="ABORTED"`、`log_stream_final_seq=0`、`log_occurrence_count=0`、`log_stream_complete=True`、`collector_health_status="OK"`、`collector_health_detail="cancelled_before_dispatch"`）并调用纯异步 `on_job_terminal`；已派发的 Stage 1/2 `PENDING` 与 Stage 3–5 `RUNNING` 绝不直接改 `ABORTED` 或撕裂租约，同事务写入 `run_context["abort_requested"]`（含 truthy `at`、`reason`、`force`、`skip_disarm`、`disarm_timeout_seconds`、`operator`、`requested_job_ids`，与 `admission_v2` / `plan_run_context.run_abort_pending` 互通）；
   - 提交后仅对持有非零有效 `(execution_epoch, lease_fencing_token)`（且活跃 `DeviceLease(JOB)` 代次匹配）的作业发布 Protobuf `Envelope(abort_command=AbortCommand(...))` 至 `stp.commands.host.<encode_kv_segment(host_id)>.abort`；已终态/零围栏/无活跃租约作业不发信并在回执 `skipped_jobs` 如实列出；NATS 未就绪或发布失败在 `delivery_status`/`delivery_error`/`command_results` 明确回执，绝不静默伪称已发送；
   - 写 `record_audit_async(action="v2_abort_plan_run")` 并登记 `BUSINESS_ACTIONS_ALLOWLIST`（business 90d，满足 #3017 守卫）。
2. **前端契约底座**：
   - 刷新 `contracts/openapi/openapi.json` 与 `frontend/src/utils/api/generated/schema.d.ts`；
   - `frontend/src/utils/api/v2Client.ts` 新增 `delivery`（projection/listFreezePackages/createFreezePackage/getFreezePackage/freezePackageFileUrl/listExports/requestExport/getExport/cancelExport）、`monitoring`（systemHealth/fleetLiveTelemetry/planRunLiveState/planRunLogMonitor）与 `planRuns.abort`，全部类型自 `./generated/schema` 派生；
   - `frontend/src/utils/api/queryKeys.ts` 新增共享 `v2Keys` 工厂；
   - `frontend/src/hooks/useRealtimeV2.ts` 在保留既有大写事件兼容逻辑的前提下，补齐 10 种 `v2.*` JSON 事件的局部 patch/精准失效；其中 `v2.job.stage_progress` 对齐 U1 `JobProgressBridge` 真实载荷（优先 `stage_key` 规范键、缺失时剥离 `WORKFLOW_STAGE_` 前缀回退、保留 `proto_stage=stage`），按 `row.stage === stageKey` 原地更新固定 6 槽 `six_stage_progress` 并同步 `prev.stages[stageKey]`，`outcome` 为 `""`/`"UNSPECIFIED"` 统一归一为 `"RUNNING"`；`v2.delivery.package_frozen` 追加按 `plan_run_ids` 与房间 Run 失效子 Run 投影，`v2.delivery.export_status` 失效 `deliveryProjectionAll()`，`v2.host.telemetry_edge` 的 `OFFLINE` 边沿不再乐观写 `present: true`。

## Alternatives

- **复用 V1 同步 `plan_run_abort.py` 加异步包装**：会引入同步 DB 调用并触碰 V1 中止热路径，违背 #4576 I3 与 `sync-db-ratchet` 零新增回流，故拒绝。
- **持锁期间发布 NATS AbortCommand**：会拉长 `PlanRun` 行锁持有时间并造成 DB 锁与网络 I/O 耦合，故拆为「提交后发布」两段，失败只在响应回执中显式暴露。
- **前端新写手写 V2 类型或扩展 `types.ts`**：违背 ADR-0078 与 #4576 约束，统一用 OpenAPI 生成类型与 `v2Client`，新增 `v2Keys` 仅补充查询键工厂。

## Verification

- 隔离 PG：`PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/tests/test_abort_v2.py backend/tests/test_audit_action_retention_guard_3017.py -q` 通过（**18 passed**, 4 warnings in 12.85s；第 2 轮补重复中止单调升级用例）。
- 覆盖参数 422（`skip_disarm` 无 `force`、`disarm_timeout_seconds` 越界）、纯 V1 / `QUEUED` / `PRECHECK` 409、404、未发布 outbox 内联终态化与租约释放/流状态收口/聚合标记、已派发 `PENDING`/`RUNNING` 不撕裂租约且发出非零 fencing Protobuf `AbortCommand`、NATS 不可用/发布失败显式回执、重复中止单调升级不降级，以及三组可回放并发交错（中止 × outbox 冲刷零派发；中止 × LaunchReceipt；中止 × JobCompletionReport）。
- 前端：`cd frontend && npx vitest run src/utils/api/v2Client.test.ts src/hooks/useRealtimeV2.test.tsx && npx tsc --noEmit` 通过（**2 files / 11 tests**，tsc 0 error）；`useRealtimeV2.test.tsx` 使用 U1 `JobProgressBridge` 真实载荷（`stage="WORKFLOW_STAGE_FLASH"` / `stage_key="FLASH"` / `outcome="UNSPECIFIED"` 与 `"SUCCEEDED"`）及后端真实 6 槽初始缓存，断言固定 6 槽不增长、`stages.FLASH` 正确更新且无 `WORKFLOW_STAGE_FLASH` 脏键、`UNSPECIFIED` → `RUNNING` 归一，并覆盖 `stage_key` 缺失回退、空 `outcome` 归一、子 Run 投影失效与 `OFFLINE` 遥测边沿。
- 静态门禁：`scripts/run_gates.py check:quick` **19 gates 全绿**（含 `lint-imports` C1–C5、`check_sync_db_ratchet.py --self-test` + 77/77、`export_openapi.py --self-test` + `--check --require-live --require-ts` 282 路径 / 587 Schemas 零漂移）、`check-internal-ip-leak.py --check` 通过（4917 文件）。
- 根测试：`.venv/bin/python -m pytest tests/ -q`（上一轮基线 **2781 passed, 20 skipped**；本轮变更仅前端 hook/test、`abort_v2` 重复中止字段与 Agent Note，未触及根测试覆盖面）。

## Revisit

- 现有 `log_funnel_v2.py` 的 `LaunchReceipt`/`JobCompletionReport` 摄取路径锁序为 `V2JobStreamState → JobInstance`，与本单元按方案要求的 `JobInstance → V2JobStreamState` 锁序相反；本单元为避免与并发完成摄取发生环，仅对未发布 outbox 子集的 `V2JobStreamState` 加 `FOR UPDATE`，已派发子集无锁读取 fencing 元数据。后续若统一锁序或引入 `JobResumeRequest` 递增 `execution_epoch`（#4576 §8），应同步复核该并发交错假设。
- 若后续需要 `AbortCommand` 投递保证（当前为提交后 best-effort + 显式失败回执），应评估持久化 outbox/重试语义，而非在持锁路径内等待 NATS。
