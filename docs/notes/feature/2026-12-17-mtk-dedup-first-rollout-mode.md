# B8 阶段二支持 MTK 全量放量入场开关（带切量水位线保护）

Status: implemented
Class: feature

## Decision

在 `SchedulerSettings` 与 `partition_mode_admission` 增补 MTK 全量切量能力，支撑 ADR-0062 §9.2 阶段 B 从单 run 白名单试点平滑过渡到 MTK 全量放量，同时硬守 ADR-0062 D13 第 2、3、5 条不变量：

1. **新增两个受控配置键**（`backend/core/settings/scheduler.py`）：
   - `STP_DEDUP_FIRST_MTK_ALL_RUNS`（默认 `False`）：开启后，所有实际 `plan_run_id >= STP_DEDUP_FIRST_MIN_PLAN_RUN_ID` 的 MTK 分区均进入 `DEDUP_FIRST` 准入候选，且继续与 `STP_DEDUP_FIRST_PLAN_RUN_IDS` 白名单取并集。
   - `STP_DEDUP_FIRST_MIN_PLAN_RUN_ID`（默认 `0`，`ge=0`）：切量水位下界。当 `STP_DEDUP_FIRST_MTK_ALL_RUNS=True` 时，Settings 校验强制要求 `STP_DEDUP_FIRST_ENABLED=True` 且 `STP_DEDUP_FIRST_MIN_PLAN_RUN_ID > 0`。
2. **硬保护存量与在途分区（ADR-0062 D13 第 2 条）**：
   - `plan_run_id < STP_DEDUP_FIRST_MIN_PLAN_RUN_ID` 且不在白名单内的无模式记录分区以 `REASON_BELOW_ROLLOUT_FLOOR` 拒绝入场、不回写模式行，确保打开全量开关后生产正在运行的存量任务与历史任务完全隔离不受影响。
   - 对 `plan_run_id >= STP_DEDUP_FIRST_MIN_PLAN_RUN_ID` 的新建 MTK 分区（含首轮前即 `FAILED` 的运行，满足 ADR-0062 D15），完整保留原有准入门禁：MTK-only（D13 第 3 条）、旧链副作用拦截、`partition_capability_evidence` 全主机心跳 `scan_round_v1` 强校验与候选等待（`held=True`）。
3. **同步环境变量规范与模板**：更新 `backend/.env.example` 与 `docs/development/environment-variables.md`。

## Alternatives

- **方案甲（复写 `STP_DEDUP_FIRST_PLAN_RUN_IDS="*"` 通配符）**：否决。会弱化既有白名单的正整数强校验（破坏「配错试点 ID 必报错」护栏），且无法提供切量下界，会导致任意历史无记录 `SUCCESS` 分区在手动 `extract` 等入口被开关回读误划入 `DEDUP_FIRST`，违反 ADR-0062 D13 第 2 条。
- **方案乙（按 `PlanRun.status == RUNNING` 过滤替代水位线）**：否决。切量瞬间仍在跑的存量 `RUNNING` 任务与切量后秒级进入 `FAILED` 的新任务（D15）边界不清；正整数 `MIN_PLAN_RUN_ID` 边界单一、确定、零歧义。

## Verification

- 配置与准入测试：`scripts/run_pytest.py tests/test_settings_scheduler.py backend/tests/services/test_b8_4043_partition_mode_admission.py backend/tests/services/test_b8_4043_partition_hold.py backend/tests/services/test_b8_4043_entry_points.py -q`
- 仓级静态门禁（含 `env-key-drift`）：`scripts/run_gates.py check:quick`

## Revisit

- 生产完成单 run 金丝雀与 MTK 全量切量（阶段 B）并推进到 ADR-0062 §9.2 阶段 D 下线旧链后，可随旧链清理一并收敛白名单与水位线开关。
