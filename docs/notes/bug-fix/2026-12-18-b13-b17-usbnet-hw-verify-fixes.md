# B13/B17 USB 反向供网首轮真机验收暴露的三处运行时缺陷收敛（PR 3）

Status: implemented
Class: bug-fix

关联批次载体：#4392（B17 主机能力生命周期）、#4212（B13 USB 供网运行时闭环）。
前置 PR：#4501（PR 1 运行时与确认闭环）、#4511（PR 2 主机设施/占用分离与受控回退）。

## Decision

在两台授权 MTK 测试靶机（2 台与 3 台 `V552AA`/`MLD-LX3`）执行首轮 A1–A7 真机验证时，暴露出三处单元测试未覆盖的真实运行时缺陷，本 PR 做最小根因修复并补齐双向契约与负向回归测试：

1. **修复 `usbnet_host_probe.py` iptables 链后缀与 `stp_agent_priv.py` 失配（阻断 A7 禁用/回退）**
   - 根因：[`backend/agent/stp_agent_priv.py`](../../../backend/agent/stp_agent_priv.py) 实际创建的链后缀常量为 `USBNET_EGRESS_CHAIN_SUFFIX = {"direct": "DIRECT", "vpn": "VPN"}`（`STP_USBNET_{IN,FWD,NAT}_DIRECT`），而 PR 2 新增的 [`backend/services/usbnet_host_probe.py`](../../../backend/services/usbnet_host_probe.py) 将 `"direct"` 误写为 `"DIR"`。非 root 探测因跳过 iptables 扫描未暴露，但 Ansible `become: true`（root）执行 `precheck` 时在所有曾建过桥的主机上均误报 `unauthorized_iptables:unknown:DIRECT`（`exit=2`）。
   - 修复：将 `_EGRESS_CHAIN_SUFFIX["direct"]` 对齐为 `"DIRECT"`；在 [`backend/tests/services/test_b17_u2_host_capabilities.py`](../../../backend/tests/services/test_b17_u2_host_capabilities.py) 新增跨模块契约测试 `test_usbnet_host_probe_matches_stp_agent_priv_constants_and_chain_names`，直接对拍 `stp_agent_priv.USBNET_EGRESS_BRIDGE_NAME`、`USBNET_EGRESS_CHAIN_SUFFIX` 与 `_usbnet_chain_names()`，并将测试夹具替换为真实链名，同时保留 `STP_USBNET_IN_DIR` 负向拒绝用例。

2. **修复 `init` 归还前检误拆复用/保活中的手动 `usb_net` 会话及向 `_return_check` 误注入新会话（阻断 A4a）**
   - 根因：`pipeline_engine._maybe_preserve_manual_usbnet` 虽跳过 `setup_network`/`teardown_network`，但 `init` 前的 [`backend/agent/device_return.py`](../../../backend/agent/device_return.py) `run_init_checks` 无条件对 `usb_net` 执行 `teardown_network(mode=probe/disarm)`，把兼容 Plan（`reused_manual=True`）及无网络步骤离线 Plan 正在保活的 `ACTIVE` 手动会话误判为遗留足迹并拆毁；此外 [`backend/agent/pipeline_engine.py`](../../../backend/agent/pipeline_engine.py) 在 `_run_script_action` 中未排除 `step["_return_check"]`，若新 job 自建 `source="job"` 会话遇到上一次残留足迹，`init_check` 会携带新 job 的 `STP_NETWORK_SESSION` 调用 `usbnet-detach` 提前撤销新会话自身。
   - 修复：
     - `device_return.run_init_checks` 新增 `_should_preserve_manual_usbnet_on_init_check`，仅在（a）控制面显式下发 `network_session(source="manual", resource_type="usb_net", reused_manual=True)`，或（b）非刷机、非网络步骤 Plan（`network_session is None` 且启用的生命周期步骤不含刷机/网络脚本）且本机 `UsbNetLedger` 存在且仅存 `ACTIVE` + `auto_heal_enabled=True` 的 `source="manual"` 记录时，跳过 `usb_net` 的 init 归还检查（写 `COMPLETED` trace `{"skipped": true, "reason": "preserve_manual_usb_net", ...}`，不调 `report_init_return_check`）；刷机 Plan、job 自建会话及非 ACTIVE/非 manual 残留仍一律执行 `probe`/`disarm`。
     - `pipeline_engine._run_script_action` 仅在 `not bool(step.get("_return_check"))` 时注入 `STP_NETWORK_SESSION`，且 `_execute_lifecycle()` 展平 `init`、`patrol.steps`（兼容 dict/list）与 `teardown` 维护 `_current_lifecycle_steps` 并在 `finally` 清理。
     - [`backend/agent/job_runner.py`](../../../backend/agent/job_runner.py) 终态本地台账清理显式排除 `source == "manual"`，并对带 `generation` 的 `source == "job"` 会话改用 `confirm_usbnet_session_settled` 按 `(session_id, generation)` 校验清账。

