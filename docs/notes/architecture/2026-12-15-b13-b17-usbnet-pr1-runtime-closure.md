# B13/B17 PR 1：USB-Net 建网受控自动 root、结构化出口探针、归一化 DNS 默认契约与控制面确认后清账闭环

Status: implemented
Class: architecture
Date: 2026-12-15
Requirement: `B13-B17-usbnet-pr1-runtime-closure`
Related ADRs: [ADR-0066](../../adr/ADR-0066-unified-network-supply-and-usb-net.md), [ADR-0037](../../adr/ADR-0037-agent-host-privilege-boundary.md), [ADR-0051](../../adr/ADR-0051-release-unit-and-content-addressing.md), [ADR-0054](../../adr/ADR-0054-agent-control-plane-shared-contracts.md), [ADR-0059](../../adr/ADR-0059-contract-and-sop-writing-conventions.md), [ADR-0061](../../adr/ADR-0061-device-return-contract.md)

## Decision

依据 Owner 在 `#4392`（`issuecomment-7730484069`）、`#4212`（`issuecomment-7730505045`）与 PR `#4499`（`issuecomment-7730515671`）发布的联合收敛主裁决，本 PR 作为两枚串行 Draft PR 中的 **PR 1（设备侧建网 + 受控自动 root + 结构化出口探针 + 归一化默认 DNS + 控制面确认后清账闭环）**，在不修改 `backend/agent/stp_agent_priv.py` 与 `agent-go/**` 的前提下，收敛以下五项运行时与配置问题：

1. **统一 USB-Net 运行时单层锁核心（`backend/agent/usb_net_manager.py` + `setup_network@1.0.3` + `teardown_network@1.0.2`）**：
   - 将建网、受控自动 root、结构化出口核验、回滚、退网、自愈与控制面结算确认全部收敛至 `usb_net_manager.py`（`provision_usbnet_session`、`teardown_usbnet_session`、`confirm_usbnet_session_settled`、`_bringup_usbnet_locked`、`_teardown_usbnet_locked`），对外只暴露单层非重入 `device_usbnet_lock(serial)`，并在**持锁后**采集首次恢复快照（`prior_wifi_on`、`prior_root_uid`、`ro.debuggable`），消除并发退网竞态造成的陈旧快照污染；同时贯通端到端 `total_budget_seconds=70.0` 截止时间，确保 90s 子进程超时前留足自回滚余量；
   - `setup_network.py`（登记 `1.0.3`）与 `teardown_network.py`（登记 `1.0.2`）收敛为薄适配器，严格透传真实 `source`（修复手动会话在本地台账误写为 `source="job"` 的问题）、`session_id`、`generation` 与首次恢复快照；`UsbNetLedger` 持久化首次快照且禁止重入覆盖；
   - **脚本发布与 Agent 代码升级前置依赖（`#4212` 2.6）**：`setup_network@1.0.3` 依赖本 PR 新增导出 `usb_net_manager.provision_usbnet_session`，`teardown_network@1.0.2` 依赖 `teardown_usbnet_session` 新增的 4 个关键字参数（`prior_root_uid`、`root_elevated_by_session`、`script_name`、`script_version`）；部署时**必须先热更新目标主机 Agent 代码至包含 PR 1 的版本，再发布并激活 `setup_network@1.0.3` 与 `teardown_network@1.0.2`**（旧版 Agent 提前加载将触发 `ImportError`/`TypeError`）。
2. **受控自动 root 准备与条件恢复（ADR-0066 v2.2 D4.2）**：
   - 仅限已过 MTK 平台检查且 `ro.debuggable == "1"` 的设备；已 `id -u == 0` 时幂等跳过；非 debuggable 固件在写本地台账与调用 `adb root` 之前直接 fail-closed 拒绝；
   - 在获取单层设备互斥锁并持久化 `PROVISIONING` 台账（含 `provisioner_pid` 与 `prior_root_uid`）之后，才按有界时间/尝试预算执行 `adb root`，随后等待 ADB 重连、复核重连设备串号（`adb get-serialno`）与物理 `usb_devpath` 身份，并以真实 `id -u == 0` 回读作为唯一成功判据（不将 `adb root` 返回码 `0` 或 `ro.debuggable=1` 单独视作已 root）；
   - 仅当 `root_elevated_by_session == True`、`prior_root_uid` 非 `"0"` 且同串号无其他活跃会话依赖时，在退网与回滚路径条件执行 `adb unroot` 并回读非 root 状态。
