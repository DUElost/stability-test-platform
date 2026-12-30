# 展锐 BSL VBUS 切电刷机运行手册

> 决策与接口协议：[ADR-0080](../adr/ADR-0080-unisoc-bsl-vbus-flash-branch.md)；
> 变更说明：[Agent Note](../notes/feature/2026-12-23-unisoc-bsl-vbus-flash.md)；
> 批次稳定性要求：[stability-plan-launch](../../.claude/skills/stability-plan-launch/SKILL.md)。

适用条件：展锐（Unisoc）设备处于关机、无 ADB 状态，经可控 USB Hub 走
`flash_firmware_unisoc_bsl_vbus`（`trigger_mode="vbus_cycle"`）与 `spd_dump_vbus`
完成 VBUS 切电刷机；也适用于排查 `1782:4d00` 入口、槽位映射或刷后恢复问题。

## 1. 与 MTK VBUS 的差异

- 展锐关机设备 VBUS 上电后先枚举为 full-speed `1782:4d00`（`Sprd Gadget Serial`），
  由 `spd_dump_vbus --vbus-entry` 完成 PC-tool 入口握手后重枚举为 high-speed
  `1782:4d00`，再进入 FDL1/FDL2 与既有 BSL 分区写入流程。
- 该链路不是 MTK 的 `0e8d:2000` Preloader 握手；MTK 的 `flash_firmware` 与
  `spd_dump`/`flash_firmware_unisoc_bsl`（`adb reboot autoloader`）保持原样，不得混用参数或流程。
- 展锐脚本不读取刷前 ADB 身份/电量；设备必须处于关机态，ADB 可见或槽位口存在非
  `1782:4d00` 的在线 USB 设备（如 MTP `1782:4001`）时，脚本会拒绝执行。

## 2. 放量前检查

按顺序执行以下步骤，不得跳步：

1. 确认控制面发布与目标 host 的 Agent 代码已对齐：查询
   `GET /api/v1/hosts/<host_id>`，核对 `agent_code_sync_status == "matched"` 且
   `agent_code_revision == expected_code_revision`（Hosts 页对应字段同口径）。
   预期：全部目标 host 为 `matched` 且状态为 `ONLINE`。
2. 如果第 1 步存在 `drift`，操作者必须先按
   [`agent-version-and-hot-update.md`](./agent-version-and-hot-update.md) 完成控制面发布
   或目标 host 的 hot-update，再回到第 1 步复查；不得在代码版本漂移时直接触发刷机 PlanRun。
3. 确认脚本版本在控制面处于激活态：执行 `GET /api/v1/scripts?is_active=true`，在返回列表中按 `(name, version)` 查找 `flash_firmware_unisoc_bsl_vbus`。
   预期：目标版本存在、`is_active=true` 且 `package_sha256` 非空；现行生产版本为 `1.0.3`（2026-12-29 激活），历史版本 `1.0.2` 仍为合法目标；操作者不得引用未激活版本。
4. 确认站点包源 `/mnt/stp-aee/packages/` 中存在目标版本对应包文件：现行 `1.0.3` 对应 `spd_dump_vbus@20261225` 与 `flash_firmware_unisoc_bsl_vbus@1.0.3`，历史 `1.0.2` 对应 `spd_dump_vbus@20261223` 与 `flash_firmware_unisoc_bsl_vbus@1.0.2`。确认目标固件版本目录同时存在
   `manifest.json`、`staging_manifest.json` 与 `images/bsl/super_trimmed.img`。
   预期：文件齐全；缺文件时停止本流程，先按 ADR-0064 封包与按 ADR-0051 发布，不得现场改包。
5. 检查目标 host 的 USB 能力：执行
   `lsusb -t`、`which uhubctl`、`sudo -n /usr/local/sbin/stp-agent-priv selftest` 与
   `sudo -n /usr/local/sbin/stp-agent-priv capabilities`。
   预期：`stp-agent-priv` selftest 输出 `STP_AGENT_PRIV_SELFTEST_OK`，能力列表同时包含
   `usb-power` 与 `usb-power/expect-slot`。
6. 核对目标 host 的槽位映射 `/etc/stp-agent/usb-power-slots.json` 与当前 sysfs 拓扑；
   设备在线时，操作者可以用 `/sys/bus/usb/devices/1-*.*.*/serial` 核对串号与端口。
   预期：槽位文件为 `schema=1`，每个待刷串号唯一对应一个 `hub_location:port`，无重复串号/端口。
