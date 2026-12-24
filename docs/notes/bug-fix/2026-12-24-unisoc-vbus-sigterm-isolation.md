# 展锐 VBUS 刷机 SIGTERM 即时断电隔离与 host 隔离标记（Refs #4659）

Status: implemented
Class: bug-fix

## Decision

为 `flash_firmware_unisoc_bsl_vbus` 新版本 `1.0.1` 补齐 SIGTERM/SIGINT/SIGHUP 清理路径，并把隔离结果做成主机可见、控制面可阻断、操作者可恢复的状态；`1.0.1` 合入（#4661）后按复核意见以 `1.0.2` 补强（见第 7 条）。旧 `1.0.0` 与已发布包保持不可变。

1. **仅在必要阶段隔离**：`run()` 安装终止信号处理器，首个信号转 `_TerminationSignal` 展开既有 `finally`；`run_spd_dump_vbus` 在发出 `usb-power on` 前置 `power_on_issued`，仅当 `power_on_issued` 且 `critical_active`（临界区刷机阶段，主机锁内）时，信号处理才先由 `run_spd_dump_vbus` 的 `finally` 终止并回收 `spd_dump_vbus`，随后执行 `usb-power off` 隔离。进入刷机前、核验完成并释放主机锁后收到信号不改动电源。
2. **隔离标记与心跳暴露**：新增契约模块 `backend/agent/contracts/usb_power_isolation.py`，在 Agent 安装目录下 `usb-power-isolated/<serial>.json` 原子写标记（`schema=1`，含 `serial`/`slot`/`job_id`/`time`/`reason`/`power_off_ok`）。隔离前先写标记占位，断电后再回填结果；正常上电后失败与 SIGTERM 共用同一路径。Agent 心跳读取标记到 `capacity.usb_power_isolated`（仅存在标记时上报）。
3. **非 VBUS 预检阻断**：`plan_dispatcher_sync.assert_usb_power_isolation_gate` 在 preview 与 prepare 入口检查目标设备的 host 标记；VBUS 刷机计划放行，非 VBUS 计划抛出 `PlanDispatchError`，detail 为 `{"code": "usb_power_isolated", "devices": [...]}` 并带 slot/job_id/time/reason，避免默默失败。
4. **不盲目自动上电与自然恢复**：后续 VBUS 刷机会执行 `usb-power off` → `usb-power on` 覆盖隔离态，并在刷后 `version_prop`/build type/incremental/root 核验成功后清除该 serial 标记。操作者按运行手册 §4.1 / skill 的隔离标记恢复流程显式恢复；wrapper 实际参数为 `--expect-slot`（不是 `--require-slot`）。
5. **终止宽限与治理约束**：`pipeline_engine` 为 `flash_firmware_unisoc_bsl_vbus` 提供 8s SIGTERM 宽限，并修复 cancel 路径按脚本名而非路径判宽限；ADR-0080 v1.1 明确 AI Agent/Harness 执行 force abort、Agent 停机等进程树终止路径前必须取得 Owner 授权，普通 abort 不受影响。
6. **测试**：脚本侧覆盖临界区内 SIGTERM（真实子进程被回收先于隔离断电、标记字段正确）、临界区前 SIGTERM（不动电源、不写标记、释放锁）、成功后 SIGTERM（不再断电、清除旧标记、临界区退出一次），以及失败标记与成功清除；共享契约、心跳 wiring、控制面 gate 与 grace 测试同步补齐。
7. **复核补强（1.0.2，#4661 复核意见）**：在 `run_spd_dump_vbus` 的异常 `finally` 中、回收子进程前先写占位隔离标记，收紧 `_terminate_and_reap` 等待为 1s + 2s（总上界 3s，给 8s 引擎宽限留出断电余量）；`main()` 捕获 `_TerminationSignal` 时按实际结果区分「未改电源 / 已隔离 / 隔离失败」并在 metrics 带 `isolated` 与 `isolation_marker`；`read_markers()` 要求文件名与 `doc["serial"]` 一致，忽略备份副本；新增上电前 0.5s 窗口 SIGTERM、`cancel()`/`_set_active_process()` 8s 宽限集成、主输出文案与标记文件名一致性测试。

## Alternatives

- **仅在信号处理器里直接 `usb-power off`**：弃。默认终止不展开 `finally`，`spd_dump_vbus` 子进程可能残留并抢占端口；先回收子进程再断电才能保证端口状态与隔离一致。
- **对所有失败/信号都自动重新上电或仅写日志**：弃。半刷设备上电可能进入未知状态；仅写日志会让非 VBUS 计划默默跑到半刷设备上。标记 + 预检阻断 + 显式恢复更安全。
- **把隔离状态只放控制面数据库**：弃。SIGTERM/Agent 停机时可能来不及写业务库；host 本机原子标记经心跳上报，控制面无需新表即可消费。