3. **修复 `teardown_usbnet_device_side` 异步 USB 重枚举竞态（消除偶发 `pending_cleanup`）**
   - 根因：[`backend/agent/usb_net_manager.py`](../../../backend/agent/usb_net_manager.py) 中 `svc usb setFunctions` 异步拆除 RNDIS 复合设备，紧跟的首次 `adb get-state` 会在旧传输断开前立即返回 `"device"`，导致随后的 `svc wifi enable` / `getprop sys.usb.state` 踩到重枚举断连瞬态失败，迫使关闭流程退回 `pending_cleanup`。
   - 修复：`teardown_usbnet_device_side` 在总 `timeout` 预算内轮询 `getprop sys.usb.state` 直到沉降至 `"adb"`（中途断连时重新 `_wait_for_adb_device`）；若设备在耗尽预算后仍失联（`unknown`）则直接跳过无意义的阻塞 WiFi 恢复并返回 `ok=False`；沉降为 `"adb"` 后在独立保底预算内执行带 3 次有界重试的 `svc wifi enable`，卡在 `rndis,adb` 或 WiFi 恢复耗尽重试仍严格 fail-closed 返回 `ok=False`。

## Alternatives

- **方案 B（仅在 `device_return.py` 检查 `reused_manual=True`，不管无网络步骤 Plan）**：无法覆盖已有契约 `test_b13_s1_usbnet_decouple.py` 中「无网络步骤 Plan（如 Monkey/Sleep）在 `ACTIVE` 手动供网设备上运行并保留手动供网」的场景（该场景 `claim` 返回 `network_session=None`），仍会在真机 init 阶段拆毁用户手动供网。
- **方案 C（在 `host_capabilities.py` 关闭 `ANSIBLE_NO_LOG` 以展示预检输出）**：`ANSIBLE_NO_LOG=true` 为全仓防凭据泄漏统一约束（与 `agent_installer.py`、`flash_prereqs.py` 一致），不得为日志可读性削弱凭据保护，故保持不动。

## Verification

- 隔离测试套件：`tests/test_agent_clock_stub_guard_3202.py`、`test_b17_u2_host_capabilities.py`、`test_b13_s2_control_and_engine.py`、`test_b13_usbnet_runtime_closure.py`、`test_b13_u4_usb_net.py`、`test_return_init_u4_3729.py`、`test_device_return_u1_3726.py`、`tests/test_agent_import_boundary.py` 全绿；
- 负向变异核验：临时回退 `_EGRESS_CHAIN_SUFFIX["direct"] = "DIR"`、移除 `_should_preserve_manual_usbnet_on_init_check` 跳过 / `enabled=False` 过滤 / `_return_check` 隔离 / `_execute_lifecycle` 步骤收集与 `patrol.steps` 展平 / `job_runner` 手动排除与 `generation` 校验、移除 `teardown_usbnet_device_side` 重枚举轮询与失联跳过 WiFi 后，对应新增用例均精准变红；
- 仓库门禁：`check:quick` 与 `check-internal-ip-leak.py` 全绿；不改脚本包文件与 `tool_manifest.json`（无需新脚本版本或迁移）。

## Revisit

- 本 PR 合入、控制面更新且授权靶机热更新后，复验闭环 A7（禁用 → 禁用态拒开 → 受控回退 → 再次开通）、A4a（手动供网复用与无网络 Plan 保活）、A2（完整 20/20 轮连续启停）及 A5a/A6b，并汇总双机 A3 24h 压测结果；
- 待全机群 Agent 均升至含 PR 1 + PR 3 版本后，再评估将 `backend/agent/contracts/device_return.py` 中 `usb_net` 欠账清偿 `disarm_min_version` 从 `1.0.0` 升级至 `1.0.2`（使离线欠账清偿路径同步获得条件 `adb unroot`）。
