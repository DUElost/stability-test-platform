# ADR-0080：展锐 BSL VBUS 切电刷机独立分支（`flash_firmware_unisoc_bsl_vbus` / `spd_dump_vbus`）

- 状态：**Accepted** v1.2（2026-12-25 Owner 批准实施全速入口竞态根治；v1.1 2026-12-24 Owner 批准 SIGTERM 即时断电隔离、host 隔离标记与非 VBUS 阻断；v1.0 2026-12-23 展锐平台新增无 ADB 的 VBUS 切电刷机链路，作为现有 spd_dump/BSL 脚本族的独立分支产品化，原 `adb reboot autoloader` 模式保留）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-23
- 决策者：Owner
- 标签：刷机, Unisoc, BSL, USB Hub, 提权, 脚本版本
- 归属域：semantic-ownership flash-tool
- 关联：[ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md)（MTK `vbus_cycle` 槽位/切电/锁边界）、[ADR-0069](./ADR-0069-flash-pipeline-lane-scheduling.md)（刷机通道）、[ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)（临界区握手）、[ADR-0051](./ADR-0051-release-unit-and-content-addressing.md)（新脚本版本与工具包 append-only）

## 1. 背景与证据（2026-12-22/23，15.93 真机）

### 1.1 需求与命名

展锐平台已有 `flash_firmware_unisoc_bsl`（`adb reboot autoloader` 进入 BSL）与 `flash_firmware_unisoc`（fastboot），两者都要求设备开机且 ADB 在线/授权。MTK 平台已用 USB Hub 逐口切电（`trigger_mode=vbus_cycle`）在关机无 ADB 状态下自动刷机。真机验证表明展锐也有等价链路：

- 关机设备 VBUS 上电后枚举为 full-speed `1782:4d00` / `Sprd Gadget Serial`（vendor-specific interface，bulk EP `0x85` IN / `0x06` OUT，64 字节）；
- 刷机工具在约 2 秒窗口内完成入口握手（10×`0x7e` → `0x00d4` 应答 → 10 字节 `7e 000000000000fe02 7e` → `0x0081 BSL_REP_VER` + `SPRD4:AutoD`），设备随后重枚举为 high-speed（480Mbps）`1782:4d00`；
- high-speed 态已越过 check-baud/VER，工具发送 `BSL_CMD_CONNECT`（`7e 000000000000 7e`）得 `BSL_REP_ACK (0x0080)` 后，可按现有 Scheme 2 流程完成 FDL1/FDL2、分区写入与 `reset`。

该链路本质上仍是 ADR-0063 的「VBUS 切电刷机」概念在展锐平台的实现，故对外统一称**展锐 VBUS 刷机（BSL）**，触发参数沿用 `trigger_mode="vbus_cycle"`。

### 1.2 为什么必须单立分支

现有 `flash_firmware_unisoc_bsl@1.0.12` 与 `spd_dump@20261119` 已在生产跑通；新链路需要：
1. `spd_dump` 新增 full-speed PC-tool 入口握手与跳过初始 check-baud 的行为；
2. 脚本去掉刷前 ADB 身份/电量读取，改为显式固件路由 + 槽位切电 + 失败断电隔离；
3. 控制面离线准入、init 残留检查推迟与模板编排均要识别新的刷机动作。

把上述改动直接塞进既有脚本/工具或既有版本会让两条已验证路径共享变更面；按 Owner 决策以 **`spd_dump_vbus` 工具族**（类比 `flashtool` 与 `flashtool_v6`）和 **`flash_firmware_unisoc_bsl_vbus` 脚本族**单立分支，既有 `flash_firmware_unisoc_bsl` / `spd_dump` 完全不动。

## 2. 决策

以下各条均为要求：

