---
name: unisoc-vbus-flash-ops
description: >-
  展锐（Unisoc）关机态设备走 flash_firmware_unisoc_bsl_vbus 与 spd_dump_vbus 的
  VBUS 切电刷机作业 SOP（控制面/Agent 版本核查 → 1782:4d00 入口与槽位准备 →
  单机验证 → 批量放量与失败处理 → 断电隔离标记恢复 → 主机 USB 异常恢复）。
  触发时机：准备或执行展锐 VBUS 批量刷机、排查 1782:4d00 full-speed 入口/槽位映射
  问题、处理 SIGTERM 或失败后的 `usb_power_isolated` 阻断、或处理刷机后 host USB
  枚举异常。
---

# 展锐 BSL VBUS 切电刷机 SOP

适用条件：展锐设备处于关机无 ADB 状态，经可控 USB Hub 走
`flash_firmware_unisoc_bsl_vbus`（`trigger_mode="vbus_cycle"`）与 `spd_dump_vbus`
刷机，或排查其入口、槽位与主机 USB 异常。完整说明见
`docs/operations/unisoc-bsl-vbus-flash-runbook.md`；
决策见 `docs/adr/ADR-0080-unisoc-bsl-vbus-flash-branch.md`。
MTK 设备走 `flash_firmware` 时使用 `vbus-flash-ops`，不得把两套入口参数混用。

> 警告：展锐 VBUS 依赖关机态 full-speed `1782:4d00` 入口，不是 MTK 的
> `0e8d:2000`/`0e8d:2046`。设备 ADB 可见或槽位口存在非 `1782:4d00` 在线 USB 设备时，
> 不得触发展锐 VBUS 刷机。

## 一、放量前检查（按顺序执行，不得跳步）

1. 确认控制面发布与目标 host 的 Agent 代码对齐：查询 `GET /api/v1/hosts/<host_id>`，
   核对 `agent_code_sync_status == "matched"` 且 `agent_code_revision == expected_code_revision`
   （也可以看 Hosts 页）。预期：全部目标 host 为 `ONLINE` 且 `matched`。
2. 如果第 1 步为 `drift`，操作者必须先按
   `docs/operations/agent-version-and-hot-update.md` 完成控制面发布或目标 host 的
   hot-update，再复跑第 1 步；不得在 Agent 代码漂移时触发刷机 PlanRun。
3. 确认脚本与包：执行 `GET /api/v1/scripts?is_active=true` 并按 `(name, version)` 核对
   `flash_firmware_unisoc_bsl_vbus`；预期现行目标版本 `1.0.3` 为 `is_active=true` 且
   `package_sha256` 非空（历史版本 `1.0.2` 仍为合法目标；未激活版本不得引用）。确认站点包源有对应
   `spd_dump_vbus`（现行 `20261225`；历史 `1.0.2` 需 `20261223`）与
   `flash_firmware_unisoc_bsl_vbus`（现行 `1.0.3`；历史 `1.0.2`）包。
4. 确认目标固件目录同时存在 `staging_manifest.json`、`manifest.json` 与
   `images/bsl/super_trimmed.img`；缺文件时停止本流程，先按 ADR-0064 封包。
5. 检查 host 能力：`which uhubctl`、`sudo -n /usr/local/sbin/stp-agent-priv selftest`、
   `sudo -n /usr/local/sbin/stp-agent-priv capabilities`。
   预期：`STP_AGENT_PRIV_SELFTEST_OK`，能力列表包含 `usb-power` 与 `usb-power/expect-slot`。
6. 核对 `/etc/stp-agent/usb-power-slots.json` 与当前 sysfs 拓扑一致；如果关机态展锐设备
   无 sysfs 串号，按运行手册使用现有临时 BSL/FDL 只读 `miscdata` 探测流程获取串号
   （工具化需求见 #4656）；不得凭历史映射猜测。
7. 核对目标设备关机：`adb devices` 不可见且槽位口无 USB 设备（或仅瞬态 `1782:4d00`）。
   出现 `1782:4001` MTP 或 `18d1:4ee8` ADB 时，操作者必须先人工关机或改走
   `flash_firmware_unisoc_bsl`，不得切电刷写。
8. 确认控制面后端日志无持续 `QueuePool limit` / 数据库连接池超时；存在时延迟批量放量并
   先治理连接池，避免 `critical_section_enter_denied:pre_register_failed`。
9. 核对目标 host 是否上报 `extra.capacity.usb_power_isolated`；如果包含目标 serial，
   按第三节的隔离标记恢复流程处理。预期：待刷目标无遗留隔离标记，或已确认本次是 VBUS 补刷。

> 警告：主机拓扑或线缆换接后，槽位映射与 hub 路径会漂移。不得沿用旧槽位或在未重新
> 核对 sysfs 串号的情况下触发 PlanRun。

> 警告：AI Agent 或 Harness 不得在未取得 Owner 授权时执行 force abort、Agent 停机等
> 会终止刷机进程树的路径；普通 abort 不受此限制。未经授权的终止会绕过信号清理，导致
> 半刷设备保持上电且无隔离标记。

## 二、单机验证与放量

1. 用模板 `flash_unisoc_bsl_vbus`（`flash_firmware_unisoc_bsl_vbus` → `oobe_skip@1.1.5`
   → `check_device@1.0.2`）建 Plan，先预览再对 1 台空闲设备触发金丝雀 PlanRun。
   预期：三个步骤全部 `COMPLETED`，设备回读版本与 build type 正确并 ONLINE。
