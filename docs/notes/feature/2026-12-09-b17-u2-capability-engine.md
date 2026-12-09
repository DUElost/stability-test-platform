# B17-U2 统一主机能力注册表、双轨道收敛引擎与策略/回退 API

Status: proposed
Class: feature

## Decision

按 [ADR-0071](../../adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md) v1.0 与 `#4392` **v1.2** B17-U2 规划实施统一主机能力注册表、双轨道收敛引擎与策略/回退接口（`/hosts` 前端能力矩阵与旧按钮收编留待 B17-U3 交付）：

- **共享契约与只读运行探针**：新建 `backend/agent/contracts/flash_prereqs.py` 与 `backend/agent/flash_preflight.py`，与 `tools/ansible/group_vars/linux_hosts.yml` 及 `tools/ansible/playbooks/converge_host_capabilities.yml` 共用同一 V5/V6/Unisoc/VBUS 系统包列表与三类 udev 规则契约（严禁修改 `backend/agent/scripts/flash_preflight/` 已发布脚本树，ADR-0051），并由 `tests/test_flash_provisioning_prereqs_2133.py` 锁定对称性；`backend/agent/contracts/capabilities.py` 新增 `FLASH = "flash"` 与 `capabilities_for_host`，保持 `AGENT_CAPABILITIES` 静态基线不变；`backend/agent/heartbeat_bindings.py` 通过 `usb_net_manager.collect_host_capability_heartbeat_fields` 将 `usb_net` 与 `flash` 轻量只读探针接入心跳周期；`backend/agent/settings.py` 对 `STP_USB_NET_ENABLED` 增加空串/非法值容错校验（fail-closed 为 `False`）。
- **受保护环境变量与控制面公钥源**：将 `STP_USB_NET_ENABLED` 加入 `backend/services/agent_env_sync.py::PROTECTED_ENV_KEYS`，保证常规热更新不覆盖逐主机开关；`backend/services/host_capabilities.py` 从控制面 `STP_USBNET_GRANT_SIGNING_KEY` 派生 Ed25519 SPKI PEM 验签公钥下发，私钥永不离开控制面且拒绝客户端传入公钥覆盖。
- **能力注册表、双轨道引擎与统一 RunConsole 委托**：`backend/services/host_capabilities.py` 注册 `usb_net` 与 `flash`，对 `host_capability_policy` 缺行统一等价按 `target_state="unconfigured"` 处理并在首次策略写或显式收敛时 upsert；`POST /api/v1/hosts/{id}/hot-update` 冻结响应字段（`ok` / `converged` / `code_status` / `capability_status` / `capability_console_run_id` / `capability_room` / `capability_outcomes`），对无配置/已就绪主机走零窗口 `no-op`（`converged=True`），对缺管理凭据（`MISSING_MANAGEMENT_CREDS`）返回 HTTP 200 + `converged=False` + `ok=True`，对需收敛主机在 `host_upgrade_gate` 内完成代码部署并无缝移交同一 `holder` 给 `RunConsole`（复用 `wrap_runconsole_with_upgrade_gate`）。`backend/services/flash_prereqs.py` 与 `flash-prereqs/{ensure,status}` 兼容路由委托同一 `RunConsole` 能力引擎与维护窗口生命周期；`backend/api/routes/heartbeat.py` 在心跳同事务回写策略确认态（`pending_verify` → `ready`/`disabled_by_policy`、禁用冲突标 `conflict`、缺行不预插行），同时保持 `host_inventory_query.py` 纯只读零 DML。
- **策略 CRUD、只读残余三分支核验与受控回退**：在 `backend/api/routes/hosts.py` 与 `backend/api/schemas/host.py` 新增 `GET /capabilities`、`PUT /capabilities/{cap_id}/policy`、`POST /capabilities/converge`（支持 `dry_run` 与 `OFFLINE`+SSH 可达主机，缺管理凭据返 `400`/`501` `MISSING_MANAGEMENT_CREDS`）、`GET /capabilities/status` 与 `POST /capabilities/{cap_id}/rollback`，同步在 `frontend/src/utils/api/types.ts` 为 `Host` 补齐 `agent_capabilities`、`capabilities`（`HostCapabilitySummary`）并在 `tests/test_api_response_shape_contract.py` 按规登记 `HostCapabilitiesMatrixOut` / `HostCapabilityStatusOut`（待 B17-U3 接入前端消费时转入 `_MODEL_PAIRS`），同时在 `backend/scheduler/audit_log_cleanup.py` 与 `backend/tests/test_audit_action_retention_guard_3017.py` 登记 `host_capability_converge`、`host_capability_converge_request`、`update_host_capability_policy` 与 `_persist_capability_run_outcome::audit_action`。禁用收敛与回退前执行三分支只读核验（`idle` / `residual_detected` / `probe_failed`，探测失败 fail-closed 不当空闲），回退前按 `host_updater.required_priv_wrapper_capabilities()` 阻断低版本 `stp-agent-priv` 降级（`409 WRAPPER_DOWNGRADE_BLOCKED`），Ansible `converge_host_capabilities.yml` 与 `update_agent.yml` 不卸载共享系统包（`dnsmasq-base`/`iptables`/flash 包/udev 规则）并仅在实际配置变更时重启 Agent。