1. **命名与登记**：新链路命名为展锐 BSL VBUS 刷机；新增脚本族 `flash_firmware_unisoc_bsl_vbus`（`1.0.0`）、Pipeline 模板 `flash_unisoc_bsl_vbus`（显示名「展锐 BSL VBUS 切电刷机」）与工具族 `spd_dump_vbus@20261223`（入口二进制 `spd_dump_vbus`，注入键 `STP_SPD_DUMP_VBUS_DIR`）；`tool_manifest.json` 追加登记，版本发布单元不可原地修改。
2. **隔离与保留**：既有 `flash_firmware_unisoc_bsl` 脚本族、`spd_dump` 工具族及 `adb reboot autoloader` 触发模式必须保持原样；新脚本不得调用 `adb reboot autoloader`，旧脚本不得依赖 `spd_dump_vbus`。
3. **入口协议**：`spd_dump_vbus --vbus-entry --usb-port <slot_port>` 必须先等待 full-speed `1782:4d00` 入口 gadget，完成 10×`0x7e`/`0x00d4`/step2/`SPRD4:AutoD` 握手，等待 high-speed 重枚举，并在 `BSL_CMD_CONNECT` 得到 ACK 后才进入既有 FDL1/FDL2 流程；若设备已处于 high-speed `1782:4d00`，可以直接进入 CONNECT 就绪探测。入口失败必须在任何分区写入前终止。
4. **刷机脚本边界**：`flash_firmware_unisoc_bsl_vbus` 必须要求 `trigger_mode="vbus_cycle"`，必须要求显式固件选择（`firmware_dir` 或 `family` + `version`/`model`），必须使用 `/etc/stp-agent/usb-power-slots.json` 的槽位映射与 `stp-agent-priv usb-power --expect-slot`（不得接受步骤参数指定 Hub/端口）；必须校验槽位口未出现非 `1782:4d00` 的在线 USB 设备，且 ADB 可见（`device`/`unauthorized`）的设备必须拒绝并引导使用原 BSL 分支。取主机锁 `/tmp/stp-flash-firmware.lock` 与 ADR-0065 临界区 `enter` 必须在首次 `usb-power off` 之前；流程为 `usb-power off` → 等待 `vbus_off_settle_seconds` → 启动 `spd_dump_vbus --vbus-entry` → 启动后 `usb-power on`；任何上电后的失败必须尝试 `usb-power off` 隔离。刷后必须等待 ADB `sys.boot_completed=1` 并回读 `version_prop`/build type/incremental/root 核验（失败闭合），不得在未核验通过时报告成功。
5. **平台准入**：`backend/agent/contracts/vbus_flash.py` 必须把 `script:flash_firmware_unisoc_bsl_vbus`（`trigger_mode=vbus_cycle`）纳入 vbus 刷机判据、`FLASH_LANE_ACTIONS` 与推迟 init 残留检查前缀（支持 `[flash_firmware_unisoc_bsl_vbus, oobe_skip]`）；`plan_dispatcher_core.FLASH_SCRIPT_NAMES` 与 `script_tags` 必须登记该脚本族；离线设备准入沿用 ADR-0063 D4 的 `allow_device_offline` 机制。
6. **模板编排**：`flash_unisoc_bsl_vbus` 模板的 `init` 必须依次为 `flash_firmware_unisoc_bsl_vbus` → `oobe_skip` → `check_device`；不得包含刷前 `check_device`/ADB 类预检步骤；刷后必须复用既有 `oobe_skip` 与 `check_device` 步骤。
7. **固件缓存**：新脚本必须继续使用 Agent L1 `ensure_firmware(profile="unisoc_bsl")` 的封包缓存与 `images/bsl/super_trimmed.img` 约束；上架侧必须按 ADR-0064 生成 `staging_manifest.json` 与裁剪 super 后才允许执行（未封包按既有 fail-closed 语义拒绝）。
8. **SIGTERM 即时断电隔离与可见恢复**：`flash_firmware_unisoc_bsl_vbus@1.0.1` 必须为 SIGTERM/SIGINT/SIGHUP 安装信号处理器：仅当本轮已执行 `usb-power on` 且处于临界区刷机阶段时，处理器必须让 `spd_dump_vbus` 子进程先终止并回收，再执行 `usb-power off` 隔离，并在 host 写入包含 `serial`/`slot`/`job_id`/`time`/`reason`/`power_off_ok` 的隔离标记；进入刷机前或刷后核验成功后收到信号不得改动电源。隔离标记必须经心跳 `capacity.usb_power_isolated` 暴露，控制面预检与非 VBUS 派发必须返回 `code=usb_power_isolated` 并阻断；后续 VBUS 刷机必须执行 `usb-power off` → `usb-power on` 覆盖隔离态并在核验成功后清除标记；操作者不得依赖自动上电，必须按运行手册显式恢复或重刷。
9. **进程树终止授权**：AI Agent 或 Harness 执行 force abort、Agent 停机等进程树终止路径前必须取得 Owner 授权；普通 abort 不受此限制。Agent 引擎对 `flash_firmware_unisoc_bsl_vbus` 的 SIGTERM 宽限必须为 8 秒，以容纳子进程回收、隔离断电与标记写入。
10. **全速入口竞态根治**：`spd_dump_vbus@20261225 --vbus-entry` 必须使用 libusb hotplug 事件驱动入口；`libusb_has_capability(LIBUSB_CAP_HAS_HOTPLUG)` 不成立时，工具可以使用有界降级轮询。工具必须在注册监听后向无缓冲 stderr 输出 `vbus entry: ready` 就绪握手。`flash_firmware_unisoc_bsl_vbus@1.0.3` 必须等待该标记后再执行 `usb-power on`，不得再以固定 sleep 替代。工具必须把 `spdio_init()`/`find_endpoints()` 纳入瞬态错误重试单元（`NO_DEVICE`/`NOT_FOUND`/`BUSY` 等关闭后按毫秒退避重试，`LIBUSB_ERROR_ACCESS` 仅在 500ms 有界宽限内重试、持续失败即 fail-closed），`--wait` 必须按 `CLOCK_MONOTONIC` deadline 计算，必须保留 `Opened 1782:4d00 on usb-port <port>` 端口绑定回显并输出到达/重枚举/失败错误名与耗时日志；入口握手后必须把已打开的 `spdio_t` 直接交回主流程，不得重复 close/reopen；旧 `spd_dump_vbus@20261223` 与 `flash_firmware_unisoc_bsl_vbus@1.0.2` 保持不可变。

