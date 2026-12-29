# 展锐 BSL VBUS 全速入口打开竞态根治（`spd_dump_vbus@20261225` / `flash_firmware_unisoc_bsl_vbus@1.0.3`，Refs #4660）

Status: implemented
Class: bug-fix

## Decision

按 Owner 对 #4660 的核查意见（方案 v2）实施事件驱动入口改造，旧 `spd_dump_vbus@20261223` 与 `flash_firmware_unisoc_bsl_vbus@1.0.2` 保持不可变：

1. **工具源码持久化**：把 `/tmp/spd_vbus_src` 基线（`spd_dump_vbus.c`、`spd_cmd.h`、`Makefile`）归档到主仓之外的本地 git 仓库 `/home/debian13/manual-dloader-unisoc/spd_dump_vbus`（基线 commit `2ab62bf`，实现 commit `f741fcd`，虚拟 USB harness commit `c1fdc76`；该目录按 ADR-0033 D0 不入主仓，完整 diff 见 #4660 评论）。
2. **事件驱动入口与就绪握手**：`spd_dump_vbus --vbus-entry` 在 `LIBUSB_CAP_HAS_HOTPLUG == 1` 时注册 `LIBUSB_HOTPLUG_EVENT_DEVICE_ARRIVED | LEFT`（`LIBUSB_HOTPLUG_ENUMERATE`，按 VID/PID 0x1782/0x4d00 过滤），回调只做 `libusb_ref_device`/置位，主循环 `libusb_handle_events_timeout_completed()` 驱动打开；无 `HOTPLUG` 时退回 20ms 轮询。注册监听后向无缓冲 stderr 输出 `vbus entry: ready hotplug=<0|1> port=<port>`。脚本 `1.0.3` 等待该行（10s 上限 + 启动超时/提前退出检查）后才执行 `usb-power on`，删除固定 0.5s sleep。
3. **稳定可打开判据与重试**：主循环校验 `format_libusb_port_path()`、VID/PID 与 `libusb_get_device_speed()`（FULL→12Mbps / HIGH→480Mbps），并在 hotplug 无候选/速度不匹配时按 sysfs 先决策略回退枚举；`libusb_open()` 与 `spdio_init_checked()`（`find_endpoints()` 的 `get_config_descriptor` / `detach_kernel_driver` / `claim_interface`）对 `NO_DEVICE`/`NOT_FOUND`/`BUSY`/`INTERRUPTED`/`IO` 关闭后毫秒退避重试；`LIBUSB_ERROR_ACCESS` 仅在 500ms 有界宽限内重试（覆盖刚出现节点与 udev 赋权的时序），持续失败才 fail-closed；其他错误立即失败。
4. **超时、回显与句柄复用**：`--wait` 改为 `CLOCK_MONOTONIC` deadline（不再按轮询次数计数）；保留 `Opened 1782:4d00 on usb-port <port>` 回显契约，新增到达/重枚举/open 失败 `libusb_error_name` 与耗时日志；入口握手成功后把已打开的 `spdio_t` 直接返回给 `main()`，去掉了原实现 CONNECT 成功后的 close/reopen。
5. **版本登记**：`package_tool_asset.py` 登记 `spd_dump_vbus@20261225`（sha `46d1c7f881d5…`，21077 bytes）；脚本 `capabilities.json` 的 `requires_tools` 指向 `20261225`；`check_script_packages.py --register flash_firmware_unisoc_bsl_vbus 1.0.3` 登记；模板 pin 当时暂留 1.0.2（`EXCEPTIONS` 待激活后追平；2026-12-29 激活后已追平 1.0.3 并移除例外）；ADR-0080 升至 v1.2。

## Alternatives

- **仅给旧入口加一次/多次 `libusb_open` 重试**：弃。500ms sysfs 轮询 + 固定 0.5s 上电等待仍在消耗约 2s 入口窗口，重试是改变时序的止血，不是根治。
- **raw `NETLINK_KOBJECT_UEVENT` 回退**：弃。内核原始事件早于 udevd 赋权，普通用户 open 会撞 `EACCES` 制造新失败；目标 11 台 host 实测 `libusb_has_capability(1) == 1`（libudev 链接的 libusb 1.0.28），故使用 libusb hotplug，仅保留 sysfs 20ms 轮询降级与 500ms EACCES 宽限。
- **直接 usbfs + `libusb_wrap_sys_device` 叠加 hotplug**：弃。`LIBUSB_OPTION_NO_DEVICE_DISCOVERY` 会禁用 hotplug，wrap 还需自行处理 fd 生命周期与拓扑复核；hotplug 回调已提供 `libusb_device *`，`ref_device` 交主循环 `libusb_open` 即可绕过设备列表枚举竞态。

## Verification

