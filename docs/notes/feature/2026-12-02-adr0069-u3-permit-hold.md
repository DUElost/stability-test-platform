# Agent Note: ADR-0069 U3 — 刷机核心步到最小后继集连续持 OperationScheduler permit（#4276）

Status: implemented
Class: feature

## Decision

1. 在 `backend/agent/pipeline_engine.py` 引入 `flash_lane_permit_hold_span` 与 `is_flash_lane_init`（来自 `backend/agent/contracts/vbus_flash.py`）：
   - `_execute_lifecycle` 仅在非 `skip_init` 路径进入 `init` 时计算 `(start_idx, end_idx)` 并通过实例状态 `_flash_lane_span` / `_flash_lane_index_offset` 跨 `init_def[:defer_prefix]`、`deferred_flash_init_prefix` 后置 `_check_init_returns()` 与 `init_def[defer_prefix:]` 传递，保持 `_run_lifecycle_steps(phase, steps)` 双参数签名不破坏既有单测打桩。
   - `_run_lifecycle_steps` 在命中 `abs_idx == start_idx` 时开启 `_flash_lane_hold_active`；`_run_step_with_permit` 为首步获取 `OperationScheduler` permit 并缓存于 `_flash_lane_hold_permit`，在同一窗口后续步骤及期间触发的 `_check_init_returns()` 中直接复用同一 permit（不释放回队、不二次申请避免 `max_concurrent=1` 死锁），并仍逐跳校验丢锁/中止门控与执行各自的步级超时、`StepTrace` 及 ADR-0065 `atomic_group` 排空记账。
   - 仅当整段最小后继集（`end_idx`）全部完成、任一步失败、触发非受保护中止/丢锁或外层 `try/finally` 退出时，由 `_release_flash_lane_hold_permit()` 统一调用 `permit.release()` 并更新执行态。
2. 校验 `UNKNOWN → RESUME` 与旧 Agent 兼容路径：
   - `patrol_cycle_resume` / `teardown_resume`（`skip_init=True`）不进入 `init` 持槽区间，无多余 permit 持有或泄漏；`init` 阶段恢复则按原下标窗口完整复现连续持槽；
   - 不新增 `AGENT_CAPABILITIES` 条目，保持旧版控制面/Agent 双向兼容（D5.2）。

## Alternatives

- **改动 `_run_lifecycle_steps` 签名传参**：会破坏已有单测对 `engine._run_lifecycle_steps = lambda phase, steps: ...` 的签名假设；使用 `_execute_lifecycle` 包裹的实例游标状态可在零破坏的前提下覆盖分段 `defer_prefix`。
- **把 `flash_firmware + oobe_skip` 物理合并成单个步骤**：会丧失步级独立超时与逐条 `StepTrace`，违背 ADR-0069 D1.1 / D3.2。

## Verification

- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py backend/agent/tests/test_flash_lane_permit_hold.py backend/agent/tests/test_flash_lane_contract.py backend/agent/tests/test_vbus_init_check_order_3892.py backend/agent/tests/test_b12_u5_critical_section_4206.py backend/agent/tests/test_flash_critical_section_u6_4206.py backend/agent/tests/test_step5b_integration.py backend/agent/tests/test_pipeline_engine_checkpoint.py backend/agent/tests/test_lifecycle_engine.py backend/agent/tests/test_teardown_resume_4222.py tests/test_agent_import_boundary.py -q`：`206 passed`
- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_pytest.py backend/agent/tests/ tests/test_agent_import_boundary.py -q`：`3925 passed, 2 skipped, 1 failed`（唯一失败 `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails` 属本机环境真实 `dialout`/提权状态泄漏，非本次改动引入）
- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python scripts/run_gates.py check:quick`：`16 gates` 全绿（含 `gov-surface` S1–S15/S5x、`layering`、`ruff`、`compileall`、`tool-manifest`）
- `check_governance_surface.py --check --base origin/main` & `check-internal-ip-leak.py --check`：全绿通过

## Revisit

- 需在 U1（已合入 `#4321`）与 U2（已合入 `#4326`）基础上与 U4（作业视图「等待刷机通道」投影及跨模块集成压测）联调并按 ADR-0058 D9 经独立复核合入。
