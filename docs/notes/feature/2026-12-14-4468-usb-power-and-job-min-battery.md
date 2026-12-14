# #4468：设备 USB 供电能力（`current_max`）与 Job 运行期最低电量遥测及前端展示

Status: implemented
Class: feature

## Decision

承接 `#4468` 与 `ADR-0079` D4（通用环境遥测归属平台底座、全专项自动共享），打通「Agent 轻量采样 → 控制面心跳入库与在途 Job 谷值跟踪 → 前端多页统一预警」闭环，避免事后设备回充至 70% 掩盖长稳重负载下的低电 UVLO 断电根因：

1. **Agent 侧单次 shell 合并采样（零额外 ADB 往返）**：
   - 在 `backend/agent/device_discovery.py` 的电池探针中以单次 `adb shell` 合并读取 `/sys/class/power_supply/usb/current_max`（µA 自动折算为 mA）与 `/sys/class/power_supply/usb/type`；节点缺失、非正数或权限不足均优雅降级为 `None`；
   - 在 `backend/agent/heartbeat_thread.py` 将 `usb_current_max_ma` 与 `usb_power_type` 纳入 `_SLOW_METRIC_KEYS` 并随设备心跳上报。
2. **DB 轻量可空列与在途 Job 最低电量单调记录**：
   - 新增 Alembic 迁移 `e20261214a1b2_add_usb_power_and_job_min_battery.py`（4 个 `nullable=True` 列，PostgreSQL O(1) 纯元数据操作，零表重写）：`device.usb_current_max_ma`、`device.usb_power_type`、`job_instance.min_battery_level`、`job_instance.min_battery_at`；
   - 新增 `backend/services/job_battery_telemetry.py`：`extract_valid_battery_level` 显式过滤 `dumpsys battery` 解析失败产生的 `(battery=0, temp=0/None)` 假零哨兵值；`record_active_jobs_min_battery` 以单次 `IN` 查询批量更新 `RUNNING` 状态 `JobInstance` 的单调最低电量（即使落在硬件快照降采样窗口内也持续跟踪，不遗漏低电谷值）；
   - 在 `DeviceOut`、`DeviceListItemOut`、`DeviceMatrixItem`（含 `PlanRunJobDetailOut`）透出上述字段（严格保持 Minimap 7 字段契约不变），同步刷新 `contracts/openapi/openapi.json` 与 `frontend/src/utils/api/generated/schema.d.ts`。
3. **前端平台底座统一预警展示**：
   - 新增共享组件 `frontend/src/components/device/UsbPowerBadge.tsx`（统一阈值：`≤500mA` 标低流预警、`≤15%` 标运行期低电预警）；
   - 在设备列表 `ExpandableDeviceTable`、设备抽屉 `device/DeviceDetailDrawer`、选机工作台 `SelectedDevicesRail`、PlanRun 设备表 `DeviceOverview` 与 PlanRun 单机抽屉 `plan-run/DeviceDetailDrawer` 接入展示与低电告警条。

## Alternatives

- **备选 1（将 `usb_current_max_ma` 仅塞进 `device.extra` JSONB、不建迁移）**：放弃。`device` 已有扁平遥测列（`battery_level`、`temperature`、`wifi_rssi`），且 `job_instance` 并无通用 `extra` 列；4 个 `nullable=True` 列在 PG 中为纯元数据秒级变更，类型清晰且为后续按低流口筛选/统计留好一等列。
- **备选 2（单独再起一次 `adb shell` 读 `power_supply`）**：放弃。每多一次 ADB 子进程在大机群心跳下都会叠加延迟；合并进现有 `dumpsys battery` 单次 shell 零额外往返。

## Verification

- Agent & 后端 pytest：`scripts/run_pytest.py backend/agent/tests/test_device_discovery.py backend/agent/tests/*heartbeat*.py backend/tests/test_usb_power_and_job_min_battery.py tests/test_openapi_drift.py`（170 passed）
- Alembic 迁移单头验证：`alembic heads` → `e20261214a1b2 (head)`
- 前端 Vitest：`vitest run`（5 个测试文件 / 92 passed，含新增 `UsbPowerBadge.test.tsx` 与既有 `DeviceDetailDrawer`、`ExpandableDeviceTable`、`plan-run/DeviceDetailDrawer`、`DeviceOverview`）
- 门禁：`scripts/run_gates.py check:quick`（19 gates 全绿，含 `sync-db-ratchet`、`openapi-drift`、`proto-drift`、`eslint --max-warnings 0`、`tsc`、`knip`、`layering`、`god-files`、`gov-surface`、`ruff`、`compileall`）+ `check-internal-ip-leak` 通过 + `npm run build` 通过
- 真实浏览器验收（Playwright + 隔离 `vite preview` Chromium）：验证 `/execution/plan-runs/2188` 表格低电标与抽屉 500mA 低流 + 1% 低电 UVLO 预警条、`/devices` 列表 `500mA` 琥珀标与 `1500mA` 常规标（发现并修复了 `DevicesPage.tsx` 列表行映射漏透传问题）、`1440×900` 与 `1280×800` 均 `docOverflow === 0` 且零 `pageerror`，人工审阅两张截图确认无折行与遮挡。
- Required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）：pending，待 GitHub Actions 完成。

## Revisit

- 后续部署本变更并完成 Agent fleet 热更新后，结合 15.62/15.64 实机验证 500mA 主板直插口与 1500mA 工业 Hub 口在前端设备页与选机栏的实时标识效果；
- 如未来需要在设备列表增加「仅看低流口（≤500mA）」服务端筛选项，可直接基于 `device.usb_current_max_ma` 列加索引过滤。