- 目标 11 台 host（172.21.15.57/63/65/66/91/92/93/94/98/125/126）只读实测：`libusb_has_capability(LIBUSB_CAP_HAS_HOTPLUG)` 全部为 `1`；`/etc/udev/rules.d/90-android.rules` 全部在位（仓库已通过 `flash_prereqs.py`/`install_agent.sh`/`flash_preflight.py`/`update_agent.yml` 纳管的全集 usbfs 规则 `DEVTYPE=usb_device`），且 `android` 用户全部属于 `plugdev`；`99-unisoc-libusb.rules` 缺失但 `51-android.rules` 在位，故不新增 99 规则，热插拔路径以 libusb hotplug（udev 回调，赋权后触发）为准。
- 构建：`make`（`-O2 -Wall -Wextra -std=c99 -pedantic -DUSE_LIBUSB=1 -lusb-1.0`）零告警；`ldd` 确认链接 `libusb-1.0.so.0` / `libudev.so.1`。
- 本机无设备冒烟：`./spd_dump_vbus --vbus-entry --usb-port 1-99.99 --wait 1 --verbose 1` → 输出 `vbus entry: ready hotplug=1 port=1-99.99`，约 1s 后 `vbus entry: no 1782:4d00 device on usb-port 1-99.99`，exit 1。
- 虚拟 USB 正向验证：`tests/run_mock_entry.sh`（`tests/mock_libusb.c` 以 `LD_PRELOAD` 驱动真实 `spd_dump_vbus` 二进制）→ `MOCK_ENTRY_OK`：
  - full-speed 路径：`vbus entry: ready hotplug=1` → 首次 open 注入 `LIBUSB_ERROR_BUSY` 后重试 → `Opened 1782:4d00 on usb-port 1-10.1.4` → `step1 ack (0x00d4)` → `SPRD4:AutoD` → `waiting high-speed re-enumeration` → 第二次 `Opened`（高速度）→ `BSL_CONNECT acknowledged`，exit 0；`Opened` 恰 2 次，证明握手后 `spdio_t` 交回 main 且未重复 close/reopen。
  - 初始 high-speed 路径：`device already at high speed; skipping entry handshake` → `BSL_CONNECT acknowledged`，exit 0。
- 脚本单测与相关套件（`.env.test` 隔离库）：`test_flash_firmware_unisoc_bsl_vbus.py`、`test_flash_lane_contract.py`、`test_agent_settings_heartbeat.py`、`test_device_flash_scripts.py`、`backend/tests/api/test_pipeline_templates_stages.py`、`tests/test_pipeline_template_script_pins_2865.py`、`tests/test_agent_import_boundary.py` → **126 passed**；复核后新增/修正：ready 超时不再空等 2s 且保留 tail 诊断、deadline 超时保留 tail、延迟 ready 后严格先 ready 再上电、非 UTF-8 字节容错、临界区前 SIGTERM 用例去除竞态，脚本测试文件 **22 passed**（合并 main 后相关套件 **126 passed**）。
- 包/清单门禁：`package_tool_asset.py` 登记 `spd_dump_vbus@20261225` sha `46d1c7f881d5…`（1 文件 / 21077 bytes）；`check_tool_manifest.py --base origin/main` 绿（65 族 / 361 版本条目，append-only）；`check_script_packages.py` 57 族等价（`flash_firmware_unisoc_bsl_vbus@1.0.3` sha `06be8710d2b2…`）；`gov-surface --base origin/main`、`inner-imports`、`ruff` 通过。
- 生产激活（2026-12-29）：`spd_dump_vbus@20261225` 与 `flash_firmware_unisoc_bsl_vbus@1.0.3` 已发布到 `/mnt/stp-aee/packages/` 并完成 `POST /api/v1/scripts/scan`（`is_active=true`）；本 PR 将模板 pin 追平 1.0.3 并移除 `tests/test_pipeline_template_script_pins_2865.py` 临时例外。
- 真机验证（2026-12-29，P532AA）：设备 `JS2649****8728`（15.93 `1-10.2:2`）完成 1.0.3 全包金丝雀（Plan 549 / PlanRun 2676 SUCCESS，回读 `P532AA_EVT_16.0_DailyBuild_userdebug_202612270000`、userdebug、root）与 6/6 轮切电入口回归；设备 `JS2649****8965`（15.91 `1-5.4:3`）完成 40/40 轮切电入口回归（每轮 10.0–10.3s，`vbus entry: ready`、两次 `Opened`、`step1 ack (0x00d4)`、`SPRD4:AutoD`、`high-speed re-enumerated`、`BSL_CONNECT acknowledged`、`speed=12/480`、`rc=0`、`post_off_ok` 全部通过）及全包金丝雀（Plan 550 / PlanRun 2678 SUCCESS；固件缓存未命中复制 301.0s、`flash_duration_seconds=197.8`、`boot_duration_seconds=51.0`，回读版本 `202612270000`、userdebug、incremental `240`、`uid=0(root)`，设备 ONLINE）。
- 操作禁忌（2026-12-29）：验证期间误用裸 `spd_dump_vbus --vbus-entry ... reset` 恢复 Android，导致 `JS2649****8728` 返回 `bad checksum` 并停在 high-speed 不响应描述符；恢复 Android 必须执行完整 VBUS 刷机 PlanRun（含 FDL1/FDL2/分区写入/`reset`），不得以裸 `reset` 代替。

## Revisit

- 源码归档位于本地 `/home/debian13/manual-dloader-unisoc/spd_dump_vbus`（非主仓，ADR-0033 D0）；若后续需要多站点共享源码，再评估迁至受管源码归档位置。
- `99-unisoc-libusb.rules` 未在目标 11 台 host 安装；如未来 Agent 非 root 权限变化导致 `1782:4d00` 打开权限依赖该规则，再把规则纳入 `install_agent.sh`/`flash_preflight` 版本化。
- 真机验证若发现设备枚举时序与预期不符（如 full-speed 窗口内未进入 hotplug 队列），优先抓取工具新增的 arrival/open 失败日志与内核 xHCI 日志，再调整重试窗口；不得以简单加大 `--wait` 或 sleep 掩盖。
- 操作者不得以裸 `spd_dump_vbus --vbus-entry ... reset` 作为恢复 Android 的方式：缺少 FDL 时设备返回 `bad checksum` 并停在 high-speed 不响应描述符；恢复 Android 必须执行完整 VBUS 刷机 PlanRun。该禁忌已写入运行手册与 skill。
