# Agent Note：设备页批量快捷设备关机（`bulk-shutdown`）

Status: implemented
Class: feature

## Decision

在 `/devices` 批量「更多操作」菜单中紧跟「快捷跳过OOBE」下方增加「快捷设备关机」（admin-only），并在与「设备静音 / 取消静音」之间加入菜单分隔线；控制面 `POST /api/v1/devices/bulk-shutdown` 经 `bulk_shutdown_devices` 按 `host_id` 分组并发调用 Agent 白名单 control `shutdown_devices`，在 Agent 侧并发执行 `adb -s <serial> shell setprop sys.powerctl shutdown`。行为对齐 `bulk-skip-oobe`：无归属主机、主机离线或设备处于 `BUSY` 状态时计入 `skipped`（保护在跑测试设备不被误关机），Agent 未连、RPC 超时或 `adb` 退出非 0 计入 `failed`。

## Alternatives

1. **新建脚本包 `device_shutdown`（仿照 `device_silence`）**：命令固定为单条 `adb shell setprop sys.powerctl shutdown`，无多步配方与参数演进需求，也不在 Plan 中作为编排步骤复用；直接走 Agent control 白名单（同 `set_device_swipe_trail` 形态）可免去包发布、scan 启用与版本同步的前置环节。
2. **使用 `adb reboot -p`**：按需求使用 `adb shell setprop sys.powerctl shutdown`，触发更快。
3. **允许对 `BUSY` 设备关机**：在跑测试的设备被误关机将直接中断任务并导致设备离线，故沿用 `bulk-skip-oobe` 口径显式跳过 `BUSY` 设备。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/test_control_handler_736.py backend/tests/api/test_devices_bulk_shutdown.py tests/test_api_response_shape_contract.py -q`
- `npm --prefix frontend run test -- --run src/components/device/DeviceBulkActionBar.test.tsx src/pages/devices/DevicesPage.test.tsx src/utils/api/timeouts.test.ts`
- `npm --prefix frontend run type-check`
- `./scripts/project_python.sh scripts/run_gates.py check:quick`

## Revisit

- 当前需 Agent 热更新包含 `shutdown_devices` 处理分支后方可在对应主机生效；若后续需要按机型追加关机前处理或复用为 Plan 步骤，再迁移为脚本库版本包（ADR-0051）。