7. 如果设备处于关机态、sysfs 没有串号，操作者按现有临时流程通过主机侧 BSL/FDL 只读
   探测读取 `miscdata` 串号并生成槽位映射（正式工具化需求见 issue #4656）；不得凭历史槽位猜测端口。
8. 下发槽位文件：按 `tools/ansible/playbooks/ensure_usb_power_slots.yml` 或等价 root 属主
   `0644` 写入 `/etc/stp-agent/usb-power-slots.json`。
   预期：文件权限为 `root:root 0644`，随后执行 `stp-agent-priv usb-power --serial <serial> --expect-slot <hub_location>:<port> --action on` 输出 `STP_USB_POWER_OK`。
9. 检查设备状态：目标设备在 `adb devices` 中不可见，且槽位口 sysfs 无 `idVendor`
   或只有 `1782:4d00`；若槽位口是 `1782:4001` 等 MTP 设备，操作者必须先人工关机，不得切电刷写。

> 警告：刷机前必须确认控制面负载与数据库连接池健康（可以查看后端日志有无
> `sqlalchemy.exc.TimeoutError: QueuePool limit`）；控制面批量请求饱和时，Agent 的
> `finishing-guard/pre-register` 会超时并导致 `critical_section_enter_denied:pre_register_failed`。
> 不得在控制面持续报连接池超时时批量下发。

## 3. 编排与放量

- 使用内置模板 `backend/schemas/pipeline_templates/flash_unisoc_bsl_vbus.json`（显示名
  「展锐 BSL VBUS 切电刷机」）：`init` 顺序为 `flash_firmware_unisoc_bsl_vbus` →
  `oobe_skip@1.1.4` → `check_device@1.0.2`；不添加刷前 ADB 检查。
- 首次验收或换版本时，操作者先对 1 台空闲 ONLINE 设备触发单机金丝雀 PlanRun，并确认
  `flash_firmware_unisoc_bsl_vbus`、`oobe_skip`、`check_device` 全部 `COMPLETED` 后再对批量设备放量。
- 批量时每个 host 的刷机通道由 `stp_flash_lane_concurrency`（默认 `K=1`）与
  `/tmp/stp-flash-firmware.lock` 串行化；同一 host 的多台设备按队列顺序执行，操作者不得
  绕过刷机通道并行刷同一 host。
- Plan 的 `timeout_seconds` 必须覆盖目标设备数 × 单台耗时（实测约 5–6 分钟）与固件首次拉取时间；
  批量前操作者应确认控制面与 NFS 未被重型 I/O 占满。
- **实测环境差异（2026-12-23，P532AA/11 host）：** 其中 10 台目标 host 的 `Bus 002` 下仍有
  `0bda:0411` 伴随 Hub（上游仍接 USB 3.0），但执行 `uhubctl -l 1-5.x -p <port> -a off/on`
  会同时切换 `2-5.x`（USB3）与 `1-5.x`（USB2）伴随口的端口供电；P532AA 仍可在切电后枚举
  `1782:4d00` 并完成全包刷机。该结果依赖这一 Realtek 双总线伴随 Hub 与外部供电拓扑，
  操作者不得将其无条件套用到其它 Hub 型号；更换上下行线缆或换 host 前必须先用 1 个槽位做
  切电验证并复查 `lsusb -t` 与内核日志。MTK `flash_firmware` 的 `Bus 002` 限制仍按
  [`vbus-flash-ops`](../../.claude/skills/vbus-flash-ops/SKILL.md) 执行。

## 4. 失败分型与处置

