# teardown_network 多会话 disarm 与 session_id=None 全量 detach（#4604）

Status: implemented
Class: bug-fix

交付形态：Draft PR（必须独立复核，ready 由 Owner 裁定）

日期：2026-12-24　基线：`origin/main@aeb8a442d`　批次：#4611 T1-6 / 追踪单 #4604

## Decision

1. **按 ADR-0051 演进发布单元，不原地改 `1.0.2`**
   - `tool_manifest.json` 仅做两处变更：把已发布的 `teardown_network@1.0.2` 单向翻成 `retired: true`，并追加新登记 `teardown_network@1.0.3`（`package_sha256=6e1d735f2eb3863bae13aa88f99f59fe91ccfe2a09e633ae59042bcff22969a5`，3 文件 / 6356 bytes）。`1.0.0` / `1.0.1` / `1.0.2` 的 `package_sha256`、`artifact`、`script`、`python` 字段均未改，也未改任何已有版本的 `default_params`。
   - 族树 `backend/agent/scripts/teardown_network/teardown_network.py` 的 `_SCRIPT_VERSION` 升为 `1.0.3`，docstring 同步声明 `teardown_network@1.0.3` 的 Agent 代码前置依赖与多会话 disarm 行为。

2. **`teardown_network@1.0.3` `_run_disarm` 覆盖同 serial 全部会话**
   - 目标集合仍由 `STP_NETWORK_SESSION`、`STP_STEP_PARAMS["usbnet_sessions"]` 与 `UsbNetLedger.get_by_serial()` 合并；primary 选择改为优先最新 `ACTIVE`（无 `ACTIVE` 时 `PROVISIONING`，再退到显式 `STP_NETWORK_SESSION` 或最新账本行），不再按 `sort_keys=True` 落盘后的第一条旧 `RELEASING` 行；primary 缺失的 `usb_devpath` / `prior_wifi_on` / `prior_root_uid` / `root_elevated_by_session` 从同 serial 其余目标合并，使旧会话抬升 root、新 `ACTIVE` 会话未记录抬升时仍能在全清后触发条件 `adb unroot`。
   - 调用 primary teardown 前先 `ledger.mark_releasing(serial=serial)`，把同 serial 全部账本会话置 `RELEASING` 且 `auto_heal_enabled=False`：既让 `_maybe_restore_unroot_locked()` 的 `other_active_session_on_serial` 守卫不再误跳过 `adb unroot`，也让心跳自愈协程在拆网中途没有可复活的 `ACTIVE + auto_heal_enabled=True` 候选。
   - 其余全部目标逐一在 `device_usbnet_lock` 内 `usbnet-detach`，并把各自账本行更新为 `RELEASING` + `auto_heal_enabled=False` + `local_teardown_confirmed`/`local_teardown_evidence`（`success` 仅在 detach 成功、设备 `adb` 且 primary 双端清场为真时为 `True`，证据满足 `probe_result_policy`）；任一额外 detach 失败时整体 `disarm_result=failed`，并把 primary 的 `local_teardown_confirmed` 降为 `False`，避免残留会话被误报已清。

3. **`teardown_usbnet_session(serial=..., session_id=None)` 遍历全部 tracked 绑定**
   - `backend/agent/usb_net_manager.py::teardown_usbnet_session`：`session_id=None` 时先快照 `mark_releasing` 前的 `ACTIVE` 状态，选最新 `ACTIVE` 会话为 primary（无则最新会话），并在全部 `RELEASING` 账本行间合并 `prior_wifi_on` / `prior_root_uid` / `root_elevated_by_session`；在单次 `device_usbnet_lock` 内完成 primary 的 `_teardown_usbnet_locked`（设备侧复位、条件 `adb unroot`、primary detach），随后遍历剩余每个 tracked `(session_id, generation)` 执行 `usbnet-detach` 并同步其账本 `RELEASING` / `auto_heal_enabled=False` / `local_teardown_confirmed` 与证据；任一额外绑定失败时聚合 `success=False` 且回退 primary 的本地确认。`_teardown_usbnet_locked` 与 `teardown_usbnet_session` 的默认 `script_version` 同步升为 `1.0.3`。
   - 不扩面改动 #4604 §2 的 P3 项（`adb unroot` settle 轮询、`getent ahosts` 内层超时/`_ensure_device_usb0_name` 重试、`next_heal_not_before` monotonic 持久化），保留为后续观察。

