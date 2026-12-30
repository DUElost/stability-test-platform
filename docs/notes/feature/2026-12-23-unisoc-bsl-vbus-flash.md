# Agent Note: 展锐 BSL VBUS 切电刷机独立分支（`flash_firmware_unisoc_bsl_vbus@1.0.0` / `spd_dump_vbus@20261223`）

Status: implemented
Class: feature

## Decision

新增展锐无 ADB 的 VBUS 切电刷机链路，按 Owner 2026-12-23 决策作为现有 spd_dump/BSL 脚本族的**独立分支**产品化，既有 `flash_firmware_unisoc_bsl` 与 `adb reboot autoloader` 路径保持不动：

1. **工具族**：新增 `kind=tool` 族 `spd_dump_vbus@20261223`（入口二进制 `spd_dump_vbus`，`STP_SPD_DUMP_VBUS_DIR`）。基于既有 `spd_dump`（20261118 `--usb-port` 源码）新增 `--vbus-entry`：
   - 等待指定槽位口上的 full-speed `1782:4d00` 入口 gadget；
   - 发送 control `0x21/34/0x601` + 10×`0x7e`，校验 `0x00d4` 应答；发送 10 字节 `7e 00 00 00 00 00 00 fe 02 7e`，校验 `0x0081` + `SPRD4:AutoD`；
   - 等待 high-speed（480Mbps）重枚举并轮询 `BSL_CMD_CONNECT` 直到 `BSL_REP_ACK (0x0080)`；若设备已处于 high-speed 则跳过入口握手；
   - 之后设置 `skip_checkbaud`，再走既有 FDL1/FDL2、写分区与 `reset` 流程。工具启动后在未上电时等待入口 gadget，脚本负责在工具就绪后 `usb-power on`。
2. **脚本族**：新增 `flash_firmware_unisoc_bsl_vbus@1.0.0`：
   - 要求 `trigger_mode="vbus_cycle"`；离线设备无法读 ADB，固件必须显式选择（`firmware_dir` 或 `family` + `version`/`model`，`model` 同时校验 manifest.models）；
   - 使用 `/etc/stp-agent/usb-power-slots.json` 槽位与 `stp-agent-priv usb-power --expect-slot`；拒绝 ADB 可见设备（引导走原 BSL 分支）和槽位口上的非 `1782:4d00` 在线 USB 设备；
   - 取 `/tmp/stp-flash-firmware.lock` 与 ADR-0065 临界区 `enter` 后，按 `off → settle → 启动 spd_dump_vbus --vbus-entry → on` 执行；上电后任何失败尝试 `off` 隔离；
   - 复用 L1 `ensure_firmware(profile="unisoc_bsl")` 封包缓存与 `images/bsl/super_trimmed.img` 约束；刷后等待 ADB `sys.boot_completed=1`，回读 `version_prop` / build type / incremental / root 核验。
3. **模板**：新增 `backend/schemas/pipeline_templates/flash_unisoc_bsl_vbus.json`（显示名「展锐 BSL VBUS 切电刷机」），`init` 为 `flash_firmware_unisoc_bsl_vbus`（`trigger_mode=vbus_cycle`、family/model P532AA 种子）→ `oobe_skip@1.1.4` → `check_device@1.0.2`；不设刷前 ADB 检查，刷后执行既有 `oobe_skip` / `check_device`。
4. **平台契约**：`backend/agent/contracts/vbus_flash.py` 将新动作纳入 `is_vbus_flash_init`、`FLASH_LANE_ACTIONS`、`is_deferred_flash_step` 与 `deferred_flash_init_prefix_len`（支持 `[flash_vbus, oobe_skip]` 重置前缀）；`plan_dispatcher_core.FLASH_SCRIPT_NAMES` 与 `script_tags` 登记新脚本族。离线设备准入沿用 ADR-0063 D4。
5. **槽位**：15.93 已按当前 sysfs 重新采集三台设备串号并通过 `ensure_usb_power_slots.yml` 更新 `/etc/stp-agent/usb-power-slots.json`：`1-10.1:4=JS2649****8891`、`1-10.3:4=JS2649****8946`、`1-10.4:2=JS2649****8948`。
6. **决策记录**：`docs/adr/ADR-0080-unisoc-bsl-vbus-flash-branch.md`。

## Alternatives

- **在 `flash_firmware_unisoc_bsl` 上加 `trigger_mode`**：Owner 否决——会改动生产已跑通的 BSL 脚本与 `spd_dump`，新增入口握手/去 ADB 化/切电隔离与旧路径互相影响；单立脚本族与工具族（类比 `flashtool` / `flashtool_v6`）。
- **复用 MTK `flash_firmware` vbus 实现**：工具协议不同（BROM `-p` 回显 vs 展锐 PC-tool 入口握手 + high-speed BSL），弃。
- **按键/短接下载脚硬件方案**：真机确认入口握手可免按键，硬件方案仅留作异常救砖兜底。

## Verification