3. **结构化真实出口探针与无 `getent`/`curl` 固件兼容（ADR-0066 v2.2 D4.3）**：
   - `_verify_usb0_real_egress` 显式分层输出 `interface`、`assigned_ip`、`gateway`、`default_network`、`dns`、`egress` 与 `error_stage`；
   - DNS 与出口探针先通过 `command -v` 判定 `getent` 与 `curl` 是否存在，避免缺失命令的 stderr 掩盖真实 `ping`/`nc` 错误；
   - 缺失 `curl` 时：对 `http://` 目标通过 `toybox nc`（短保活 stdin 防提前 EOF）发送真实 HTTP GET 并校验 `2xx/3xx` 状态行，保留实际退出码与 stderr，未读到有效 `2xx/3xx` 状态行时直接失败（**严禁回退 `toybox nc -4 -z` 放行 `ACTIVE`**）；仅对 `https://` 无 `curl` 目标使用 `toybox nc -4 -z` 并诚实记录 `egress.method="toybox_nc_tcp"`、`tcp_ok=True`、`http_ok=None`，绝不把纯 TCP 连通标记为 HTTP 成功。
4. **严格遵守 ADR-0066 D5.2 的「控制面确认后清账」双路径闭环与非阻塞心跳卸载**：
   - 失败回滚与退网永不单方面删除本地 `usbnet-sessions.json` 记录，而是将行维持在 `RELEASING` 并原子落盘 `local_teardown_confirmed` 与 `local_teardown_evidence`；
   - **非阻塞心跳调度**：`UsbNetRuntimeCoordinator.handle_heartbeat_response` 将所有耗时的 revoke、manual release、本地台账对账与自愈（含 20s 预算的 `ensure_usbnet_device_root` 与 HTTP 重试）按 `serial` 去重卸载至有界后台守护线程池（默认 `max_workers=4`），心跳主线程零 ADB / `stp-agent-priv` / HTTP 阻塞；
   - **快路径**：控制面（`backend/services/device_usbnet_bulk.py`）在事务提交会话 `status="RELEASED"` 之后，通过 `call_agent_control(host_id, "usbnet_settlement_confirm", ...)` 尽力下发已结算的 `(session_id, generation, serial)`，Agent 仅对匹配代次且 `local_teardown_confirmed=True` 的 `RELEASING` 行执行清账；
   - **可重放兜底路径（严格 fail-closed）**：`backend/services/network_return.py::report_manual_network_release_sync` 在保持活跃 `job` 会话 `400 NOT_MANUAL_SESSION` 保护的前提下，对已处于 `RELEASED` 的同主机同代次会话（含手动与历史误标 `source="job"` 行）返回幂等 `200 {"status": "RELEASED", "idempotent": True}`；Agent 严格要求收到明确 JSON 载荷且 `resp.get("status") == "RELEASED"` 才移出本地 `RELEASING` 行（HTTP 200 非 JSON 响应一律 fail-closed 保留重试）；`UsbNetRuntimeCoordinator._reconcile_local_ledger_entries` 自动收口：① 崩溃 `PROVISIONING`（死 PID 或超时）；② 快路径确认丢失或 Agent 重启后的已确认 `RELEASING` 行；③ 无新字段历史 `RELEASING` 行（先做只读双侧回读，已为 `sys.usb.state == "adb"` 且宿主无该会话绑定时绝不触发 `svc usb setFunctions`，并在 `prior_wifi_on == "1"` 且 `wifi_on == "0"` 时补恢复 WiFi；有更新活跃会话共存时绝不重置 USB 或误删新会话）。
5. **归一化上游 DNS 默认契约（`backend/agent/contracts/usb_net.py`）**：
   - 新增纯 stdlib 共享契约模块 `backend/agent/contracts/usb_net.py`（纳入 `tests/test_agent_import_boundary.py`），冻结默认直连出口配置（`br-stpusb-dir`、`10.200.0.0/22`、`["223.5.5.5", "223.6.6.6"]`）；
   - `backend/services/host_capabilities.py`、`tools/ansible/group_vars/linux_hosts.yml`、`tools/ansible/playbooks/converge_host_capabilities.yml` 与 `tools/ansible/playbooks/update_agent.yml` 全部收敛至该单一默认契约，消除 `114.114.114.114` 漂移。
6. **并发 PR `#4500` 影响面核验**：
   - 已核验开放 Draft PR `#4500`（`feat/v2-s2-u4b-go-agent-priv`，`headRefOid=3cdfa61bb04057cf02b1ff031f127b87055e0a38`）变更面仅限 `agent-go/**` 与其架构 Note；本 PR 未修改 `backend/agent/stp_agent_priv.py` 或 `agent-go/**`，未变更任何 `usbnet-*` 子命令、退出码或状态文件格式，对 `#4500` 的接口与安全夹具零影响。

## Alternatives

