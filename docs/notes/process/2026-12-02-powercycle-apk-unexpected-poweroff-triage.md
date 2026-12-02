# 沉淀 APK 开关机专项设备冷关机失联排查与预防手册

Status: implemented
Class: process

## Decision

新增运维排障手册 `docs/operations/powercycle-apk-unexpected-poweroff-triage.md`，并在 `docs/operations/README.md` §2 建立索引条目，系统沉淀 APK 驱动开关机专项（`powercycle.json` + `AutoTestTool`）出现设备冷关机失联与人工开机不续跑的现象分型、五层机理拆解（重启掉电与 `ro.vendor.usb.kpoc_adb=0`、`powercycle_check` 旧版无离线熔断、缺少 `sync_device_time`、`powercycle_disarm` 离线欠账与 `verified_device_classes` 白名单缺口引发的 `executed_unverified`、`PowerCycleActivity.onCreate()` 无条件发送 `POWER_CYCLE_START`）、只读取证与集中放行 SOP、模板加固要求，以及 `powercycle.json` 与 `powercycle_adb.json` 的并存选型边界。

## Alternatives

1. 仅并入 `powercycle-chain-disarm-runbook.md`：后者聚焦 `MAINTENANCE` 租约的平台侧清偿核验与 `return-override` 放行，不包含冷关机 vs 开机动画死锁分型、`AutoTestTool` 状态机行为、设备侧只读取证命令及 Plan 编排硬化要求，混写会膨胀单篇聚焦边界，因此改为独立手册并与之互链。
2. 仅保留在 `incident-*` 复盘文档中：本次涉及 `AutoTestTool` 通用机制、现网跨脚本版本演进与模板选型规范，后续同类型机型均会命中，按 ADR-0059 写作约定以标准运维手册形式沉淀可复用的排查与前置硬化步骤，优于单次事故快照。

## Verification

- 按 `docs/development/writing-conventions.md`（ADR-0059）§5 逐项核对术语限定语、规则强度词（零禁用词）与 SOP 步骤结构；
- 在工作树内执行 `tools/dev/check-internal-ip-leak.py`、`tools/dev/check_governance_surface.py --base origin/main`、`tools/dev/check_payload_root_clean.py`、`ruff check backend/ tools/ scripts/ tests/`、`scripts/run_pytest.py tests/test_alert_count_claims_are_live.py tests/test_internal_ip_leak_allowlist.py`。

## Revisit

- 待 `MLD_NX2`、`MLD_NX3` 完成 `powercycle_disarm` 实机停止语义验证并增补入 `backend/agent/contracts/device_return.py` 的 `ONBOARDED["power-cycle"]["verified_device_classes"]` 后，同步更新手册第 2.4、3 与 5.3 节对应白名单列表说明。
