# B18 U1：共享义务族注册表 OBLIGATION_FAMILIES 与 CI 完备性守卫

Status: implemented
Class: feature

## Decision

按 `#4406`（批次 B18）§3 U1 与 §3.1 及 `#4408` 在共享契约 `backend/agent/contracts/device_return.py` 建立唯一义务族注册表与守卫棘轮，消除「可写入欠账集合 > 可清偿/放行集合」的分裂（F1/F3/F4）：

- 新增 `FLASH_INTEGRITY_FAMILY = "flash_integrity"` 与 `OBLIGATION_FAMILIES` 注册表，覆盖全部 6 个 `footprint_disarm` 常驻族（`power-cycle`、`sleep`、`mtbf`、`gpu`、`monkey`、`usb_net`）及事件屏障族 `flash_integrity`，显式声明 `kind`、`auto_discharge_mode`、`remediation_mode`、`override_allowed`、`override_precheck` 与 `aggregate_mode`；
- 新增纯函数 `classify_debt_discharge_capability` 返回四态能力（`auto_discharge` / `disarm_only_unverified` / `remediation_flash` / `manual_override_only`）及阻断原因，显式识别 `usb_net` 双侧回读、`power-cycle`/`gpu` 已验证 vs 未验证机型（`Z2581`）以及 `flash_integrity` 洁净失败 vs `force_abort`/`UNKNOWN`/`lease_lost`/`graceful_shutdown`；
- 新增纯函数 `is_split_disarm_step_for_family` 供 U2 按 Job 实际 teardown 步骤区分拆分 `disarm_onboarded` 脚本（如 `gpu_disarm@1.0.0`、`powercycle_disarm@1.0.8`）与未拆分旧脚本（如 `gpu_finish@1.0.8`）；
- 新增离线 CI 守卫 `tests/test_obligation_family_contract.py`（随 `pr-agent-tests` 必跑），实现有限红/绿清单 G1–G6 与 R1–R6：对非白名单动态表达式与未注册族 fail-closed，对 `backend/services/device_return.py` 6 个内部循环/辅助函数保留精确 `(文件路径, 函数名)` 白名单，并在 G5 中以 `FRONTEND_PENDING_FAMILIES = frozenset({"usb_net", "flash_integrity"})` 标注 `#4411`（U4）过渡出口（仅减不增）；
- 在 `backend/agent/tests/test_device_return_u1_3726.py` 补充四态能力矩阵与拆分步骤角色单测。

涉及文件：`backend/agent/contracts/device_return.py`、`tests/test_obligation_family_contract.py`、`backend/agent/tests/test_device_return_u1_3726.py`、`docs/notes/feature/2026-12-08-b18-u1-obligation-registry-guard.md`。

## Alternatives

1. 在 `tools/dev/` 新增独立门禁脚本并修改 `scripts/run_gates.py` / `.github/workflows/ci.yml`：改动面超出 U1 scope，且根 `tests/` 离线测试已由 required check `pr-agent-tests` 必跑；采用 `tests/test_obligation_family_contract.py` 零CI接线增量即可阻断合入。
2. 对 `backend/services/` 所有 `family=` 变量传入全面静态禁止：需要重构 `device_return.py` 内部 6 个循环/辅助函数，属于 U2 之外的无必要耦合；按 `#4406` v1.1 §3.1 G4 对这 6 个精确 `(文件, 函数)` 保留受控白名单、其余一律 fail-closed，使 U1 可独立过 CI 且零越界。

## Verification

- `venv/bin/python scripts/run_gates.py check:quick` → 通过（16 gates 全绿）
- `venv/bin/python scripts/run_pytest.py tests/test_obligation_family_contract.py backend/agent/tests/test_device_return_u1_3726.py -v` → 51 passed
- `venv/bin/python scripts/run_pytest.py tests/ -q --ignore=tests/test_alembic_upgrade.py --ignore=tests/test_script_seed_governance.py --ignore=tests/test_diag_readonly_role_pg.py --ignore=tests/test_seed_default_params_face_3289.py --ignore=tests/test_disarm_guard_migration_3752.py` → 2748 passed, 19 skipped
- `venv/bin/python scripts/run_gates.py`（`check:pr` 到 `agent-tests`）：`agent-tests` 3947 passed, 2 skipped, 1 failed（`backend/agent/tests/test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails` 在 `main` 基线同现失败，与 U1 无关）

## Revisit

- `#4411`（U4）补齐 `frontend/src/components/device/deviceReturn.ts` 中的 `usb_net` 与 `flash_integrity` 标签后，同 PR 将 `tests/test_obligation_family_contract.py` 的 `FRONTEND_PENDING_FAMILIES` 清零为 `frozenset()`；
- `#4409`（U2）合入时将消费 `OBLIGATION_FAMILIES`、`FLASH_INTEGRITY_FAMILY`、`classify_debt_discharge_capability` 与 `is_split_disarm_step_for_family`。
