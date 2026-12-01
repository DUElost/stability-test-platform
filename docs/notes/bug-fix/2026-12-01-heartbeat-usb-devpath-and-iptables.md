# 补齐 Agent 心跳设备 usb_devpath 上报与 Debian 13 usbnet iptables 前置包（#4212 试点灰度发现）

Status: implemented
Class: bug-fix

日期：2026-12-01　基线：`origin/main@48d6712ca`　关联：#4212 B13 试点灰度

## Decision

1. **Agent 心跳设备列表补齐 `usb_devpath`**：
   - 试点主机（Debian 13）实际灰度开启 `usb_net` 后，手动开启 `POST /api/v1/network-supply/manual/enable` 返回 `400 USB_DEVPATH_UNAVAILABLE`——控制面 `heartbeat.py:633` 虽消费 `dev_data["usb_devpath"]` 写入 `device.extra["usb_devpath"]`，但 Agent `heartbeat_thread.py` 构造 `device_data` 时未附带该字段。
   - 在 `backend/agent/usb_net_manager.py` 新增 `scan_usb_devpaths_by_serial()`（零子进程只读 `/sys/bus/usb/devices/*/serial`，过滤 root hub / `bDeviceClass=="09"` 集线器 / `:interface`），并在 `backend/agent/heartbeat_thread.py` 每拍采集 `device_data` 时注入 `"usb_devpath"`。
2. **Ansible `usbnet` 前置包补全 `iptables`**：
   - 试点主机（Debian 13 trixie）默认仅带 `nft` 无 `/usr/sbin/iptables`，导致 `stp-agent-priv usbnet-status` 报 `required binary missing: /usr/sbin/iptables`。
   - 更新 `tools/ansible/playbooks/update_agent.yml` 的 `usbnet` 任务同时安装 `dnsmasq-base` 与 `iptables`。

## Alternatives

- 曾评估仅在控制面 `resolve_device_usb_devpath` 回退解析 `capacity.usb_power_slots` 的 `<hub>:<port>`，但部分设备接在根口并未配置 `usb_power_slots` 且设备换口时会滞后；从 Agent 实时 sysfs 上报 `usb_devpath` 对齐 `heartbeat.py:633` 为单一事实源。

## Verification

- `scripts/run_pytest.py backend/agent/tests/test_b13_u4_usb_net.py tests/test_update_agent_playbook.py backend/tests/services/test_b13_u2_network_return.py -q`：本回合运行通过；
- `ruff check`、`check_inner_imports.py`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`：通过。

## Revisit

- 合入并部署后，在试点主机重试 B13 `manual/enable`、真实出网、三层隔离与退网验收。