| 失败现象 | 判定与根因 | 处置 |
|---|---|---|
| `spd_dump_vbus exited rc=1 ... failed to open full-speed entry gadget on <port>` | 旧 `spd_dump_vbus@20261223` 以 500ms sysfs 轮询 + 单次 `libusb_open` 打开约 2 秒 full-speed 入口窗口，设备重枚举/描述符读取抖动即失败（2026-12-23 批量约 4% 设备命中）；`spd_dump_vbus@20261225` 改用事件驱动入口 + 就绪握手 + 短窗重试（#4660，2026-12-29 已激活并完成 P532AA 真机验证） | 操作者先在 host 上执行 `test -f /opt/stability-test-agent/tools_cache/spd_dump_vbus/20261225/.stp-verified && echo TOOL_NEW || echo TOOL_OLD` 并按 `step_trace` 确认实际工具版本；使用旧工具时先确认无残留刷机进程，再对单台设备新建重试 PlanRun（建议设 `vbus_off_settle_seconds=12`）；不得跳过单机验证 |
| `critical_section_enter_denied:pre_register_failed` | 控制面同步数据库连接池饱和：后端日志出现 `QueuePool limit of size 5 overflow 5 reached, timeout 2.00`，`/api/v1/agent/jobs/{id}/finishing-guard/pre-register` 失败 | 先等待控制面连接池恢复并确认后端日志无持续 `QueuePool` 超时，再新建 PlanRun 重试；根因治理归 ADR-0080 后续，不把重试作为常规兜底 |
| 失败后留下 `flash_integrity` 归还欠账 | 失败 Job 的 `atomic_pre_register` 记录未闭合 | 操作者先确认对应 host 无残留 `spd_dump`/刷机进程，再通过 `POST /api/v1/devices/{id}/return-override` 放行，随后新建补刷 PlanRun |
| 失败或中止后槽位为 `0000 off` / `USB_POWER_ISOLATED` | 刷机脚本对已上电失败的设备执行 `usb-power off` 隔离，并写入 host 隔离标记（含 SIGTERM 路径） | 操作者按 §4.1 核对隔离标记与残留进程，再安排 VBUS 补刷或显式恢复供电；不得对半刷设备直接运行非 VBUS 计划 |
| 非 VBUS 计划预检/派发返回 `code=usb_power_isolated` | 目标设备所在 host 存在 VBUS 断电隔离标记，说明该槽位曾被脚本断电隔离 | 操作者按 §4.1 核对并处理；不得绕过预检或直接清理标记后继续跑非 VBUS 计划 |
| 槽位口出现 `1782:4001`（MTP）或 `18d1:4ee8`（ADB） | 设备未关机或仍为 Android 模式，展锐 VBUS 脚本会 fail-closed 拒绝 | 操作者先人工关机或改用既有 `flash_firmware_unisoc_bsl`（`adb reboot autoloader`）分支 |
| 手动执行 `spd_dump_vbus --vbus-entry ... reset` 后设备停在 high-speed 不枚举，内核循环 `device descriptor read/64, error -110` | 裸 `BSL_CMD_NORMAL_RESET` 未加载 FDL，设备返回 `bad checksum` 后不再响应描述符 | 操作者不得以裸 `reset` 命令恢复 Android；先对异常槽位执行 `stp-agent-priv usb-power --serial <serial> --expect-slot <hub_location>:<port> --action off` 隔离，再按完整 VBUS 刷机 PlanRun（含 FDL1/FDL2/分区写入/`reset`）恢复 |

### 4.1 断电隔离标记与显式恢复

适用条件：`flash_firmware_unisoc_bsl_vbus@1.0.1+`（当前 `1.0.3`）在临界区刷机阶段因失败或 SIGTERM 执行 `usb-power off` 隔离，主机存在隔离标记。

> 警告：AI Agent 或 Harness 不得在未取得 Owner 授权时执行 force abort、Agent 停机等会终止刷机进程树的路径；普通 abort 不受此限制。未经授权的终止会绕过信号清理，导致半刷设备保持上电且无隔离标记。

按顺序执行以下步骤：

1. 读取隔离标记：查询 `GET /api/v1/hosts/<host_id>` 的 `extra.capacity.usb_power_isolated`，或在 host 上读取 `/opt/stability-test-agent/usb-power-isolated/<serial>.json`。
   预期：标记包含 `serial`、`slot`、`job_id`、`time`、`reason` 与 `power_off_ok`；`reason` 为 `signal:SIGTERM` 或 `failure:<异常类型>`。
2. 确认 host 无残留刷机进程：`pgrep -af 'spd_dump_vbus|flash_firmware_unisoc_bsl_vbus'`。
   预期：无输出；存在进程时停止恢复流程，先确认其归属与状态。
3. 确认设备恢复或重刷路径：优先对同一设备新建 VBUS 刷机 PlanRun（脚本自动执行 `usb-power off` → `usb-power on` 覆盖隔离态，并在刷后核验成功时清除标记）；如果要手动恢复供电，先核对槽位映射，再执行 `sudo -n /usr/local/sbin/stp-agent-priv usb-power --serial <serial> --expect-slot <hub_location>:<port> --action on`（必要时用 `--action cycle`）。wrapper 实际参数是 `--expect-slot`，不得写成 `--require-slot`。
   预期：命令输出 `STP_USB_POWER_OK ... action=on`；后续 VBUS 刷机成功后 `/opt/stability-test-agent/usb-power-isolated/<serial>.json` 不存在。
