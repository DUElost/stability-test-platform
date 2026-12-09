# B13 S2: `/devices` 批量开关 USB 供网与 Agent 复用保留执行保护

Status: implemented
Class: feature

- **关联单**：Refs #4212（前置：PR #4328 / B13-S1）

## Decision

1. **批量控制面 RPC（`POST /api/v1/devices/bulk-usb-net`）**：
   - 新增 `backend/services/device_usbnet_bulk.py`、`BulkUsbNetIn/Out`（`schemas/device.py`，已同步登记 `tests/test_api_response_shape_contract.py`）与 `routes/devices.py` `/bulk-usb-net`（沿用 500 台写上限 `usb_net` 与 `require_admin` 管理员边界——与同页 `bulk_skip_oobe` 保持一致；`bulk_usb_net` 已登记至 `audit_log_cleanup.py`）。
   - `action="enable"` 复用 S1 `reserve_manual_usbnet_session_sync` / `finalize_manual_usbnet_enable_sync`（无池、无 TTL、无维护租约），按 `host_id` 分组并发调用 Agent 白名单 `bulk_usb_net` RPC，返回逐台 `enabled` / `already_enabled` / `in_use` / `skipped` / `pending_cleanup` / `failed`。当 RPC 超时、结果缺失或双侧回滚未确认（`rollback_clean != True`）时，会话维持 `RELEASING` 并返回 `pending_cleanup`（不得误落 `RELEASED`），交由心跳 `pending_manual_network_releases` 与 ADR-0061 归还链路异步清偿。
   - `action="disable"` 复用 `request_manual_network_release_sync(..., require_idle_device=True)` 与 `report_manual_network_release_sync`：任务占用返 `in_use`，主机离线或单台拔线未过双端回读返 `pending_cleanup`（并写 ADR-0061 归还欠账待重连自动清理），确认还原纯 ADB 返 `disabled`。
2. **Agent 白名单与复用保护（`control_handler.py` / `pipeline_engine.py` / `setup_network@1.0.2`）**：
   - `setup_network.py`（发版登记 `setup_network@1.0.2`）校验 `_rollback_usbnet` 双侧回读（`sys.usb.state == "adb"` 与 `usbnet-detach`）并上报 `rollback_clean`；`control_handler.py` 抽取共享白名单脚本包解析与 env 构造器，新增 `bulk_usb_net` 命令并在 `enable` 失败或超时时通过 `teardown_usbnet_session` 做兜底双侧回滚校验。
   - `pipeline_engine.py` 通过 claimed `network_session["reused_manual"]`（当 `source == "manual"` 且 `resource_type == "usb_net"`）由 `_maybe_preserve_manual_usbnet` 在兼容计划中跳过重复建网与 `teardown_network` 拆网，不写 `usb_net` 足迹（`reused_manual`），确保兼容计划结束后保留手动连接。
3. **`/devices` 前端直控与差异化状态展示**：
   - `DeviceBulkActionBar.tsx`（`canUsbNet={isAdmin}`，与同页批量脚本写入操作同级）新增「开启 USB 供网」与「关闭 USB 供网」直接按钮；`DevicesPage.tsx` 原地展示逐台状态/IP/错误结果条。
   - `device_inventory_query.py` 与 `ExpandableDeviceTable.tsx` / `DeviceDetailDrawer.tsx` 批量投影 `active_network_type/status/source`，用专属 USB 图标与「USB 供网 / 待清理」区分于 Wi-Fi 连接。

## Alternatives

- 在独立 `/network-supply` 弹窗重建整套手动选机逻辑：已由 `#4212` Owner 裁定否决，直接复用 `/devices` 筛选与 `selection-preview`。

## Verification

- `backend/tests/services/test_b13_s2_bulk_usbnet.py`
- `backend/agent/tests/test_b13_s2_control_and_engine.py`
- `frontend/src/utils/api/timeouts.test.ts`、`DeviceBulkActionBar.test.tsx`、`DevicesPage.test.tsx`
- 后端 lint/gates 与前端 `lint`、`type-check`、`vitest`。

## Revisit

- 待 S1 (#4328) 与 S2 合入后，由 S3 完成 `/plans/...` 计划配置页去池化展示同步、旧手动弹窗收口及 `ADR-0066` v2.1 文档更新。