## Alternatives

- 将 `flash` 直接写入 `AGENT_CAPABILITIES` 静态常量：会破坏 `#4044` 构建能力词表基线与运行期主机实态断言语义，改为通过 `flash_preflight.py` 运行期探针动态上报 `FLASH`。
- 让 `hot-update` 先调用 `hold_upgrade_gate_lease` 释锁后再为 `RunConsole` 重新拿锁：会在代码重启与能力收敛之间留出无锁窗口；改为在需串联 `RunConsole` 时直接移交同一 `holder` 并由 `wrap_runconsole_with_upgrade_gate` 统一续期释放。
- 在 `flash-prereqs/ensure` 无策略行主机上强行插入 `pending_verify` 策略行：会导致无 SSH 凭据的存量兼容测试或未纳管主机在复调时触发 `host_maintenance` 孤儿核验阻塞；兼容委托路由仅更新既有行并保留审计回放，首次策略 upsert 统一由 `PUT .../policy` 与显式 `POST /capabilities/converge` 承担。

## Verification

- 契约守卫与受影响后端/API 全量回归：`unset TEST_DATABASE_URL && .venv/bin/python scripts/run_pytest.py tests/test_api_response_shape_contract.py tests/test_frontend_api_types_sync.py tests/test_source_scan_anchor_ratchet.py backend/tests/test_audit_action_retention_guard_3017.py tests/test_flash_provisioning_prereqs_2133.py tests/test_ansible_digest_contract.py tests/test_update_agent_playbook.py backend/tests/services/test_b17_u2_host_capabilities.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/api/test_hosts.py backend/tests/api/test_flash_prereqs_api.py backend/tests/api/test_hot_update_noop_gate_1907.py backend/tests/api/test_host_retirement_schemas_1800.py -q`：**164 passed in 212.23s**（0 failed, 0 skipped；含前后端 `HostOut`/`Host` 类型对拍、`_MODEL_UNREGISTERED` 登记、源扫描锚点棘轮、`#3017` 审计保留守卫、以及隔离 PG 下策略 CRUD、无配置 `no-op`、`MISSING_MANAGEMENT_CREDS`、残留内核三分支、受控回退及阻断低版 wrapper 降级、`heartbeat.py` 回写、双轨道 `RunConsole` 维护窗口移交与 `flash_prereqs` 委托回归）。
- Agent 能力与契约测试：`unset TEST_DATABASE_URL && .venv/bin/python scripts/run_pytest.py backend/agent/tests/test_b17_u2_agent_capabilities.py backend/agent/tests/test_capabilities_4044.py backend/agent/tests/test_b13_u4_usb_net.py backend/agent/tests/test_b12_u5_critical_section_4206.py backend/agent/tests/test_finishing_guard_u1_4206.py backend/agent/tests/test_socketio_client_transport.py tests/test_agent_test_import_ratchet.py tests/test_removed_env_keys.py -q`：**72 passed**（见首次实现验证记录；本次 CI 修复未改动 `backend/agent/` 下源码）。
- 门禁：`unset DATABASE_URL && .venv/bin/python scripts/run_gates.py check:quick`：**16 gates 全部通过**（`schema-at-head` 因未配置 `DATABASE_URL` 按常规跳过）。

## Revisit

- B17-U3 将在 `host_inventory_query.py` 与 `/hosts` 前端承接能力矩阵展示、抽屉策略编辑与回退交互，并收编旧「刷机前置」按钮；`batch_hot_update.py` 也将按 U3 切片接入 `RunConsole` 终态等待与汇总退出码。