2. 金丝雀通过后，按 host 串行刷机通道（默认 `K=1`）对新 PlanRun 放量；同 host 并发或绕过
   主机锁不得使用。Plan 的 `timeout_seconds` 必须覆盖设备数 × 单台约 5–6 分钟与首次固件拉取。
3. 放量后核对 `oobe_skip` 与 `check_device` 完成率与设备回读 `build_display_id`。

## 三、常见失败与处置

- `failed to open full-speed entry gadget on <port>`：`spd_dump_vbus@20261223` 已知入口
  打开竞态（2026-12-23 批量约 4%）。`spd_dump_vbus@20261225`（脚本 `1.0.3`）改用事件驱动入口 +
  就绪握手，已于 2026-12-29 完成 P532AA 真机金丝雀与 40 轮切电入口回归并激活；使用旧工具时，
  确认无残留刷机进程后可以对单台设备新建重试 PlanRun（设 `vbus_off_settle_seconds=12`），
  且不得视为批量常规步骤。
- 手动执行 `spd_dump_vbus --vbus-entry ... reset` 后设备停在 high-speed 不枚举（内核
  `device descriptor read/64, error -110`）：裸 `BSL_CMD_NORMAL_RESET` 未加载 FDL，设备返回
  `bad checksum` 后不再响应描述符。操作者不得以裸 `reset` 作为恢复 Android 的方式；先对异常
  槽位执行 `stp-agent-priv usb-power --serial <serial> --expect-slot <hub_location>:<port> --action off`
  隔离，再通过完整 VBUS 刷机 PlanRun（含 FDL1/FDL2/分区写入/`reset`）恢复。
- `critical_section_enter_denied:pre_register_failed`：先查后端日志是否为
  `QueuePool limit of size 5 overflow 5`；待控制面连接池恢复后重试，不添加脚本兜底。
- 失败 Job 留下 `flash_integrity` 欠账时，先确认 host 无残留 `spd_dump`/刷机进程，再调用
  `POST /api/v1/devices/{id}/return-override` 放行后新建补刷 PlanRun。
- 失败隔离留下 `0000 off` 槽位或 `capacity.usb_power_isolated` 标记时，按本节隔离标记恢复
  流程处理，不得直接对半刷设备运行非 VBUS 计划。
- 非 VBUS 计划预检/派发返回 `code=usb_power_isolated` 时，按本节隔离标记恢复流程处理。

### 隔离标记恢复（`usb_power_isolated`）

1. 查询 `GET /api/v1/hosts/<host_id>` 的 `extra.capacity.usb_power_isolated`，或在 host 上读取
   `/opt/stability-test-agent/usb-power-isolated/<serial>.json`；核对 `serial`、`slot`、
   `job_id`、`time`、`reason`、`power_off_ok`。
2. 执行 `pgrep -af 'spd_dump_vbus|flash_firmware_unisoc_bsl_vbus'` 确认 host 无残留刷机进程；
   有输出时停止恢复流程。预期：无输出。
3. 优先对同一设备新建 VBUS 刷机 PlanRun，让脚本自动覆盖隔离态并在成功后清除标记；如果
   要手动恢复供电，先核对槽位映射，再执行
   `sudo -n /usr/local/sbin/stp-agent-priv usb-power --serial <serial> --expect-slot <hub_location>:<port> --action on`
   （必要时使用 `--action cycle`）。预期：输出 `STP_USB_POWER_OK ... action=on`。
4. 如果已确认设备开机且版本回读正常、确认不再重刷，可以执行
   `rm /opt/stability-test-agent/usb-power-isolated/<serial>.json` 删除对应标记文件并等待一个
   心跳周期，再复核 `capacity.usb_power_isolated` 已清空。预期：非 VBUS 计划预检不再返回
   `usb_power_isolated`。

## 四、主机 USB 异常恢复

1. 先确认目标 host 无活跃 Job：`GET /api/v1/hosts/<host_id>` 的 `active_job_count == 0`；
   存在运行中 Job 时不得执行恢复步骤。
2. `uhubctl` 在 `usbdev_open` 进入 D 状态或内核持续 `xhci_hcd ... Timeout`/`error -110` 时，
   按运行手册 §5 使用非阻塞 usbfs 控制传输对 `Bus 001` 与 `Bus 002` 两侧伴随 Hub 端口执行
   off/on；只切一侧不得视为恢复完成。
3. 如果需要重启主机，先确认 host 空闲并执行 `systemctl reboot --force --force`；恢复后复查
   `uhubctl` 秒级返回、槽位映射与单口 `usb-power --action cycle`。

## 五、轨迹差异说明（MTK 与展锐）

- 2026-12-23 在 10 台带 `Bus 002` 的 `0bda:0411` Realtek 双总线伴随 Hub、外接供电且
  上游仍接 USB 3.0 的 host 上实测：`uhubctl -l 1-5.x` 会同时切换 `2-5.x` 与 `1-5.x`
  伴随口供电，P532AA 的 `1782:4d00` 入口与批量刷机成功（170 台）；
  因此 `vbus-flash-ops` 对 MTK 的 `Bus 002` 警告不得直接外推到该展锐环境。
- 该差异依赖 Realtek 双总线/外部供电拓扑：其它 Hub 型号或换 port/host 时必须先单口验证，
  不得凭本次经验跳过 `lsusb -t` 与切电检查。MTK `flash_firmware` 仍按 `vbus-flash-ops`
  限制执行。
