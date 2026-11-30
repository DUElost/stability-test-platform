# B13-U4 Agent USB-Net 运行期、脚本与退网集成（#4212 / ADR-0066）

Status: implemented
Class: feature

交付形态：Draft PR（待独立复核，ready 由 Owner 裁定）

日期：2026-11-30　基线：`origin/main@0e54342e2`　批次：#4212 B13-U4 / ADR-0066

## Decision

### 1. 宿主 Opt-In 与动态能力上报边界

- 新增 `backend/agent/settings.py::UsbNetSettings`（`get_usb_net_settings()` 并接入 `reset_agent_settings_caches()`），默认 `STP_USB_NET_ENABLED=false`。
- `backend/agent/contracts/capabilities.py` 新增 `USB_NET = "usb_net"` 与 `capabilities_with_usb_net(bool)`：保持静态 `AGENT_CAPABILITIES` 不变（兼容 #4044 既定基线），仅当 `STP_USB_NET_ENABLED=true` 且 `stp-agent-priv usbnet-status` 返回 0 时才在心跳 `capabilities` 与 Socket.IO auth 中附带 `"usb_net"`；关断或非零退出一律不上报 `"usb_net"`。
- `heartbeat.py` / `heartbeat_thread.py` / `heartbeat_bindings.py` / `socketio_client.py` 附带 `usbnet_max_devices` 与 `usbnet_min_allowed_iat_by_egress`，Agent 与脚本复用 `is_egress_in_cooldown()`，在 `now <= min_allowed_iat` 冷却窗内推迟 attach/自愈并回传等待时长。

### 2. 账本先行、每设备互斥锁与运行期自愈协同

- 新增 `backend/agent/usb_net_manager.py`：
  - `UsbNetLedger` 以 `fcntl.flock` + 临时文件 `fsync` + `os.replace` 原子维护本机受控 `usb_net` 会话状态（默认跟随 `STP_USB_NET_LEDGER_PATH` / `STP_AGENT_STATE_DB` 同目录）；`device_usbnet_lock(serial)` 组合进程内线程互斥锁与跨进程文件 `flock` 串行化 `setup_network`、`teardown_network`、自愈、`ReturnDebtConsumer` 与手动退网回调。
  - `UsbNetRuntimeCoordinator` 处理心跳下发的 `pending_usbnet_revokes`（调 `stp-agent-priv usbnet-revoke` → 成功后清账本并上报 `/api/v1/agent/network-sessions/{id}/revoke-ack`）、`pending_manual_network_releases`（`wifi` 回滚快照 / `usb_net` 双端退网 → `/release-report`），以及断流检测后的有界自愈（`grant-renew` 遇 503 `UsbnetCooldownError` 顺延不计连续失败、遇 409/410 `UsbnetSessionRejectedError` 立即停用自愈并本地退网、连续失败按 `STP_USB_NET_HEAL_MAX_FAILURES` 与指数退避停机退网）。
- `pipeline_engine.py` / `pipeline_runner.py` / `job_runner.py` 在执行 `setup_network` / `teardown_network` 时将认领响应中的 `network_session` 经 `STP_NETWORK_SESSION` 注入子进程（及 `STP_DEVICE_ID` / `STP_HOST_ID` / `STP_API_URL`），并在 `/complete` 确认 `disarm_results["usb_net"]["result"] == "confirmed"` 后移除本机账本残留。

### 3. `setup_network@1.0.0`、`teardown_network@1.0.0` 与退网契约

- 新增发布脚本族 `backend/agent/scripts/setup_network/` 与 `backend/agent/scripts/teardown_network/`（均在 `tool_manifest.json` 注册 `1.0.0`）：
  - `setup_network@1.0.0`：保留 WiFi 连接与 `wifi_snapshot` 逻辑；对 `resource_type="usb_net"` 执行 MTK fail-closed 检查（非 MTK 提示切换 `wifi` 池，落实 #4212 §2 Q3）、宿主能力与冷却前置校验、root 与 `EthernetTracker` 就绪检查；**先**向 `UsbNetLedger` 写入 `PROVISIONING` (`recovery_required=True`) 义务，再切 `svc usb setFunctions rndis`、挂载 `usbnet_attach --grant`、`rndis0 -> usb0` 与禁 WiFi，最后校验 DNS 与仅绑定 `usb0` 的真实出网；任一阶段失败立即回滚宿主机/设备侧并保持账本为 `RELEASING`（绝不在未核验前伪造 active 或清账本）。
  - `teardown_network@1.0.0`：`mode="probe"` 只读双端验证（`sys.usb.state == "adb"` 且宿主机 `usbnet-status` 无活动绑定）；`mode="disarm"` 对受控 `usb_net` 先停自愈并记 `RELEASING` 再加锁切回纯 `adb`、恢复 `prior_wifi_on`、`usbnet-detach`、`min_allowed_iat` 与双端回读输出 `disarm_results["usb_net"]`，对 `wifi` 且 `disconnect_on_teardown=true` 按快照回滚 WiFi。
