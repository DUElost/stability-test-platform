# B12-U10：跨单元契约修补（C14 / C15）

Status: implemented
Class: feature

## Decision

落地 `#4206` 规划 v2.2 单元 **U10**（必须复核），修补 U4/U5 已合入代码三缺口：

1. **C14 / B1（`pipeline_engine.py`）**：`_execute_step` 在
   `is_deferred_flash_step` 上对「丢租约或已取消」一律判
   `not_executed:lease_lost`。U10 在 `_atomic_drain_active()` 且普通 abort
   （非真实失租、非 force）覆盖该 Job 时，对**同组**步骤豁免，使混合 Plan
   abort 链能跑完 `oobe_skip` 并落 `ABORTED` + `atomic_group_completed=true`。
2. **C15.1 / B5（`finishing_guard.py` + `pipeline_engine.py`）**：
   `pre_register_atomic_commit_sync` 按 `current_step_key` **精确匹配**冻结
   成员；缺失 → `step_key_required`，不匹配 → `step_key_mismatch`，**不得**
   回退索引 0。临界区预算**只**取冻结成员 `timeout_seconds`，
   `step_timeout_seconds` 不得覆盖。引擎经 `STP_CRITICAL_SECTION_STEP_KEY`
   注入 plan `step_key`，并在 gate 上绑定权威 `step_key`（覆盖脚本硬编码族名）
   且剥离 enter 侧 `step_timeout_seconds`。
3. **C15.2 / B4（`agent_completion.py`）**：`atomic_group_completed=true`
   但 `atomic_group_evidence` 为空或未核验时，**不得**调用
   `close_flash_integrity_debts_sync`；跳过原因写入
   `job_terminalized` 审计 `flash_integrity_close_skipped`（可见）。

U6 已合入后翻转
`test_c11_3_real_execute_step_reproduces_u5_oobe_skip_abort_contract` 的
`xfail`，并把夹具从失效的 `engine._run_script` 改为真实路径
`_run_script_action`（否则复现钉永远空 calls）。

## Alternatives

- **只改脚本侧读 env、不绑 gate**：U6 已发布版本硬编码族名，仅写 env 会令
  fail-closed 立即拒纳线上 enter；gate 绑定把权威 `step_key` 收口在引擎侧，
  脚本新版本再对齐 env 即可。
- **空 evidence 时拒绝整个 `/complete`**：会使 Job 卡在非终态；本单元选择
  允许终态落库但**不清偿** `flash_integrity`，原因进审计，更符合「屏障不得
  假绿关闭」。
- **不补 U4 交错缺键夹具、另开跟进**：第 1 轮复核判 informational 5×
  `step_key_required` 为本 PR 引入回归，已在本单元最小配套收口（不得放宽
  U10 闸或 skip）。

## Verification

```bash
./scripts/project_python.sh scripts/run_pytest.py \
  backend/agent/tests/test_flash_critical_section_u6_4206.py::test_c11_3_real_execute_step_reproduces_u5_oobe_skip_abort_contract \
  backend/tests/services/test_cross_contract_u10_4206.py \
  backend/tests/integration/test_finishing_atomic_pg_interleaving_u4_4206.py::TestC4PreRegisterAbort \
  backend/tests/integration/test_finishing_atomic_pg_interleaving_u4_4206.py::TestC5ActivatePermitWatchdog \
  -q
STP_GATE_BASE_REF=origin/main \
  ./scripts/project_python.sh scripts/run_gates.py check:quick
```

第 2 轮返修额外验收：C14 三负例在「豁免条件放宽」变异（`ordinary_abort_drain =
True`）下必须变红；恢复后与正例同绿。required CI 以 PR 为准。

**线上效果未复现**：本单元三项缺陷均在隔离 PG16 / 非 mock 引擎夹具下复现并
闭合；**未**在生产控制面或实机混合 Plan abort / 空 evidence `/complete` /
错 `step_key` enter 路径上复跑观测。激活前须按 #4206 §5.2 冒烟。

## Revisit

- U6 脚本族仍硬编码 `step_key=<family>`；后续脚本版本应优先读
  `STP_CRITICAL_SECTION_STEP_KEY`，与引擎 env 契约对齐后可去掉 gate 绑定。
- 阶段 3 激活前 U10 须独立复核 PASS；合入不等于生效；Draft、禁 auto-merge。
