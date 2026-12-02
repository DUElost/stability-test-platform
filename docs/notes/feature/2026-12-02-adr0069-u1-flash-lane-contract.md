# Agent Note: ADR-0069 U1 — 刷机通道共享契约谓词与最小后继范围（#4276）

Status: implemented
Class: feature

## Decision

1. 在 `backend/agent/contracts/vbus_flash.py` 新增主机刷机通道核心动作集 `FLASH_LANE_ACTIONS`（覆盖 `script:flash_firmware`、`script:flash_firmware_unisoc`、`script:flash_firmware_unisoc_bsl`）、刷后最小后继动作集 `FLASH_LANE_POST_ACTIONS`（`script:oobe_skip`、`script:ensure_root`、`script:check_device`）及共用谓词 `is_flash_lane_step` / `is_flash_lane_init` / `is_flash_lane_lifecycle` / `is_flash_lane_pipeline`（扫描 `lifecycle.init` 中全部已启用步骤），供后续控制面 U2（`agent_claim.py` / `recycler.py`）与 Agent U3（`PipelineEngine`）单源复用。
2. 新增 `flash_lane_permit_hold_span(init)`，返回从首个已启用核心刷机步骤起、连续覆盖其后已启用最小后继集步骤的闭区间 `(start_idx, end_idx)`；中间 `enabled=False` 跳过步不中断连续性，遇首个非后继已启用步骤即截止（如展锐模板前置的 `check_device` 不纳入，`flash` 后继的 `monkey_setup` 不纳入）。
3. 严格保持既有 `is_vbus_flash_init` / `is_vbus_flash_lifecycle` 不变（仅限 `trigger_mode == "vbus_cycle"`），不改动运行时调度与派发路径。

## Alternatives

- **新建独立模块 `flash_lane.py` 而不是复用 `vbus_flash.py`**：两者同属刷机契约域且需并行对比展示 `is_vbus_flash_*` 与 `is_flash_lane_*` 的严格边界（ADR-0069 D2.1 vs D2.2），放在 `vbus_flash.py` 内可避免控制面多处导入路径分裂。
- **使用前缀扫描跳过特定 preflight**：无法覆盖 `flash_unisoc.json`（`flash_preflight_unisoc -> check_device -> flash_firmware_unisoc`）与 `flash_unisoc_bsl.json`（`check_device -> flash_firmware_unisoc_bsl`），改采全 `init` 扫描已启用步骤更简洁且零模板遗漏。

## Verification

- `PYTHONPATH="$PWD" /home/debian13/stability-test-platform/.venv/bin/python -m pytest backend/agent/tests/test_flash_lane_contract.py backend/agent/tests/test_vbus_init_check_order_3892.py backend/agent/tests/test_b12_u5_critical_section_4206.py tests/test_agent_import_boundary.py -v`：`96 passed`（含 `test_contracts_package_imports_only_stdlib_registered_third_party_and_itself` 与 `enabled=False` 边界双态用例）
- `/home/debian13/stability-test-platform/scripts/project_python.sh scripts/run_gates.py check:quick`：`16 gates` 全绿
- `/home/debian13/stability-test-platform/scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`：通过（4573 个文件无真实内网主机地址）

## Revisit

- 本单元为纯契约与单测底座，不改变现网运行行为；需待 U2（控制面通道配额与 `#3976` 回收器）及 U3（Agent 连续持 permit）落地后整体激活生效。
