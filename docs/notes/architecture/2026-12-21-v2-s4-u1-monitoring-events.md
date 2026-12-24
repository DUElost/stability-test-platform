# V2-S4 U1：异步监控 API、真实 EventHub 生产者、持久引擎真源与僵死导出取消

Status: implemented
Class: architecture
Date: 2026-12-21
Requirement: `V2-S4-U1`（#4576 v1.4 / #4572）
Related ADRs: [ADR-0073](../../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md), [ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md), [ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md), [ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md), [ADR-0078](../../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)

- **批次 / 单元**：批次 V2-S4（Track B）U1（#4576 v1.4、#4572）
- **范围**：纯异步后端能力（零新建表/迁移、零同步 DB 调用）

## Decision

按 #4576 v1.4 §1（I1/I2/I4/I5）与 §3 U1 落地四块能力：

1. **持久引擎真源（I2）**：`backend/services/admission_v2.py` Phase B 在同一事务内
   写入永久 `run_context["execution_engine"] = "v2"`，并以
   `INSERT ... ON CONFLICT (uq_v2_job_stream_state_job_id) DO NOTHING` 幂等预种全部新物化
   作业的 `v2_job_stream_state` 初始行（`execution_epoch=1`、`lease_fencing_token=dev.lease_generation`）；
   同时提供统一只读判据 `classify_plan_run_engine -> "v1" | "v2" | "mixed"`：**单 Run 模式**
   仅查该 Run 自身的 `run_context.execution_engine` / `v2_job_stream_state` / `v2_log_occurrence`，
   严禁被根树级 `v2_delivery_package` 污染；**根树模式**汇总全树并兼容仅含 `v2_delivery_package`
   的存量单测。`delivery_v2` 投影显式返回 `execution_engine`，纯 v1 根树零误报
   `host_not_collected` / `stream_state_missing`。
2. **监控读面与运行态（I4）**：新增纯异步 `services/monitoring_v2.py`、`api/schemas/monitoring_v2.py`、
   `api/routes/monitoring_v2.py`，并在 `backend/main.py` 挂载与启停：
   - `GET /api/v2/system/health`（登录态）聚合 `collect_v2_infra_health()`、日志漏斗消费器、
     DevicePresenceWatcher、EventHub、JobProgressBridge 运行态与 `v2_delivery_export` 在途/僵死计数；
     **服务端按角色脱敏**，非 admin 仅见组件布尔态与脱敏计数（零 nats.url/endpoint/原始错误串）；
   - `GET /api/v2/fleet/live-telemetry`（登录态）强制 `host_ids` / `serials` 有界过滤（合计 ≤ 200，
     空过滤或超限返回 422），仅按显式键 `kv_get` 定点读取，绝不整桶扫描；部分开关关闭、
     TelemetryKV/NATS 未启用、NATS 瞬时未就绪或读取抛 `NatsBusError` / `ServiceUnavailable` 时
     统一返回 HTTP 200 + `kv_available=false` + 固定脱敏 `degraded_code`（空列表，零原始异常文本）；
   - `GET /api/v2/plan-runs/{plan_run_id}/live-state` 聚合 KV `job_progress` 与
     `v2_job_stream_state` 的六阶段进度、LaunchReceipt、有效计时起点、collector_health 盲态与
     execution_engine；
   - `GET /api/v2/plan-runs/{plan_run_id}/log-monitor` 聚合各主机盲态告警、实时去重
     Count/DeviceCount、风险分级与代表证据直传状态；
   - 四个浏览器只读接口在 `STP_V2_*=0` 时统一返回 HTTP 200 + `v2_enabled: false`（不返回 503，
     绝不向非 admin 透传 `NatsBusError` 原文）。
   - `log_funnel_v2.py` / `telemetry_kv.py` 暴露轻量只读运行态读取（`get_*_status`）。
3. **真实 EventHub 生产者补齐（I1）**：
   - `monitoring_v2.JobProgressBridge` 仅在 NATS + WS 双开时随 lifespan 启停，监听 KV
     `job_progress` 的 `job.*`，严格跳过 `None` 哨兵前初始快照与 DEL/PURGE，维护有界 LRU
     `job_id→plan_run_id` 缓存（按需异步单行查库），单 job 节流（阶段/步骤变化立即发，同阶段
     ≥500ms）后发布 `v2.job.stage_progress` 至 `plan_run:{plan_run_id}`；
   - `telemetry_kv.py` 两处边沿点在 `is_ws_v2_enabled()` 时分别发布 `v2.host.telemetry_edge` /
     `v2.device.offline_edge` 至 `fleet:devices`，保留原 `stp.events.presence.*` 核心主题；
   - `delivery_v2.create_freeze_package` 发布 `v2.delivery.package_frozen`；
     `delivery_export_v2` 在 request/claim/complete/cancel 路径发布 `v2.delivery.export_status`，
     全部 best-effort 不拖垮主事务。
