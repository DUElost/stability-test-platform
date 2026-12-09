# B18 U4：前端设备归还面板对齐 usb_net / flash_integrity、discharge_capability 与 D6.5 确认

Status: implemented
Class: feature

## Decision

按 `#4406`（批次 B18 v1.3）§3 U4 与 `#4411` 对齐前端设备归还展示、聚合口径、人工放行 D6.5 门禁及 G5 静态守卫（消费 U2 在 `frontend/src/utils/api/types.ts` 已冻结同步的字段）：

- **`frontend/src/components/device/deviceReturn.ts`**：
  - 将 6 个常驻义务族（`STANDING_FAMILIES`：`power-cycle`、`sleep`、`mtbf`、`gpu`、`monkey`、`usb_net`）与事件屏障族（`EVENT_SCOPED_FAMILIES`：`flash_integrity`）显式分离，`REGISTERED_FAMILIES` 覆盖全部 7 族；`FAMILY_LABELS` 补齐 `usb_net: 'USB 供网'` 与 `flash_integrity: '刷机完整性'`；
  - `deviceReturnAggregate` 与后端 `device_aggregate_return_state` 严格对齐：事件屏障族仅在 `returnState` 存在对应条目时参与 `debt > unverified > returned` 聚合（缺失不拉低 `returned`），常驻族缺失仍按 `unverified` 处理；
  - 新增 `dischargeCapabilityLabel` 与 `dischargeBlockerReasonLabel` 映射四态能力（`auto_discharge`、`disarm_only_unverified`、`remediation_flash`、`manual_override_only`）及阻断原因，对缺省或未知值优雅降级不抛错；
- **`frontend/src/components/device/DeviceReturnPanel.tsx`**：
  - 展示 `usb_net` 与 `flash_integrity` 欠账行与设备聚合徽标，逐条渲染 `discharge_capability` 与 `discharge_blocker_reason` 提示标签；
  - 从 `debts` 派生设备是否含 open `flash_integrity` 欠账并传入 `DeviceReturnOverrideDialog`（`hasOpenFlashIntegrity`，默认 `false` 保持向后兼容）；
- **`frontend/src/components/device/DeviceReturnOverrideDialog.tsx`**：
  - 在存在 open `flash_integrity` 欠账时提供 `flash_integrity`（「刷机完整性」）专项选项；当选中 `flash_integrity` 或「全部专项」时强制显示 D6.5 确认勾选框（「已确认目标宿主机无残留刷机进程」），未勾选时阻止提交并展示错误提示，勾选后在提交载荷携带 `confirm_no_residual_flash_process: true`；无 open `flash_integrity` 时隐藏该选项与确认框，保持旧载荷与旧单测零回归；重新打开对话框时重置勾选状态；
- **`tests/test_obligation_family_contract.py`**：同 PR 将 `FRONTEND_PENDING_FAMILIES` 与 `_ALLOWED_TRANSITION_PENDING` 清零为 `frozenset()`，由 G5 守卫永久锁定前端全族覆盖；
- **Vitest 反例测试**：在 `deviceReturn.test.ts`、`DeviceReturnPanel.test.tsx`、`DeviceReturnOverrideDialog.test.tsx` 补齐常驻族 vs 事件屏障族聚合、四态提示标签与 D6.5 确认门禁正反用例。

涉及文件：`frontend/src/components/device/deviceReturn.ts`、`frontend/src/components/device/deviceReturn.test.ts`、`frontend/src/components/device/DeviceReturnPanel.tsx`、`frontend/src/components/device/DeviceReturnOverrideDialog.tsx`、`frontend/src/components/device/DeviceReturnPanel.test.tsx`、`frontend/src/components/device/DeviceReturnOverrideDialog.test.tsx`、`tests/test_obligation_family_contract.py`、`docs/notes/feature/2026-12-09-b18-u4-frontend-return-alignment.md`。

## Alternatives

1. 在 `DeviceReturnOverrideDialog` 中对所有设备无条件显示 `flash_integrity` 复选框：对未刷机且无 open `flash_integrity` 欠账的设备勾选会向 `device.return_state` 写入不必要的 `flash_integrity` 条目，且与 `#4406` §3 U2/U4 按 open 欠账按需放行的语义不符；采用 `hasOpenFlashIntegrity` 按需展示并在关闭/取消选中时重置，兼顾安全性与零回归。
2. `deviceReturnAggregate` 继续遍历全部 7 族并对缺失 `flash_integrity` 默认记 `'unverified'`：会导致所有未触发过原子刷机的正常设备在前端永远显示「未验证」而非「已归还」，与后端 `device_aggregate_return_state` 语义分裂；采用 `STANDING_FAMILIES` + 仅存在时聚合 `EVENT_SCOPED_FAMILIES` 实现前后端同构。

## Verification

- `cd frontend && npm run type-check && npm run lint && npx vitest run src/components/device/deviceReturn.test.ts src/components/device/DeviceReturnPanel.test.tsx src/components/device/DeviceReturnOverrideDialog.test.tsx` → 23 passed（3 test files）
- `venv/bin/python scripts/run_pytest.py tests/test_obligation_family_contract.py -q` → 14 passed
- `venv/bin/python scripts/run_pytest.py tests/ -q --ignore=tests/test_alembic_upgrade.py --ignore=tests/test_script_seed_governance.py --ignore=tests/test_diag_readonly_role_pg.py --ignore=tests/test_seed_default_params_face_3289.py --ignore=tests/test_disarm_guard_migration_3752.py` → 2764 passed, 19 skipped
- `venv/bin/python scripts/run_gates.py check:quick` → 16 gates 全绿通过

## Revisit

- 后续若在 Phase 2 新批中开启 `remediation_enabled=True`，需核对 `remediation_flash` 提示语与受控自动重刷状态跳转（当前 `DeviceReturnPanel` 已具备 `remediation_flash` 展示映射）。