## Verification

- 结合测试（`.env.test` 隔离库 + main venv 的 `scripts/run_pytest.py`）：`backend/agent/tests/test_flash_firmware_unisoc_bsl_vbus.py`、`test_usb_power_presence_3918.py`、`test_device_flash_scripts.py`、`test_flash_lane_contract.py`、`test_agent_settings_heartbeat.py`、`test_b12_u5_critical_section_4206.py`、`test_device_return_u1_3726.py`、`backend/tests/services/test_vbus_flash_admission_3892.py`、`backend/tests/api/test_vbus_usb_presence_3918.py`、`backend/tests/api/test_pipeline_templates_stages.py`、`backend/tests/services/test_atomic_group_gate_u9_4206.py`、`tests/test_pipeline_template_script_pins_2865.py`、`tests/test_agent_import_boundary.py` → **287 passed, 2 skipped**。
- 新增脚本用例（`test_sigterm_during_critical_flash_reaps_child_then_isolates_and_marks` / `test_sigterm_before_critical_section_does_not_touch_power_or_marker` / `test_sigterm_in_pre_on_window_reaps_child_without_power_or_marker` / `test_sigterm_after_successful_verification_does_not_isolate_and_clears_marker` / `test_failure_after_power_on_writes_marker_and_success_clears_it` / `test_main_reports_accurate_signal_isolation_message`）、`test_pipeline_cancel_uses_script_name_grace_for_unisoc_vbus` 与 `test_isolation_marker_requires_filename_serial_consistency` 均通过；临界区用例用真实子进程验证 `usb-power off` 时子进程已回收，上电前窗口用例验证不触碰电源。
- `python3 tools/dev/check_script_packages.py --register flash_firmware_unisoc_bsl_vbus 1.0.2` → `sha=e96d2f56dd2c`（2 文件 / 22465 bytes）；`check_script_packages.py` → 57 个族树等价；`check_tool_manifest.py --base origin/main` → 绿（65 族 / 357 版本条目，append-only）；`gov-surface`（`--base origin/main`）与 `inner-imports` 通过。
- 本地门禁（1.0.1 合入前 PR 运行）：`scripts/run_gates.py check:quick` 的 `schema-at-head` WARN（未配 `DATABASE_URL`）、`env-inventory`、`ruff`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet` 全部通过；`eslint` 与 `tsc` 复用主检出 node_modules 通过；`knip` 与 `openapi-drift` 因该 node_modules 缺 `openapi-typescript` 未得到全绿（worktree 无独立前端依赖，本次未改动前端）。
- 已完成（2026-12-24）：`--publish` 将 `flash_firmware_unisoc_bsl_vbus@1.0.2` 写入站点包源（同时按 `--publish-restored` 补 `1.0.1` 包）；`POST /api/v1/scripts/scan` 返回 `conflicts=[]`、该族无 `package_missing`，脚本列表 1.0.2 `is_active=true`；本 PR 已将 `flash_unisoc_bsl_vbus.json` 模板 pin 追平 1.0.2 并移除 `EXCEPTIONS` 临时例外。
- pending：required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）；主机预热按 `script-presence` 复核对齐。

## Revisit

- 全速入口 gadget 打开竞态（`failed to open full-speed entry gadget`）不在本单范围；根治方案见 issue #4660（已按 Owner 核查意见修订为方案 v2，待源码持久化与 11 host `HAS_HOTPLUG`/udev 前置核查后实施），待新工具版本发布后更新脚本 `requires_tools` 并复核。
- 隔离标记当前按 serial 保存在 Agent 安装目录；若未来同一 host 支持多槽位并发但同一设备跨 host 迁移，需要复核标记清理与心跳归属语义。
- 非 VBUS 预检阻断目前覆盖 preview 与 prepare 入口；已有 QUEUED 的旧 PlanRun 在准入泵复核或 `power_off_ok=False` 时仍缺终检 gate（#4661 复核非阻塞项），后续按样本补 `complete_plan_run_dispatch` / 认领侧复检。
- `power_on_issued` 在 `usb-power on` 调用前/调用中置位；wrapper 因 `--expect-slot` 拒绝（`slot_refused`）时仍会写标记并再执行 `usb-power off`，属保守 fail-safe，不误切他口。