4. **僵死导出取消逃生门（I5）**：新增纯异步 `POST /api/v2/delivery/exports/{export_id}/cancel`，
   仅允许 PENDING、已过 `claim_expires_at` 的 RUNNING 或 admin 显式 `force` 强撤；将导出行置
   `FAILED(error_code="cancelled_by_operator")` 释放局部唯一索引锁，调用 `record_audit_async`
   并发布 `v2.delivery.export_status`，绝不修改 `v2_delivery_package.status`（保持
   `PENDING_EXPORT`，可立即重发导出）。新增审计 action `v2_delivery_export_cancelled` 已在
   `backend/scheduler/audit_log_cleanup.py::BUSINESS_ACTIONS_ALLOWLIST` 登记（business 90d，
   满足 #3017 守卫与 required CI `pr-migrate-empty-db`）。
5. **v1.4 返修顺带收口**：`JobProgressBridge` 仅在实际发布时递增 `_published_count`（WS 关闭
   直接拒绝且不查库），拒绝无有效六阶段枚举的畸形 Protobuf；纯 `"v1"` Run 在 `live-state` /
   `log-monitor` 中不把 V1 作业/主机误标 `blind=True` / `no_stream_state`。

## Alternatives

- **把 `classify_plan_run_engine` 放进 `delivery_v2` 或新模块**：未采用。放入
  `admission_v2`（引擎标记的写入方），`delivery_v2 -> admission_v2` 无环，且 `.importlinter`
  C5 保持通过；否则可能在服务层引入新的环或重复判据。
- **按每个 Run 的缺失标记判 mixed**：未采用。存量测试与预演数据可能只有部分子 Run 有 V2 事实行；
  改为「仅显式 v1 标记与 V2 证据并存才判 mixed」，纯静默 Run 不稀释整棵 V2 根树。
- **为监控接口新增管理员专用 GET 接口**：未采用。所有读接口均为登录态，非 admin 通过服务端
  脱敏获得布尔态与计数，因此无需向 `test_admin_only_read_surface_register.py` 新增登记。
- **导出取消复用 `complete_delivery_export(FAILED)`**：未采用。取消需独立权限规则（过期 RUNNING
  或 admin 强撤）与固定审计/错误码，且必须保留冻结包 `PENDING_EXPORT`。

## Verification

- 隔离 PG（testcontainers postgres:16）+ 实连隔离 NATS 容器（`nats:2.15.3-alpine -js`）：
  - `backend/tests/test_monitoring_v2.py` + `test_admission_v2.py` + `test_delivery_v2.py` +
    `test_delivery_export_v2.py`（带 `STP_TEST_NATS_URL`）合跑 **52 passed**；新增覆盖
    fleet 部分开关/NATS 未就绪/注入含敏感地址 `NatsBusError` 与 `ServiceUnavailable` 均 200 +
    `kv_available=false` + 零原文泄漏；根树冻结包存在时单 Run 模式纯 V1 子 Run 判 `"v1"`
    且不查询 `v2_delivery_package`；无有效 stage 的畸形 Protobuf 拒绝发射；纯 V1 Run 不误标盲态；
  - `backend/tests/test_audit_action_retention_guard_3017.py`：**8 passed**（`v2_delivery_export_cancelled`
    登记通过）。
- `check_sync_db_ratchet.py --self-test` 与正式检查通过（77/77 基线零新增）。
- `lint-imports --no-cache`：C1–C5 全 KEPT（C5 无环）。
- `export_openapi.py --write`、`--self-test`、`--check --require-live --require-ts` 通过（刷新
  `FleetLiveTelemetryOut` 的 `kv_available` / `degraded` / `degraded_code` 字段）。
- `check-internal-ip-leak.py --check` 通过；`tests/test_admin_only_read_surface_register.py`
  7 passed；`scripts/run_gates.py check:quick` 19 gates 全绿；`tests/ -q` 2770 passed / 19 skipped。
- `pytest` 全程经 `.venv/bin/python scripts/run_pytest.py`（cgroup 6GiB 硬顶）。

## Revisit

- `classify_plan_run_engine` 的 `mixed` 语义目前以「显式 v1 标记与 V2 证据并存」为判据；
  若后续 U2 中止或 V1 退役流程引入新的混合形态，应同步复核该判据。
- `JobProgressBridge` 当前不落库、仅作实时事件扇出（ADR-0073 D5 要求 `StageProgressEvent`
  不落终态）；若后续需要持久化阶段历史，应新建独立事实层而非复用 `v2_job_stream_state`。
- 取消接口未提供批量取消/自动回收定时器；若僵死导出行成为常态，再评估后台回收任务。
