# Issue #4254 Part 1：powercycle_disarm@1.0.12 在未传 apk_flavor 时上线后自动识别 R30/STP 变体

Status: implemented
Class: bug-fix
Refs: #4254

## Decision

针对 Issue #4254（`init_return_check` / `ReturnDebtConsumer` 通过 `registered_step` 仅传 `params={"mode": mode}` 而不传 `apk_flavor`，导致 `powercycle_disarm@1.0.11` 的 `resolve_apk_flavor` 恒回落 `"stp"`，无法对 UNISOC R30 设备走 `RebootService` / `restart_preference.xml` 解除路径），在不触碰未获真机复测凭证的 `ONBOARDED["power-cycle"]` 版本/可信组合门禁前提下，完成第一步可自证闭环改造并登记 **`powercycle_disarm@1.0.12`**：

1. **上线后只读探测 `apk_flavor`（`backend/agent/scripts/powercycle_disarm/_lib.py` + `powercycle_disarm.py`）**：
   - 新增 `parse_apk_flavor(cfg)`：若参数 `apk_flavor` 或环境变量 `STP_POWER_CYCLE_APK_FLAVOR` 显式指定 `"stp"` / `"r30"` 则直接使用（零额外 ADB 调用），非法值立即报错，未传或 `"auto"` 时标记为 `"auto"`。
   - 新增 `detect_apk_flavor(dumpsys_fn=...)`：通过只读 `dumpsys package com.tinno.autotesttool`（non-root shell 可读）检查是否声明 `RebootService` 且不含 STP `PowerCycleService`；命中则判 `"r30"`，探测异常或未命中保守回落 `"stp"`。
   - 探测时机严格置于上线与开机就绪校验之后（`disarm` 在 `_wait_device_online` 返回 `True` 之后、`probe` 在 `device_online()` 且 `sys.boot_completed == "1"` 之后），避免设备处于重启离线窗口时 `dumpsys` 失败误落 `"stp"`。
2. **保持 B6-U4 冻结 `1.0.8` 契约与既有可信组合零退化**：
   - 同步更新 `backend/agent/tests/return_frozen_3729.py` 的 `_DISARM_1010_TO_109_HUNKS`，确保仍能精确还原并验签 `powercycle_disarm@1.0.8`（`package_sha256=98cc16f8...`）。
   - 未擅自改动 `ONBOARDED["power-cycle"]["disarm_min_version"]` 或 `verified_device_classes`（遵守 ADR-0061 / #3989 真机取证契约；`MLD_LX2` 现有登记依赖 `1.0.8` 真机凭证且当前无可测在线 `MLD_LX2` 样本）。
3. **版本登记**：
   - 运行 `check_script_packages.py --register powercycle_disarm 1.0.12`，在 `tool_manifest.json` 追加登记 `1.0.12`（只增不改）。

## Alternatives

- **直接将 `ONBOARDED["power-cycle"]["disarm_min_version"]` 改为 `"1.0.12"` 并写入未经本版本实测的 `UNISOC` `verified_device_classes` 条目**：违背 ADR-0061 / #3989 真机实测可信度约束，且会让已认证但当前无在线实机样本的 `MTK MLD_LX2` 因版本/包哈希不匹配而退回 `executed_unverified`，否决。
- **在 `backend/agent/device_return.py` 中硬编码型号/平台猜测并向 `registered_step` 传 `apk_flavor`**：容易把机型别名与实际安装的 APK 变体写偏（如工程机混刷包），不如直接由设备端 `dumpsys package com.tinno.autotesttool` 只读判别服务类名精确且无额外传参耦合。

## Verification

- 使用 `scripts/run_pytest.py` 运行 `backend/agent/tests/*powercycle*.py`、`test_disarm_u8_3752.py`、`test_return_debts_u4_3729.py`、`test_return_init_u4_3729.py`、`tests/test_agent_clock_stub_guard_3202.py`，并运行 `check_script_packages.py`、`check_tool_manifest.py --base origin/main` 与 `scripts/run_gates.py check:quick`。

## Revisit

- 本 PR 合入后按 `script-version-lifecycle` 完成站点 `--publish` 与 `POST /api/v1/scripts/scan`；
- 在具备可用实机测试窗口时，按 ADR-0061 / `#3723` §3.6.8 对 `powercycle_disarm@1.0.12` 在 `UNISOC`（`MLY_LX2`、`MLY_LX3`、`P532AA`）与 `MTK`（`MLD_LX2`、`MLD_LX3`）完成真机取证，并评估升级 `ONBOARDED["power-cycle"]["disarm_min_version"]`（或按平台/型号分派最低可信版本）以彻底放开 #4254 欠账自动清偿与解除 `#4197` 模板钉扎豁免。