- 真机（15.93，三台 P532AA，Hub 上行改黑色 USB 2.0，槽位 `1-10.1:4` / `1-10.3:4` / `1-10.4:2`），目标 `P532AA_EVT_16.0_DailyBuild_userdebug_202612210001`：
  - 全自动链路：`uhubctl off/on` → full-speed 入口 → `0x00d4` → `0x0081 SPRD4:AutoD` → high-speed 重枚举 → `BSL_CONNECT acknowledged` → FDL1/FDL2 → 24 分区别份 + `super_trimmed.img`（2,399,141,888 bytes）→ `reset` → ADB 回读 `ro.custom.build.version=P532AA_EVT_16.0_DailyBuild_userdebug_202612210001`、`ro.build.type=userdebug`、`incremental=231`，三台均启动到 Android（adb 序列号 `JS2649****8891` / `JS2649****8946` / `JS2649****8948`）。
  - 第二台首轮因 high-speed 重枚举后立即 CONNECT 超时失败，加入 control + CONNECT 就绪轮询后重试成功；第三台全自动一次通过。
  - 新 C 工具 `spd_dump_vbus --vbus-entry` 已在设备 `1-10.1:4` 上从 adb 关机状态完成整包刷写验证（C 入口握手日志 `step1 ack` / `SPRD4:AutoD` / `high-speed re-enumerated` / `BSL_CONNECT acknowledged` 后 FDL 写包成功）。
- 单测：`backend/agent/tests/test_flash_firmware_unisoc_bsl_vbus.py`（12 passed）；`test_flash_lane_contract.py`、`test_vbus_flash_admission_3892.py`、`test_atomic_group_gate_u9_4206.py`、`test_pipeline_templates_stages.py`、`test_pipeline_template_script_pins_2865.py` 同步更新并通过。
- 包/清单门禁：`check_script_packages.py --register flash_firmware_unisoc_bsl_vbus 1.0.0` 通过；`check_tool_manifest.py --base origin/main` 绿（63 族 / 352 条，相对 origin/main append-only）；`package_tool_asset.py` 登记 `spd_dump_vbus@20261223` sha `9bddc201…`。
- 2026-12-23 生产批量验证：11 台 host、170 台 P532AA（`202612230002` 62 台、`202612220001` 61 台、`202612200001` 47 台）全部刷写成功并回读目标版本；首次批量中有 9 次失败（7 次入口打开竞态、2 次 `critical_section_enter_denied:pre_register_failed`，涉及 8 台设备），经单台补刷后全部 ONLINE；其中 15.93 的 `1-10.3.3` 与 `1-10.2.2` 设备分别经重连和下电后补刷成功。

## Revisit

- **已完成（2026-12-23）**：`packages/spd_dump_vbus/20261223.tar.gz` 与 `flash_firmware_unisoc_bsl_vbus@1.0.0` 已发布到站点包源并完成 `POST /api/v1/scripts/scan`；`P532AA_EVT_16.0_DailyBuild_userdebug_202612230002` / `202612220001` / `202612200001` 三个版本均已用 `tools/dev/stage_firmware_manifest.py` 封包；生产控制面已切换，并在 11 台 host、170 台 P532AA 设备上完成批量刷机（15.93 两个例外端口补刷后共 16/16，170 台全部 ONLINE 且版本匹配）。
- **全速入口 gadget 打开竞态**：批量中 7 次失败为 `failed to open full-speed entry gadget on <port>`；已按 #4660 方案 v2 以 `spd_dump_vbus@20261225` + `flash_firmware_unisoc_bsl_vbus@1.0.3` 实现事件驱动 hotplug、就绪握手与重试，详见 [2026-12-25-unisoc-vbus-entry-race.md](../bug-fix/2026-12-25-unisoc-vbus-entry-race.md)；旧 20261223/1.0.0 已发布单元保持不可变；1.0.3/20261225 已于 2026-12-29 激活并完成两台 P532AA 真机金丝雀与 40 轮切电入口回归。
- **SIGTERM 即时断电隔离已实现（2026-12-24）**：`flash_firmware_unisoc_bsl_vbus@1.0.1`（复核后以 `1.0.2` 补强）仅在已上电且处于临界区刷机阶段时，先回收 `spd_dump_vbus` 再 `usb-power off` 隔离，并写入 host 隔离标记；心跳 `capacity.usb_power_isolated` 暴露，非 VBUS 预检返回 `usb_power_isolated` 阻断，成功 VBUS 重刷自动清除标记；详见 [2026-12-24-unisoc-vbus-sigterm-isolation.md](../bug-fix/2026-12-24-unisoc-vbus-sigterm-isolation.md)。
- **控制面连接池根因已定位、暂不补兜底**：2026-12-23 18:17 的 `critical_section_enter_denied:pre_register_failed` 对应后端 `sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 5 reached, connection timed out, timeout 2.00`（同步池默认 5+5/2s，异步池 20+10），属控制面批量请求饱和；应治理同步池/路由负载，不先增加脚本重试兜底。
- **槽位采集与主机恢复待产品化**：槽位采集/写入已立 issue #4656；主机 USB 异常恢复（2026-12-23 15.126 的 high-speed `1782:4d00` 残留 + `uhubctl` D 状态）目前写入 `docs/operations/unisoc-bsl-vbus-flash-runbook.md` §5 作为临时运维流程，平台内命令是否补充待评估。
- **范围复议**：当前仅验证 P532AA（UMS9632）三个 userdebug 版本；若未来入口握手协议对所有展锐模式通用，再按新 ADR 裁决是否收敛回单一工具族。
