from typing import Iterable, Optional, Dict, Any, List
import logging
import os

import requests

from .contracts.capabilities import AGENT_CAPABILITIES, normalize_capabilities
from .mount_health_probe import check_mounts_presence
from .outbound_guard import enter_bound_heartbeat_send, is_bound_heartbeat_stale

logger = logging.getLogger(__name__)


def check_mounts(mount_points: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """非阻塞挂载在位检查（ADR-0064 D5）。

    只读 ``/proc/self/mountinfo``，禁止 ``ismount`` / ``exists`` 等可能触达 NFS 的调用。
    可达性/可读写由 ``MountHealthProbe`` 后台探测；本函数供 ``send_heartbeat`` 回退路径使用。
    """
    return check_mounts_presence(mount_points)


def send_heartbeat(
    api_url: str,
    host_id: int,
    mount_points: Optional[Iterable[str]] = None,
    status: str = "ONLINE",
    host_info: Optional[Dict[str, Any]] = None,
    devices: Optional[List[Dict[str, Any]]] = None,
    script_catalog_version: str = "",
    # ADR-0019 Phase 3c: 结构化 capacity/health 快照（替代旧版散字段）
    capacity: Optional[Dict[str, Any]] = None,
    health: Optional[Dict[str, Any]] = None,
    # ADR-0019 Phase 3a: agent identity
    agent_instance_id: str = "",
    boot_id: str = "",
    # ADR-0020: agent version for preflight consistency check
    agent_version: str = "",
    agent_code_revision: str = "",
    # ADR-0040 D2: 部署 artifact digest（与 script_catalog_version 同通道同信任模型）。
    # 只有 agent-code 一个身份：ADR-0040 D8 R4 起 host-resources 层退役，不再上报资源身份。
    agent_artifact_digest: str = "",
    # Phase 3c: 预收集统计信息（避免 HeartbeatThread 双采）
    system_stats: Optional[Dict[str, Any]] = None,
    mount_status: Optional[Dict[str, Any]] = None,
    # #4044: 当前 Agent 构建显式声明的能力；缺省即本构建的完整能力集。
    capabilities: Optional[Iterable[str]] = None,
    # ADR-0066 / B13-U4：宿主机 usb_net 显式上限与冷却时间屏障。
    usbnet_max_devices: Optional[int] = None,
    usbnet_min_allowed_iat_by_egress: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    """发送心跳到服务器，包含系统统计信息和设备数据

    Returns:
        成功时返回响应字典 (含 host_id, devices_count 等)，失败返回 None
    """

    if system_stats is None:
        from .system_monitor import collect_system_stats
        system_stats = collect_system_stats()
    if mount_status is None:
        mount_status = check_mounts(mount_points or [])

    # 记录设备数据用于调试
    if devices:
        for dev in devices:
            logger.info(f"heartbeat_device: serial={dev.get('serial')}, network_latency={dev.get('network_latency')}, battery={dev.get('battery_level')}, temp={dev.get('temperature')}")

    payload = {
        "host_id": host_id,
        "status": status,
        "mount_status": mount_status,
        "script_catalog_version": script_catalog_version,
        "extra": system_stats,
        "host": host_info,  # 包含主机信息用于自动创建
        "devices": devices or [],  # 设备列表
        # ADR-0019 Phase 3c: 结构化快照
        "capacity": capacity or {},
        "health": health or {},
        # ADR-0019 Phase 3a
        "agent_instance_id": agent_instance_id,
        "boot_id": boot_id,
        # ADR-0020 preflight data source
        "agent_version": agent_version,
        "agent_code_revision": agent_code_revision,
        # ADR-0040 D2
        "agent_artifact_digest": agent_artifact_digest,
        # #4044：能力是当前构建的显式正向断言；省略即无能力。
        "capabilities": list(
            AGENT_CAPABILITIES
            if capabilities is None
            else normalize_capabilities(capabilities)
        ),
    }
    if usbnet_max_devices is not None:
        payload["usbnet_max_devices"] = int(usbnet_max_devices)
    if usbnet_min_allowed_iat_by_egress is not None:
        payload["usbnet_min_allowed_iat_by_egress"] = dict(usbnet_min_allowed_iat_by_egress)

    agent_secret = os.getenv("AGENT_SECRET", "")
    headers = {}
    if agent_secret:
        headers["x-agent-secret"] = agent_secret

    try:
        with enter_bound_heartbeat_send():
            if is_bound_heartbeat_stale():
                return None
            resp = requests.post(
                f"{api_url}/api/v1/heartbeat", json=payload, headers=headers, timeout=5
            )
        resp.raise_for_status()
        data = resp.json()
        logger.info(f"heartbeat_success: host_id={host_id}, devices_count={len(devices or [])}, response={data}")
        return data
    except Exception as e:
        logger.error(f"heartbeat_failed: {e}, payload_devices={len(devices or [])}")
        return None
