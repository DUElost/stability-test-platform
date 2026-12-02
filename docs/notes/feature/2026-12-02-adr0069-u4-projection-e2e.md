# Agent Note: ADR-0069 U4 — 「等待刷机通道」作业投影与全链路端到端验收（#4276）

Status: implemented
Class: feature

## Decision

1. **后端作业排队投影**（`backend/api/schemas/plan_run.py`、`backend/services/plan_run_devices.py`）：
   - 在 `DeviceMatrixItem` 新增 `pending_reason: Optional[str] = None`（不动 `PlanRunMinimapDeviceOut` 7 字段契约），由 `pending_reason_for_job(j)` 对命中 `is_flash_lane_pipeline(j.pipeline_def)` 的 `PENDING` 作业投影为 `"flash_lane"`，进入 `RUNNING`/非刷机作业则为 `None`。
2. **前端作业视图与详情抽屉**（`frontend/src/utils/api/types.ts`、`frontend/src/components/plan-run/DeviceOverview.tsx`、`frontend/src/components/plan-run/DeviceDetailDrawer.tsx`）：
   - `DeviceOverview` 的「等待/占用」列与执行悬停提示在 `execStatus === 'pending' && pending_reason === 'flash_lane'` 时展示「等待刷机通道」（不再在超过 120s 后误报「认领 SLA 已到期，recycler 将标记失败」）；
   - `DeviceDetailDrawer` 在状态胶囊旁与 KV 列表展示「等待刷机通道」，仅非刷机普通 `PENDING` 作业维持「认领 SLA 剩余」。
3. **跨模块端到端验收测试**（`backend/tests/integration/test_flash_lane_e2e_4276.py`）：
   - 覆盖同主机 15 台 MTK `adb_reboot` 并发 Monkey `OperationScheduler` 干扰压测（`K=1`、模拟 `/tmp/stp-flash-firmware.lock` 峰值并发 `1`、`flash COMPLETED → oobe STARTED` `< 0.5s`、`recycler` 交接宽限不误杀与「等待刷机通道」投影）；
   - 覆盖双 `PlanRun` + MTK / 展锐（常规与 BSL）/ `vbus_cycle` FIFO 混排、混合计划过 `WAITING_BARRIER` 提前释放通道、`_recover_unconfirmed_claims` 重投递计入 `active_lanes`、取消排队 `PENDING` 直接终态化、`atomic_group` 普通中止排空、`UNKNOWN → RESUME` 以及主机失联后 `recycler` 正常收口 `pending_timeout`。

## Alternatives

- **在前端或后端重写 `ui_status` 枚举为 `"waiting_flash_lane"`**：会打破列表/Minimap 的 `pending` 筛选桶与统计契约；保持 `ui_status = 'pending'` 并增加正交的 `pending_reason = 'flash_lane'`，与 B12 `finishing_kind` 同构且零筛选退化。

## Verification

- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py backend/tests/integration/test_flash_lane_e2e_4276.py backend/tests/services/test_plan_run_devices.py -v`：`9 passed`（最后一次 lint 清理后复跑，隔离 PG 测试库）
- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py backend/tests/integration/test_flash_lane_e2e_4276.py backend/tests/services/test_plan_run_devices.py backend/tests/api/test_plan_run_b2_3_minimap_pagination_job_83.py backend/tests/api/test_finishing_projection_api_u2_4206.py backend/tests/services/test_flash_lane_claim_4276.py backend/tests/scheduler/test_recycler_flash_lane_4276.py backend/agent/tests/test_flash_lane_permit_hold.py tests/test_agent_import_boundary.py -v`：`44 passed`（隔离 PG 测试库，最后一次业务/投影代码稳定态后执行）
- `npx vitest run src/components/plan-run/DeviceOverview.test.tsx src/components/plan-run/DeviceDetailDrawer.test.tsx`：`Test Files 2 passed (2), Tests 65 passed (65)`
- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_gates.py check:quick`：`16 gates` 全绿（含 `ruff`、`eslint`、`tsc`、`knip`、`layering`、`gov-surface` S1–S15/S5x）；`check_governance_surface.py --check --base origin/main` 与 `check-internal-ip-leak.py --check`（4600 文件）全绿通过

## Revisit

- 本单元完成 `#4276` / `ADR-0069` 批次全部代码与端到端验收测试；合入并按需发版热更新 Agent 后即达成全栈生效；`K ≥ 2` 仍受 ADR-0069 D6 四项物理拓扑/多实例实测门控。
