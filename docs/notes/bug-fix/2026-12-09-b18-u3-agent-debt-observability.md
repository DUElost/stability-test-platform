# B18 U3：Agent ReturnDebtConsumer 消除未知族静默丢弃与 422 停摆显式告警

Status: implemented
Class: bug-fix

## Decision

按 `#4406`（批次 B18 · §3 U3）与 `#4410` 修复 `backend/agent/device_return.py` 中 `ReturnDebtConsumer` 的两处静默失明路径（对应 `#4398` 与 `#3837` 现场实证）：

1. **`ReturnDebtConsumer.receive` 非 `ONBOARDED` 族去重告警**：对心跳 `return_debts[*].families` 中不在 `ONBOARDED` 的族不再静默丢弃，改为按 `(device_id, token_digest, family)` 在 `self._unsupported_family_warned` 去重后输出 `logger.warning("return_debt_family_not_supported device_id=%s serial=%s family=%s", ...)`，同条记录内合法的 `ONBOARDED` 族继续正常入队调度；
2. **`ReturnDebtConsumer._execute` / `_schedule` 422 停摆独立态与重评估**：
   - 上报 `/return-discharge` 返回 HTTP `422` 时，尝试态改为独立状态 `_UNVERIFIED_REJECTED_RESULT = "unverified_rejected"`（不再伪装 `"executed_unverified"`），并输出 `logger.error("return_debt_discharge_unverified_stalled device_id=%s family=%s status=422", ...)`；
   - `_Debt` 按族记录 `attempt_epochs` 与 `attempt_policies`（快照目标族 `ONBOARDED` 的 `disarm_script`、`disarm_min_version`、`verified_device_classes` 及 `registry.resolve` 返回的 `package_sha256`）；`unverified_rejected` 不进入 30 分钟周期重试，仅在设备重连 `epoch` 推进或目标族脚本版本/包 SHA/策略变化时允许重新触发清偿；
3. 新增反例单测 `backend/agent/tests/test_device_return_u3_4410.py` 覆盖未知族去重告警、422 独立态与断线重连 / `ONBOARDED` 版本与包 SHA 变更重触发，并同步更新 `backend/agent/tests/test_powercycle_disarm_transient_3989.py` 原 422 断言以对齐新契约。

涉及文件：`backend/agent/device_return.py`、`backend/agent/tests/test_device_return_u3_4410.py`、`backend/agent/tests/test_powercycle_disarm_transient_3989.py`、`docs/notes/bug-fix/2026-12-09-b18-u3-agent-debt-observability.md`。

## Alternatives

1. 每次心跳对非 `ONBOARDED` 族直接打印 `WARNING` 而不做 `(device_id, token_digest, family)` 去重：5 秒一次心跳会持续刷爆 Agent 日志并掩盖其它故障；按 `(device_id, token_digest, family)` 去重既消除静默丢弃又避免刷屏。
2. 422 后仅靠设备断线重连 `epoch` 重试、不感知 `ONBOARDED` 版本/包 SHA/白名单变更：Agent 热更新提升 `disarm_min_version` 或更新脚本包后若设备未物理断开仍会永久停摆；通过 `_family_policy_key` 快照可在不引入定时轮询风暴的前提下即时恢复。
3. 修改 `backend/agent/contracts/device_return.py` 增设跨端尝试态常量：超出 `#4410`（U3）声明 scope，`"unverified_rejected"` 为 Agent 本地重试状态机内部态，不向控制面协议导出。

## Verification

- `env -i PATH="$PATH" PYTHONPATH=. venv/bin/python scripts/run_pytest.py backend/agent/tests/test_device_return_u3_4410.py backend/agent/tests/test_onboarded_gpu_b7_u1_3810.py backend/agent/tests/test_return_debts_u4_3729.py backend/agent/tests/test_powercycle_disarm_transient_3989.py -v` → 66 passed
- `env -i PATH="$PATH" PYTHONPATH=. venv/bin/python scripts/run_pytest.py backend/agent/tests/ -q` → 3954 passed, 2 skipped, 1 failed（`test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails` 为本机 `main` 基线既有失败，与 U3 无关）
- `venv/bin/python scripts/run_pytest.py tests/test_obligation_family_contract.py tests/test_payload_root_clean_3112.py -v`（提交后）→ 23 passed
- `venv/bin/python scripts/run_pytest.py tests/ -q --ignore=tests/test_alembic_upgrade.py --ignore=tests/test_script_seed_governance.py --ignore=tests/test_diag_readonly_role_pg.py --ignore=tests/test_seed_default_params_face_3289.py --ignore=tests/test_disarm_guard_migration_3752.py`（提交前运行）→ 2749 passed, 19 skipped, 1 failed（仅 `test_payload_root_clean_3112.py::test_real_repo_payload_root_is_clean` 因新单测文件尚未 `git add` 失败；提交后单独复跑 `test_payload_root_clean_3112.py` 全过）
- `venv/bin/python scripts/run_gates.py check:quick`（提交后）→ 16 gates 全绿通过

## Revisit

- 后续若 `#4421` 将 `monkey`/`sleep` 接入阶段 C `ONBOARDED`，Agent 热更新后对应族自动脱离 `return_debt_family_not_supported` 路径，无需改本逻辑；
- 若未来增加控制面动态下发设备白名单策略（不依赖 `ONBOARDED` 热更新），需将策略版本号/摘要纳入 `_family_policy_key`。