- `backend/agent/contracts/device_return.py` 将 `ONBOARDED["usb_net"]["init_check_enabled"]` 翻为 `True`；`backend/agent/device_return.py::run_init_checks` 在宿主未开启 `stp_usb_net_enabled` 且本机账本无对应记录时跳过 `PackageUnavailable`、`ReturnDebtConsumer` 在消费 `usb_net` 欠账时先对 `usbnet_sessions` 标 `RELEASING` 再传 `session_id` / `generation` 执行 `teardown_network(mode="disarm")` 并提交 `N+1` fencing token，仅在控制面确认消账后移除账本条目。

### 4. VBUS D3.11 下电前清网预检（`flash_firmware@1.4.6`）

- `backend/agent/scripts/flash_firmware/flash_firmware.py` 新增 `_vbus_check_usbnet_clear` 并注册 `flash_firmware@1.4.6`（顺延于 B12-U6 `1.4.5` 之后；`usbnet_unverified` 同步登记至 `backend/schemas/param_docs/flash_firmware.json` `min_inclusive="1.4.6"`）。在 `vbus_cycle` 主机锁内、`_vbus_adb_power_off` / `_usb_power off` 前检查 `usbnet-status` 零残余绑定，以及 ADB `device` 态无 `rndis`/`ncm` 残留（仅在发现残留时才 reset 到 `adb` 并回读确认）；存在不可控残留或宿主机绑定未清空时 fail-closed 阻断下电。

## Alternatives

- 曾评估在测试阶段保留 `backend/schemas/param_docs/setup_network.json` 与 `teardown_network.json`，但 B5-U5 测试套件 `test_first_batch_is_exactly_the_ten_families` 明确锁死首批 10 族边界（不擅自扩族），故未在 `param_docs` 扩增新族文件，仅对既有首批族 `flash_firmware` 增补 `1.4.5` 读取键 `usbnet_unverified` 的条目。
- `setup_network.py` / `teardown_network.py` 同时支持 `from backend.agent.*`、`from agent.*` 与同目录直接导入三种顺序，优先复用 `backend.agent.*` 模块实例，避免开发/单测进程内因 `PYTHONPATH` 同时命中 `backend/` 与根目录而产生双份 Settings 缓存实例。

## Verification

- 目标回归与新增单元/契约集：`backend/agent/tests/test_b13_u4_usb_net.py`、`test_onboarded_gpu_b7_u1_3810.py`、`test_pipeline_engine_process_group.py`、`backend/tests/services/test_b13_u2_network_return.py`、`backend/tests/services/test_param_docs_content.py`、`tests/test_agent_env_selfsufficiency.py`、`tests/test_adr0033_d0_d2_gates.py` 合计 `208 passed, 1 skipped`（跳过项为既有 `test_aee_prepare_is_a_no_param_family` 内部 skip）。
- 环境变量清单自检与检查：`tools/dev/env_inventory.py --self-test` 与 `--check` 通过（`316 个读取名`）。
- 脚本包等价与 manifest 只增不改校验：`tools/dev/check_script_packages.py`（`55 个族树`等价）与 `tools/dev/check_tool_manifest.py --base origin/main`（`60 族 / 325 版本条目`）通过；`tools/dev/check-internal-ip-leak.py --check`、`compileall`、`ruff` 通过（worktree 无 `frontend/node_modules`，未改动 `frontend/`；`check:quick` 中 `eslint` 因未装前端依赖跳过）。

## Revisit

- 本单元 `flash_firmware` 版本顺延为 `1.4.6`（`1.4.5` 归属 `B12-U6` / PR #4269）；若 `B12-U6` 先于本 PR 合入，本分支需基于更新后的 `main` rebase 并保留两者的修改。
- 本单元按 `#4212 §3.2` 以 Draft PR 提交，需经独立复核与实机/联调验证后由 Owner 决定 flip ready 与合并。
