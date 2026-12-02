# Agent Note: ADR-0069 U2 — 控制面统一 K-Lane 刷机通道与 #3976 交接宽限（#4276）

Status: implemented
Class: feature

## Decision

1. 在 `backend/core/settings/scheduler.py` 新增 `stp_flash_lane_concurrency`（对应 env `STP_FLASH_LANE_CONCURRENCY`，默认 `1`、`ge=1`）与 `flash_lane_handoff_grace_seconds`（对应 env `FLASH_LANE_HANDOFF_GRACE_SECONDS`，默认 `180`、`ge=0`），并在 `backend/services/vbus_flash_admission.py` 导出 `flash_lane_concurrency()`、`is_flash_lane_lifecycle` 与 `is_flash_lane_pipeline`（同步更新 `tools/dev/env_inventory.py` 与 `docs/development/environment-variables.md`）。
2. 修改 `backend/services/agent_claim.py` 将原 ADR-0063 D4.5 独立 `vbus_slots` 并发上限统一收口至主机级通道上限 `K`（ADR-0069 D2.3 / D3.3）：
   - `_recover_unconfirmed_claims` 对 `is_flash_lane_pipeline` 作业按统一 `K` 计入重投递配额（非 `vbus_cycle` 刷机仍受 Agent `normal_slots` 容量限制但不再通过 `normal_slots` 绕过 `K`）；
   - 认领第 6a 步过滤全部 `is_flash_lane_pipeline` 作业（不让刷机占满普通容量或绕过 `K`）；
   - 认领第 6b 步统一以 `_active_flash_lane_job_ids`（`RUNNING` 且 `coalesce(execution_state, '') NOT IN ('WAITING_BARRIER', 'PATROL_SLEEP')`）计算 `available_lanes = max(0, K - active_lanes)`，按 FIFO `(created_at, id)` 混排发放两类候选：在线健康设备上的非 `vbus_cycle` 刷机（受剩余普通容量约束）与 `vbus_slots > 0` 时满足 ADR-0063 D4 豁免设备的 `vbus_cycle` 刷机。
3. 修改 `backend/scheduler/recycler.py`（ADR-0069 D4.3）：SQL 查询原样保留 `~host_has_running_job`（含 `WAITING_BARRIER` 与 `PATROL_SLEEP`）；当 `~host_has_running_job` 成立且待检 `PENDING` 作业命中 `is_flash_lane_pipeline` 时，仅在「主机 `ONLINE`、未退役、`last_heartbeat` 在 `HOST_HEARTBEAT_TIMEOUT_SECONDS` 内、且距交接宽限起点不超过 `flash_lane_handoff_grace_seconds`」时推迟 `pending_timeout` 并写入 `pending_skip_ids`（避免阻塞后续批次）。宽限起点优先取同主机最近一次已终态/`UNKNOWN` 刷机作业的 `ended_at`（为空回退 `last_progress_at`），尚无终态刷机作业时取该主机最早入队 `PENDING` 刷机作业的 `created_at`。

## Alternatives

- **沿用 6a 普通名额 + `_claimable_vbus_jobs` 双通道并行**：会导致 `adb_reboot`/展锐与 `vbus_cycle` 同主机突破 `K=1` 并产生 `/tmp/stp-flash-firmware.lock` 头阻塞。
- **在 `recycler` 中用 `active_lanes > 0` 替代 `host_has_running_job`**：会在先到设备处于长 `WAITING_BARRIER` / `PATROL_SLEEP` 期间误杀同批尚在排队的设备；保留 `host_has_running_job` 并加合交接宽限期可兼顾长 barrier 与 `K=1` 机间切换窗。
- **将 `flash_lane_handoff_grace_seconds` 硬编码或独立写回 `PlanRun`**：`SchedulerSettings` 支持环境变量覆写与热测复位且符合 `env_inventory` 单源契约。

## Verification

- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py backend/tests/services/test_vbus_flash_claim_3892.py backend/tests/services/test_flash_lane_claim_4276.py backend/tests/services/test_agent_claim_split_brain_3931.py backend/tests/services/test_agent_claim.py backend/tests/services/test_vbus_flash_admission_3892.py backend/tests/scheduler/test_recycler_flash_lane_4276.py backend/tests/scheduler/test_recycler.py tests/test_agent_import_boundary.py tests/test_env_inventory.py -v`：`122 passed`（隔离 PG 测试库，含原 `test_vbus_slot_does_not_consume_normal_capacity` 按 ADR-0069 D2.3 修订后的双态与 `K=1` 互斥断言）
- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_gates.py check:quick`：`16 gates` 全绿（`env_inventory` 319 个读取名、`ruff`、`eslint`、`tsc`、`knip`、`compileall`、`layering` 5 kept/0 broken、`gov-surface` S1–S15/S5x 等全过）
- `check_governance_surface.py --check --base origin/main` & `check-internal-ip-leak.py --check`：全绿（4587 个文件无真实内网主机地址）

## Revisit

- 本单元为控制面认领与回收器改动；Agent 侧 `flash → 最小后继集` 连续持 `OperationScheduler` permit 由 `U3` 实施，前端「等待刷机通道」投影及跨模块端到端压测由 `U4` 收口（#4276）；后续 `K ≥ 2` 需满足 ADR-0069 D6 四项实测。
