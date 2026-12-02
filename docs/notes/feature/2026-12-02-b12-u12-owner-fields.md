# B12-U12: `atomic_commit` 所有权字段闭环与 `/admission/open` 恢复接口

Status: implemented
Class: feature

## Decision

1. 在 `backend/services/finishing_guard.py` 新增 `_resolve_atomic_ownership()`，于 `pre_register_atomic_commit_sync` 与 `activate_permit_sync` 统一校验宿主、设备与活跃 `JOB` 租约的身份一致性（`host.boot_id`、`host.last_agent_instance_id`、`lease.fencing_token`、`lease.agent_instance_id`、`device.host_id == job.host_id`），并将 `fencing_token`、`agent_instance_id`、`boot_id` 写入/刷新到 `job.finishing_guard`，使真实 `atomic_commit` 护盾通过 `guard_owner_valid()`。
2. 在 `backend/services/finishing_guard.py` 与 `backend/api/routes/finishing_guard_admin.py` 补齐 `admin` 鉴权的 `POST /api/v1/finishing-guard/admission/open`（`FinishingGuardAdmission FOR UPDATE` 置 `admission_open=true`），用于 `U12` 激活验收前恢复准入，替代手工改库。
3. 新增真实 PostgreSQL 反 mock 契约测试 `backend/tests/services/test_atomic_ownership_u12_4206.py`（C17）：串联 `pre_register → activate_permit → POST /abort(force=false)`，在 `adb_connected=False` 下不 mock `guard_owner_valid` / `job_guard_deadline` / `project_job_finishing`，验证 `finishing` 投影（含 plan-run / devices / minimap / job 详情）、`abort_reaper` 豁免、宿主身份变更失效退出保护及 `/admission/close` ↔ `/admission/open` 闸门切换。

## Alternatives

- 仅在 `activate_permit_sync` 写三项所有权字段，不在 `pre_register_atomic_commit_sync` 校验或写入：被拒绝。`pre_register` 阶段若不校验并持久化同一套所有权字段，无法在准入前阻断错位租约，也与 v2.4 判据不符。
- 放宽 `guard_owner_valid()` 对 `atomic_commit` 跳过三项所有权字段校验：被拒绝。跨重启/切租约的 fencing 与宿主身份校验是防脑裂的核心安全不变量。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/services/test_cross_contract_u10_4206.py backend/tests/services/test_atomic_ownership_u12_4206.py backend/tests/integration/test_finishing_atomic_pg_interleaving_u4_4206.py backend/tests/services/test_finishing_job_deadline_u1_4206.py backend/tests/services/test_finishing_projection_u2_4206.py backend/tests/scheduler/test_abort_reaper.py` → 67 passed（含 U10 C15 12/12）
- `STP_GATE_BASE_REF=origin/main ./scripts/project_python.sh scripts/run_gates.py check:quick` → 16/16 OK

## Revisit

- `U12` 合入并部署后，调用 `POST /api/v1/finishing-guard/admission/open` 恢复准入并重跑 `#4206` 阶段 3 `Plan #287` 实机冒烟 1/2。
- 依 `#4206` v2.4 Scope 补充裁定，已在本 PR 同步补齐 `backend/tests/services/test_cross_contract_u10_4206.py` 夹具 `Host.last_agent_instance_id`。
