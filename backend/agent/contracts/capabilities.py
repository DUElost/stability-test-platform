"""Agent capability contract shared by heartbeat and Socket.IO handshake.

Capabilities are explicit, positive assertions of the running Agent build.
The control plane treats the most recent heartbeat as authoritative: a
heartbeat that omits this field withdraws every previously reported
capability for that host.
"""

from __future__ import annotations

from typing import Iterable

SCAN_ROUND_V1 = "scan_round_v1"
FIRMWARE_CACHE_V1 = "firmware_cache_v1"

# ADR-0065 / B12：U5 完备后开启三向能力上报（控制面 /complete 与 reaper 协商消费）。
FINISHING_GUARD_V2 = "finishing_guard_v2"
ATOMIC_COMMIT = "atomic_commit"
FORCE_ABORT = "force_abort"
# ADR-0066 / B13：仅当宿主开关启用且 stp-agent-priv usbnet-status 退出码 0 时动态上报。
USB_NET = "usb_net"
# ADR-0071 / B17：仅当运行期只读探针确认 flash 前置包、udev 规则与组权限全部就位时动态上报。
FLASH = "flash"
# ADR-0062 阶段 C / B21：仅当 Scan-Result-GT v2.0+（含有效 release.json）与中心存储可写就位时动态上报。
# 注意：此项属于 Agent 动态协议能力（由 agent_capabilities.py 消费），未在 B17 宿主声明式能力策略框架
# （backend/services/host_capabilities.py）注册，不得加入 HOST_CAPABILITIES。
UNISOC_DEDUP_FIRST_V1 = "unisoc_dedup_first_v1"

# ADR-0071 / B17：仅包含控制面 host_capabilities.py 已注册策略与收敛器的声明式宿主能力。
HOST_CAPABILITIES: tuple[str, ...] = (
    USB_NET,
    FLASH,
)

AGENT_CAPABILITIES: tuple[str, ...] = (
    SCAN_ROUND_V1,
    FIRMWARE_CACHE_V1,
    FINISHING_GUARD_V2,
    ATOMIC_COMMIT,
    FORCE_ABORT,
)


def capabilities_with_usb_net(usb_net_enabled: bool) -> tuple[str, ...]:
    """Return Agent capability list optionally including ``usb_net`` (ADR-0066 D6.5)."""
    if usb_net_enabled:
        return (*AGENT_CAPABILITIES, USB_NET)
    return AGENT_CAPABILITIES


def capabilities_for_host(
    *,
    usb_net_enabled: bool = False,
    flash_ready: bool = False,
    unisoc_dedup_first_ready: bool = False,
) -> tuple[str, ...]:
    """Return Agent capability list including probed dynamic host capabilities (ADR-0071 §5.1 / ADR-0062)."""
    caps = list(AGENT_CAPABILITIES)
    if usb_net_enabled:
        caps.append(USB_NET)
    if flash_ready:
        caps.append(FLASH)
    if unisoc_dedup_first_ready:
        caps.append(UNISOC_DEDUP_FIRST_V1)
    return tuple(caps)


def finishing_guard_capability_bundle() -> tuple[str, ...]:
    """Control-plane / script negotiation bundle (B12 U4)."""
    return (FINISHING_GUARD_V2, ATOMIC_COMMIT, FORCE_ABORT)


def normalize_capabilities(raw: object) -> tuple[str, ...]:
    """Return a stable, duplicate-free tuple of non-empty capability names.

    去除首尾空白并丢弃空串：心跳与 Socket.IO 握手都走这一个函数，两侧词表必须
    一致，否则「心跳写成了 A、握手留着 ' A '」会让证据与连接永远对不上。
    非字符串、标量与映射一律视为无能力（fail closed）。
    """
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes, dict)):
        return ()
    return tuple(sorted({
        item.strip() for item in raw if isinstance(item, str) and item.strip()
    }))