4. 如果操作者已确认设备开机、版本回读正常且确认不再重刷，可以执行 `rm /opt/stability-test-agent/usb-power-isolated/<serial>.json` 删除对应标记文件，并等待下一个心跳周期，再复核 `GET /api/v1/hosts/<host_id>` 的 `capacity.usb_power_isolated` 不再包含该 serial。
   预期：标记文件删除、心跳上报清空；随后非 VBUS 计划预检不再返回 `usb_power_isolated`。
5. 未完成上述恢复步骤前，操作者不得对标记设备派发非 VBUS 计划，也不得直接对处于隔离态的槽位盲目上电。

## 5. 主机 USB 异常恢复（运维手册流程）

适用条件：批量摸底或刷机后 host 出现 `uhubctl` 在 `usbdev_open` 长时间挂起（进程 D 状态）、
`uhubctl` 无法在秒级返回、内核出现 `xhci_hcd ... Timeout while waiting for setup device command` /
`device descriptor read/64, error -110`，且 `Bus 001`/`Bus 002` 下游设备无法枚举或停留于 high-speed `1782:4d00`。

> 警告：本流程涉及主机 root USB 控制与强制重启。操作者必须先确认该 host 无在跑 Job/PlanRun、无其它关键任务；
> 不得在仍有刷机/测试 Job 运行的主机上执行。

1. 确认 host 空闲：在控制面查询 `GET /api/v1/hosts/<host_id>`，核对 `active_job_count == 0` 与 `status == "ONLINE"`。
   预期：无活跃 Job，且已记录当前业务状态；否则停止本流程。
2. 若 `uhubctl` 与 `stp-agent-priv xhci-rebind` 可正常返回，先尝试既有 `xhci-rebind` 并复查内核日志；
   若仍然出现 `usbdev_open` D 状态或设备枚举超时，进入下一步。
3. 在 host 上通过非阻塞 usbfs 控制传输（`USBDEVFS_CONTROL`，`O_NONBLOCK`）对 `Bus 001` 与 `Bus 002`
   两侧对应 Hub 的全部端口执行 `PORT_POWER` off，等待约 5 秒后再执行 on；两个总线伴随 Hub 都必须切断，
   只切一侧可能无法停止另一侧枚举。该步骤为临时主机侧恢复操作，不得写成无限制绕过 `stp-agent-priv` 的常驻能力。
4. 等待约 10–15 秒，确认设备在约 2 秒 full-speed `1782:4d00` 后自动 disconnect 并回到关机态；
   如果 D 状态进程残留或主机已失去响应，操作者在确认 host 空闲后执行硬重启（`systemctl reboot --force --force` 或现场电源重启），
   重启后复查 `uhubctl` 是否恢复秒级返回。
5. 重新确认 `/etc/stp-agent/usb-power-slots.json` 与当前 sysfs 拓扑一致；如果拓扑或连接变化，
   按第 2 节重新采集槽位，不得沿用旧映射。
6. 核验恢复：`stp-agent-priv capabilities` 包含 `usb-power` 与 `usb-power/expect-slot`，
   单槽位执行一次 `usb-power --action cycle` 后设备枚举正常，且无残留 1782 端口。
   预期：目标 host 恢复可刷机状态；如果仍无法恢复，停止批量操作并按现场硬件流程处理。

## 6. 现有边界与后续

- 全速入口竞态根治（#4660）已实现于 `spd_dump_vbus@20261225` + `flash_firmware_unisoc_bsl_vbus@1.0.3`（2026-12-29 激活并完成 P532AA 真机金丝雀与 40 轮切电入口回归）；槽位采集工具化（#4656）、控制面同步 DB 池饱和治理与主机 USB 恢复平台化尚未完成；SIGTERM 断电隔离与 host 隔离标记已在 `flash_firmware_unisoc_bsl_vbus@1.0.1+`（当前 `1.0.3`）实现。详见 [ADR-0080 §5](../adr/ADR-0080-unisoc-bsl-vbus-flash-branch.md)。
- 本链路已在 P532AA（UMS9632）三个 userdebug 版本、11 台 host、170 台设备上验证；
  其它展锐机型、构建类型及 Hub 型号需先按本手册单机验证后再放量。