## 3. 备选方案

1. **在 `flash_firmware_unisoc_bsl` 上加 `trigger_mode` 参数**：弃。现有脚本已在生产跑通，新增入口握手需改工具协议、去 ADB 化与失败隔离，同族混入会增加两条路径互相回归的风险；Owner 裁定单立分支。
2. **复用 MTK `flash_firmware` 的 vbus 逻辑**：弃。MTK 工具的 BROM/Preloader 绑定回显与 `-p` 语义不适用于展锐 BSL；展锐需要 PC-tool 入口握手与独立的 `spd_dump_vbus`。
3. **给 `spd_dump` 原地加参数**：弃。已发布 `tool_manifest.json` 与站点包不可改；且新参数属于展锐 VBUS 分支专用能力，按工具族分支隔离（类比 `flashtool` / `flashtool_v6`）。
4. **保留纯物理按键/短接下载脚方案**：不作为产品路径。真机已确认无按键入口握手可用，硬件改造仅作为异常设备救砖兜底。

## 4. 验证（2026-12-23，15.93）

- 真机（`P532AA`，三台，host `15.93`，Hub 上行改黑色 USB 2.0，slot 映射 `1-10.1:4` / `1-10.3:4` / `1-10.4:2`）：目标固件 `P532AA_EVT_16.0_DailyBuild_userdebug_202612210001` 全包刷写成功，三台均启动至 Android 并回读：
  `ro.custom.build.version=P532AA_EVT_16.0_DailyBuild_userdebug_202612210001`、`ro.build.type=userdebug`、`ro.build.version.incremental=231`。
- 全自动路径（第三台）实际顺序：uhubctl off/on → full-speed 入口 → `step1 ack (0x00d4)` → `BSL_REP_VER (SPRD4:AutoD)` → high-speed 重枚举 → `BSL_CONNECT acknowledged` → FDL1/FDL2 → 24 分区 + 裁剪 super 2,399,141,888 字节 → `reset` → ADB 核验成功；第二台首轮仅因 high-speed 重枚举后未先做 CONNECT 就绪探测而失败，readiness 轮询后重试成功。
- 新工具 `spd_dump_vbus --vbus-entry` 已用真实设备完成同一全包刷写（C 入口握手 + FDL/写包/复位全部成功）。
- 单测：`backend/agent/tests/test_flash_firmware_unisoc_bsl_vbus.py`（12 例）以及 vbus 判据/刷机通道/模板 pin/模板阶段测试通过。
- 15.93 槽位文件已按当前 sysfs 更新为三台设备串号（`JS2649****8891` / `JS2649****8946` / `JS2649****8948`）。

## 5. 后续与复议

- **已完成（2026-12-23）**：`spd_dump_vbus@20261223` 与 `flash_firmware_unisoc_bsl_vbus@1.0.0` 已发布到站点包源并完成 `POST /api/v1/scripts/scan`；`P532AA_EVT_16.0_DailyBuild_userdebug_202612230002` / `202612220001` / `202612200001` 三个版本已用 `tools/dev/stage_firmware_manifest.py` 封包。生产控制面已切换并完成 11 台 host / 170 台设备批量刷机（含 `oobe_skip` 与 `check_device`；其中 15.93 两个端口设备在补连接后补刷），设备均回读目标 `build_display_id` 并 ONLINE。
- **已完成（2026-12-24）**：`flash_firmware_unisoc_bsl_vbus@1.0.1` 实现 SIGTERM 即时断电隔离、host 隔离标记（`usb_power_isolated`）、心跳暴露与非 VBUS 预检阻断，并补充临界区内/临界区前/成功后 SIGTERM 与失败/恢复测试。
- **已完成（2026-12-29）**：`spd_dump_vbus@20261225` 与 `flash_firmware_unisoc_bsl_vbus@1.0.3` 已发布并完成 `POST /api/v1/scripts/scan` 激活，模板 pin 追平 1.0.3；P532AA 真机完成两台全包金丝雀与 6+40 轮切电入口回归，入口就绪、两次 `Opened`、high-speed 重枚举、`BSL_CONNECT` 与 `rc=0` 检查全部通过。
- **未完成与后续（截至 2026-12-29）**：
  - 展锐 VBUS 槽位采集/写入工具化需求已登记 #4656；
  - 控制面同步 DB 连接池饱和导致 `critical_section_enter_denied:pre_register_failed` 已定位到 `QueuePool`（`STP_DB_SYNC_POOL_SIZE` / `STP_DB_SYNC_MAX_OVERFLOW` 默认 5/5，`STP_DB_POOL_TIMEOUT` 默认 2s），待治理根因，暂不补脚本兜底；
  - 主机 USB 异常恢复目前为运维手册临时流程，是否产品化为平台命令待评估；
  - 其他展锐机型/构建类型以及“入口协议通用化后收敛单一工具族”的复议仍未进行。