4. **回归用例**
   - 新增 `backend/agent/tests/test_4604_teardown_multi_session_disarm.py`：复刻 #4604 的账本 `100 (RELEASING, 已确认)` + `101 (ACTIVE, auto_heal_enabled=True)` 反例，断言 `_run_disarm("DEV1", {}, {})` 后 `101` 为 `RELEASING + auto_heal_enabled=False + local_teardown_confirmed=True`、两个会话的 `usbnet-detach` 均发生、全清后执行 `adb unroot`、心跳 `_run_bounded_self_heal` 无复活候选；另覆盖 `session_id=None` 全量 detach 与额外 detach 失败时的聚合失败与降级。
   - 更新 `backend/agent/tests/test_b13_usbnet_runtime_closure.py` 的 docstring 守卫断言至 `teardown_network@1.0.3`。

## Alternatives

- 仅把 `tracked_rows` 排在 `sess` / `param_sessions` 前或只改 primary 选择：不解决 `101` 仍为 `ACTIVE + auto_heal_enabled=True` 导致心跳复活 RNDIS，也不让 `_maybe_restore_unroot_locked()` 的 `has_other_active_for_serial` 守卫放行 `adb unroot`；必须先全量落账 `RELEASING` 再走 primary teardown。
- 让 `_run_disarm` 只调用 `teardown_usbnet_session(session_id=None)` 而不改脚本侧 extras：对仅存在于 `STP_STEP_PARAMS["usbnet_sessions"]`、不在本机账本的目标覆盖不到，且无法逐目标落账本地确认；两端都修才能同时覆盖脚本目标与直接 manager 调用。
- 原地修改 `teardown_network@1.0.2` 或复用旧条目：违反 ADR-0051 发布单元不可变与 append-only 门禁，历史 PlanRun 重放也会漂移。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/test_4604_teardown_multi_session_disarm.py backend/agent/tests/test_b13_u4_usb_net.py backend/agent/tests/test_b13_usbnet_runtime_closure.py backend/agent/tests/test_b13_s2_control_and_engine.py -q`：43 passed。
- `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/ -q`：4047 passed, 2 skipped, 1 failed（`test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`，文件相对 `origin/main` 无改动，属本机环境预存失败，与本次改动无关）。
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_agent_test_import_ratchet.py tests/test_agent_import_boundary.py tests/test_pipeline_template_script_pins_2865.py -q`：21 passed。
- `./scripts/project_python.sh tools/dev/check_script_packages.py`：57 个族树与 `tool_manifest.json` 最新登记等价。
- `./scripts/project_python.sh tools/dev/check_tool_manifest.py --base origin/main`：`tool_manifest` 绿（65 族 / 357 版本条目，相对 `origin/main` append-only）。
- `./scripts/project_python.sh scripts/run_gates.py check:quick`：`schema-at-head` WARN（DATABASE_URL 未配置）、`env-inventory` / `ruff` / `eslint` / `tsc` 通过；`knip` 因共享 `frontend/node_modules` 缺失 `openapi-typescript`（package.json/package-lock 有声明）停在环境依赖，未跑后续门禁。按 `check:quick` 顺序补跑其余门禁：`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet` 均通过；`openapi-drift` 因同一缺失 `openapi-typescript` 未通过。

## Revisit

- 合入后按 `script-version-lifecycle` 与 `script-versioning.md` 执行控制面收尾：先热更新目标主机 Agent 代码（包含本次 `usb_net_manager.teardown_usbnet_session` 修复），再 `--publish` 站点包、`POST /api/v1/scripts/scan`、把仍引用 `1.0.2` 的 `plan_step` 重指到 `1.0.3` 并核对 `--pending-activation` / `--plan-step-drift`；`1.0.2` 的 `retired: true` 在仍被 `plan_step` 引用时会被 scan 报 `retire_blocked`，重指后重扫生效。
- 若后续安排 B17 USB-Net 放量，优先在单机验证多会话（旧 `RELEASING` + 新 `ACTIVE`）现场下 `_run_disarm` 的 `adb unroot` 与心跳无复活，再关闭 #4604。