- **在回滚干净时由 `setup_network` 直接删除本地 `usbnet-sessions.json` 行**：放弃。该做法违背 ADR-0066 D5.2「不得在控制面收口前移出受控表」原则，一旦回滚完成但控制面未收到结果（RPC 超时或断网），本地台账将失去恢复锚点；改为保留 `RELEASING` + `local_teardown_confirmed`，由控制面快路径确认与心跳幂等对账共同完成清账。
- **把宿主机重复启用 / 停用 / 回滚（`host_capabilities.py`、`host_maintenance.py`、`converge_host_capabilities.yml` 的网桥设施与设备占用语义分离）合并入本 PR**：放弃。按 Owner 主裁决拆为串行 PR 2，保证本 PR 聚焦设备运行时、自动 root、出口探针与结算闭环，评审面与验证矩阵清晰。
- **使用 `call_agent_rpc` 推送 `usbnet_settlement_confirm`**：放弃。`usbnet_settlement_confirm` 是尽力通知（丢包有心跳对账兜底），复用既有单向控制通道 `call_agent_control` 语义更匹配且保持 `bulk_usb_net` RPC 调用模型不变。

## Verification

- Agent 与仓级契约测试（cgroup 内存硬顶 runner，`env -i` 隔离环境）：
  - `scripts/run_pytest.py -q backend/agent/tests/test_b13_usbnet_runtime_closure.py backend/agent/tests/test_b13_u4_usb_net.py backend/agent/tests/test_b13_s2_control_and_engine.py backend/agent/tests/test_control_handler_736.py backend/agent/tests/test_device_return*.py tests/test_agent_import_boundary.py tests/test_api_response_shape_contract.py` → **131 passed**（含第 1 轮复核返修新增 6 项回归：非阻塞心跳线程与按串号去重、真实 `/bin/sh` + 无 `curl` 对 TCP 黑洞/HTTP 204/HTTP 503 实测、HTTP 200 非 JSON 响应 fail-closed 保留 `RELEASING`、并发退网持锁快照竞态、历史只读路径 WiFi 补恢复与脚本依赖声明守卫）。
- 控制面 + Agent 端到端集成测试（独立 testcontainers PostgreSQL，`TESTING=1`，未触碰生产库）：
  - `scripts/run_pytest.py -q backend/tests/services/test_b13_b17_usbnet_runtime_closure.py backend/tests/services/test_b13_s1_usbnet_decouple.py backend/tests/services/test_b13_s2_bulk_usbnet.py backend/tests/services/test_b13_u1_network_supply.py backend/tests/services/test_b13_u2_network_return.py backend/tests/services/test_b17_u2_host_capabilities.py` → **41 passed**。
- 静态门禁与治理核验：
  - `tools/dev/check_script_packages.py`（56 族等价）与 `tools/dev/check_tool_manifest.py --base origin/main`（63 族 / 348 条目 append-only）→ **PASS**；
  - `tools/dev/check_governance_surface.py --base origin/main`（S1–S15、S5x）、`tools/dev/check-internal-ip-leak.py`（4801 文件零泄露）、`tools/dev/export_openapi.py --check`（266 路径 / 524 Schemas 零漂移）→ **PASS**；
  - `ruff`、`compileall`、`layering`（5 kept / 0 broken）、`orphan-models`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`transitions`、`proto-drift`、`sync-db-ratchet`、`alembic-immutability`、`invariant-diff` → **全部 PASS**；
  - `ansible-playbook --syntax-check -i tools/ansible/inventory/hosts.ini.example tools/ansible/playbooks/converge_host_capabilities.yml tools/ansible/playbooks/update_agent.yml` → **PASS**；
  - 前端 `eslint`/`tsc`/`knip`/`openapi-typescript`（本 PR 未改动前端文件，工作树无独立 `frontend/node_modules`，待远端 required CI `lint`/`pr-typecheck` 覆核）。

## Revisit

- **上线顺序约束（强制）**：PR 1 合并后部署时，必须先将目标主机 Agent 代码热更新至包含 PR 1 的版本，再经控制面发布并激活 `setup_network@1.0.3` 与 `teardown_network@1.0.2`，防止旧版 Agent 加载新脚本包触发 `ImportError`/`TypeError`；
- PR 1 独立复核并合入后，按 Owner 主裁决串行开展 **PR 2**（宿主机重复启用 / 重收敛 / 停用 / 回滚，区分空网桥基础设施与设备活跃占用并在停用/重配前执行非 `--force` `stp-agent-priv usbnet-teardown`）；
- PR 1 与 PR 2 均合入并部署至控制面与试点 Agent host 后，在不手工删改生产 `.84` 既有历史 `RELEASING` 记录与空网桥的前提下，执行联合真机闭环验收 A1–A7（含目标 MTK Android 15 固件实测 `toybox nc` 读取 `HTTP/1.1 204` 状态行）后再统一关闭 `#4212` 与 `#4392`。
