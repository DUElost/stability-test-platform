"""V2 高频心跳 NATS KV 卸载、边沿触发异步落库与 TTL 离线驱动（ADR-0074 D3）。

架构边界：
- 位于 ``backend.services`` 层（不依赖 fastapi/starlette，遵循 ``.importlinter`` C2）；
- 全部 DB 写路径仅经 ``AsyncSessionLocal`` 执行短事务（不引入 ``SessionLocal``，遵循 ADR-0074 D2）；
- 高频易变字段（``last_seen`` / 电量 / 温度 / 磁盘 / CPU / 内存 / 稳态在线）仅写 NATS KV
  （``device_presence`` TTL 45s、``host_capabilities``），稳态巡检 PG 写次数 = 0；
- 仅在结构性状态边变更（首见、``ONLINE↔OFFLINE`` 翻转、实例重启、设备跨主机迁移、型号/版本变化、
  设备消失或低频兜底同步间隔到期）时才执行短异步 PG 事务，稳态降写 ≥95%。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Awaitable, Callable, Optional, Sequence

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.schemas.telemetry_v2 import (
    DevicePresenceView,
    DeviceTelemetryIn,
    HostCapabilitiesIn,
    HostCapabilitiesOut,
    HostPresenceOut,
    PackageDigestIn,
    V2HeartbeatOut,
    V2HeartbeatRequest,
)
from backend.core.database import AsyncSessionLocal
from backend.core.device_serial import is_placeholder_serial
from backend.core.nats_bus import (
    KV_DEVICE_PRESENCE,
    KV_HOST_CAPABILITIES,
    NatsBus,
    NatsBusError,
    get_nats_bus,
    is_nats_enabled,
    is_nats_ready,
)
from backend.core.proto_v2 import agent_v2_pb2
from backend.core.settings.v2_infra import (
    get_nats_settings,
    get_telemetry_admission_v2_settings,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.realtime.event_hub import ROOM_FLEET_DEVICES, is_ws_v2_enabled, publish_ui_event
from backend.services.agent_host_heartbeat import _suggested_heartbeat_interval
from backend.services.device_return import is_debt_lease
from backend.services.errors import ServiceUnavailable
from backend.services.telemetry_kv_presence import (
    _PROTO_TO_PLATFORM as _PROTO_TO_PLATFORM,
    DeviceStructuralState,
    HostStructuralState,
    _derive_device_business_status,
    _proto_to_platform_str,
    device_presence_key,
    encode_kv_segment,
    reconcile_device_presence_put as _reconcile_device_presence_put_impl,
)

logger = logging.getLogger(__name__)

_PLATFORM_TO_PROTO: dict[str, int] = {
    "MTK": agent_v2_pb2.DEVICE_PLATFORM_MTK,
    "UNISOC": agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
    "SPRD": agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
    "OTHER": agent_v2_pb2.DEVICE_PLATFORM_OTHER,
    "QCOM": agent_v2_pb2.DEVICE_PLATFORM_OTHER,
}


def decode_kv_segment(encoded: str) -> str:
    """无损还原 :func:`encode_kv_segment` 编码的原始标识。"""
    raw_bytes = bytearray()
    idx = 0
    length = len(encoded)
    while idx < length:
        ch = encoded[idx]
        if ch == "=" and idx + 2 < length:
            hex_part = encoded[idx + 1 : idx + 3]
            try:
                raw_bytes.append(int(hex_part, 16))
                idx += 3
                continue
            except ValueError:
                pass
        raw_bytes.extend(ch.encode("utf-8"))
        idx += 1
    return raw_bytes.decode("utf-8", errors="replace")


def host_presence_key(host_id: str) -> str:
    return f"host.{encode_kv_segment(host_id)}"


def host_capabilities_key(host_id: str) -> str:
    return f"host.{encode_kv_segment(host_id)}"


def host_pg_sync_key(host_id: str) -> str:
    """PG 已提交确认的结构性检查点键（存放于无 TTL 的 ``host_capabilities`` 桶，仅在 PG commit 后写入）。"""
    return f"pgsync.{encode_kv_segment(host_id)}"


async def _emit_fleet_ui_event_best_effort(
    room: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    """轻量 EventHub 推送机队边沿事件（best-effort，绝不拖垮心跳/离线状态机）。"""
    if not is_ws_v2_enabled():
        return
    try:
        await publish_ui_event(room, event_type, payload)
    except Exception:
        logger.debug(
            "v2_fleet_ui_emit_failed room=%s type=%s", room, event_type, exc_info=True,
        )


def is_telemetry_kv_enabled() -> bool:
    return bool(get_telemetry_admission_v2_settings().stp_v2_telemetry_kv_enabled)


def _require_nats_bus(bus: Optional[NatsBus]) -> NatsBus:
    if bus is not None:
        return bus
    if not is_nats_enabled() or not is_nats_ready():
        raise ServiceUnavailable(
            {
                "code": "V2_NATS_UNAVAILABLE",
                "message": "V2 NATS JetStream bus is disabled or not connected",
            }
        )
    try:
        return get_nats_bus()
    except NatsBusError as exc:
        raise ServiceUnavailable(
            {"code": "V2_NATS_UNAVAILABLE", "message": str(exc)}
        ) from exc


def _platform_str_to_proto(raw: str) -> int:
    normalized = (raw or "").strip().upper()
    return _PLATFORM_TO_PROTO.get(normalized, agent_v2_pb2.DEVICE_PLATFORM_UNSPECIFIED)


def _build_device_proto(
    host_id: str,
    dev: DeviceTelemetryIn,
    now_ms: int,
) -> agent_v2_pb2.DeviceTelemetryDelta:
    return agent_v2_pb2.DeviceTelemetryDelta(
        serial=dev.serial,
        host_id=host_id,
        adb_state=dev.adb_state,
        boot_completed=bool(dev.boot_completed),
        product=dev.product,
        model=dev.model,
        build_version=dev.build_version,
        platform=_platform_str_to_proto(dev.platform),
        battery_level=int(dev.battery_level) if dev.battery_level is not None else -1,
        temperature_c=float(dev.temperature_c) if dev.temperature_c is not None else 0.0,
        data_free_mb=int(dev.data_free_mb) if dev.data_free_mb is not None else 0,
        usb_path=dev.usb_path,
        observed_at_unix_ms=dev.observed_at_unix_ms or now_ms,
    )


def _build_host_proto(
    req: V2HeartbeatRequest,
    now_ms: int,
) -> agent_v2_pb2.HostTelemetrySnapshot:
    return agent_v2_pb2.HostTelemetrySnapshot(
        host_id=req.host_id,
        agent_instance_id=req.agent_instance_id,
        cpu_percent=float(req.cpu_percent),
        memory_percent=float(req.memory_percent),
        hdd_free_gb=int(req.hdd_free_gb),
        active_jobs=int(req.active_jobs),
        devices=[_build_device_proto(req.host_id, d, now_ms) for d in req.devices],
        observed_at_unix_ms=req.observed_at_unix_ms or now_ms,
    )


def _build_capabilities_proto(
    caps: HostCapabilitiesIn,
    now_ms: int,
) -> agent_v2_pb2.HostCapabilitiesSnapshot:
    return agent_v2_pb2.HostCapabilitiesSnapshot(
        host_id=caps.host_id,
        agent_version=caps.agent_version,
        priv_version=caps.priv_version,
        capabilities=sorted(set(caps.capabilities)),
        installed_packages=[
            agent_v2_pb2.PackageDigest(
                name=pkg.name,
                version=pkg.version,
                kind=pkg.kind,
                sha256=pkg.sha256,
            )
            for pkg in caps.installed_packages
        ],
        flash_k_lane_limit=int(caps.flash_k_lane_limit),
        vbus_slot_count=int(caps.vbus_slot_count),
        reported_at_unix_ms=caps.reported_at_unix_ms or now_ms,
    )


class TelemetryEdgeCache:
    """进程内结构性态缓存（缓存未命中时从 NATS KV 重建，避免滚动重启写库风暴）。"""

    def __init__(self) -> None:
        self._hosts: dict[str, HostStructuralState] = {}

    def get(self, host_id: str) -> Optional[HostStructuralState]:
        return self._hosts.get(host_id)

    def put(self, state: HostStructuralState) -> None:
        self._hosts[state.host_id] = state

    def host_ids(self) -> set[str]:
        return set(self._hosts.keys())

    def remove_device(self, host_id: str, serial: str) -> None:
        st = self._hosts.get(host_id)
        if st is None or serial not in st.devices:
            return
        updated = dict(st.devices)
        updated.pop(serial, None)
        self._hosts[host_id] = HostStructuralState(
            host_id=st.host_id, status=st.status, agent_instance_id=st.agent_instance_id,
            devices=updated, last_pg_sync_unix_ms=st.last_pg_sync_unix_ms,
        )

    def mark_device_offline(self, serial: str) -> None:
        for host_id, st in list(self._hosts.items()):
            dev = st.devices.get(serial)
            if dev is not None and (dev.adb_connected or dev.adb_state != "offline"):
                updated = dict(st.devices)
                updated[serial] = DeviceStructuralState(
                    host_id=dev.host_id, adb_state="offline", adb_connected=False,
                    model=dev.model, product=dev.product, platform=dev.platform,
                    build_version=dev.build_version, usb_path=dev.usb_path,
                )
                self._hosts[host_id] = HostStructuralState(
                    host_id=st.host_id, status=st.status, agent_instance_id=st.agent_instance_id,
                    devices=updated, last_pg_sync_unix_ms=st.last_pg_sync_unix_ms,
                )

    def clear(self) -> None:
        self._hosts.clear()


_edge_cache = TelemetryEdgeCache()


def get_telemetry_edge_cache() -> TelemetryEdgeCache:
    return _edge_cache


def reset_telemetry_edge_cache_for_tests() -> None:
    _edge_cache.clear()


def _structural_from_request(req: V2HeartbeatRequest) -> dict[str, DeviceStructuralState]:
    devices: dict[str, DeviceStructuralState] = {}
    for d in req.devices:
        normalized_platform = (d.platform or "").strip().upper()
        if normalized_platform == "UNKNOWN":
            normalized_platform = ""
        devices[d.serial] = DeviceStructuralState(
            host_id=req.host_id,
            adb_state=d.adb_state,
            adb_connected=bool(d.adb_connected),
            model=d.model or "",
            product=d.product or "",
            platform=normalized_platform,
            build_version=d.build_version or "",
            usb_path=d.usb_path or "",
        )
    return devices


def _serialize_structural_state(state: HostStructuralState) -> bytes:
    """序列化 PG 已提交确认的结构性检查点（供冷启动/重启恢复，不与未落库瞬时 KV 混淆）。"""
    payload = {
        "v": 1,
        "host_id": state.host_id,
        "status": state.status,
        "agent_instance_id": state.agent_instance_id,
        "last_pg_sync_unix_ms": state.last_pg_sync_unix_ms,
        "devices": {
            serial: {
                "host_id": dev.host_id, "adb_state": dev.adb_state,
                "adb_connected": dev.adb_connected, "model": dev.model,
                "product": dev.product, "platform": dev.platform,
                "build_version": dev.build_version, "usb_path": dev.usb_path,
            }
            for serial, dev in state.devices.items()
        },
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _deserialize_structural_state(raw: bytes) -> Optional[HostStructuralState]:
    """反序列化 PG 已提交确认的结构性检查点；格式损坏时返回 ``None`` 触发安全重建。"""
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("v") != 1:
            return None
        devices_raw = data.get("devices") or {}
        if not isinstance(devices_raw, dict):
            return None
        host_default = str(data.get("host_id") or "")
        devices = {
            str(serial): DeviceStructuralState(
                host_id=str(item.get("host_id") or host_default),
                adb_state=str(item.get("adb_state") or ""),
                adb_connected=bool(item.get("adb_connected", False)),
                model=str(item.get("model") or ""),
                product=str(item.get("product") or ""),
                platform=str(item.get("platform") or ""),
                build_version=str(item.get("build_version") or ""),
                usb_path=str(item.get("usb_path") or ""),
            )
            for serial, item in devices_raw.items()
            if isinstance(item, dict)
        }
        return HostStructuralState(
            host_id=str(data["host_id"]),
            status=str(data.get("status") or "ONLINE"),
            agent_instance_id=str(data.get("agent_instance_id") or ""),
            devices=devices,
            last_pg_sync_unix_ms=int(data.get("last_pg_sync_unix_ms") or 0),
        )
    except Exception:  # noqa: BLE001 — 检查点损坏时退回全量落库重建
        logger.debug("v2_pg_sync_checkpoint_parse_failed", exc_info=True)
        return None


def detect_telemetry_edges(
    prev: Optional[HostStructuralState],
    req: V2HeartbeatRequest,
    *,
    now_ms: int,
    pg_fallback_interval_seconds: int,
) -> tuple[list[str], set[str], set[str]]:
    """对比上一拍 PG 已确认结构性状态，返回 ``(edge_reasons, changed_serials, missing_serials)``。"""
    current_devices = _structural_from_request(req)
    if prev is None:
        return ["host_first_seen"], set(current_devices.keys()), set()

    edges: list[str] = []
    changed_serials: set[str] = set()
    missing_serials: set[str] = set()

    if prev.status != req.status:
        edges.append(f"host_status:{prev.status}->{req.status}")
    if req.agent_instance_id and prev.agent_instance_id != req.agent_instance_id:
        edges.append("host_agent_instance_changed")

    for serial, cur in current_devices.items():
        old = prev.devices.get(serial)
        if old is None:
            edges.append(f"device_added:{serial}")
            changed_serials.add(serial)
            continue
        if old.adb_state != cur.adb_state or old.adb_connected != cur.adb_connected:
            edges.append(f"device_connectivity:{serial}:{old.adb_state}->{cur.adb_state}")
            changed_serials.add(serial)
        elif old.host_id != cur.host_id:
            edges.append(f"device_host_migrated:{serial}")
            changed_serials.add(serial)
        elif (
            (cur.model and cur.model != old.model)
            or (cur.product and cur.product != old.product)
            or (cur.platform and cur.platform != old.platform)
            or (cur.build_version and cur.build_version != old.build_version)
            or (cur.usb_path and cur.usb_path != old.usb_path)
        ):
            edges.append(f"device_identity_changed:{serial}")
            changed_serials.add(serial)

    for old_serial, old_state in prev.devices.items():
        if old_serial not in current_devices and (
            old_state.adb_connected or old_state.adb_state != "offline"
        ):
            edges.append(f"device_missing:{old_serial}")
            missing_serials.add(old_serial)

    if not edges and pg_fallback_interval_seconds > 0:
        elapsed_ms = now_ms - prev.last_pg_sync_unix_ms
        if elapsed_ms >= pg_fallback_interval_seconds * 1000:
            edges.append("pg_periodic_sync")
            # 周期兜底必须核对全部上报设备与 PG 事实的一致性（修复 R3/R6 漂移）；
            # 若 PG 行已一致，_persist_edges_to_pg 跳过冗余 UPDATE，维持极低写 QPS。
            changed_serials.update(current_devices.keys())

    return edges, changed_serials, missing_serials


async def _persist_edges_to_pg(
    session: AsyncSession,
    req: V2HeartbeatRequest,
    *,
    now: datetime,
    changed_serials: set[str],
    missing_serials: set[str],
    periodic_reconcile: bool = False,
) -> tuple[set[str], list[tuple[str, str]]]:
    """短异步事务：仅将结构性边沿变化落盘至 PostgreSQL（遵循 #3856 / ADR-0038 / #73）。

    返回 ``(blocked_serials, migrated_from_hosts)``：
    - ``blocked_serials``：因跨主机 ACTIVE JOB/SCRIPT 租约护栏被阻断而未落库的序列号，
      调用方不得将其写入已确认结构缓存；
    - ``migrated_from_hosts``：成功完成跨机迁移的 ``(old_host_id, serial)`` 列表。
    """
    host = await session.get(Host, req.host_id)
    was_host_offline_in_pg = False
    if host is None:
        host_ip = req.host_ip or f"unknown-{req.host_id}"
        host = Host(
            id=req.host_id,
            hostname=req.host_ip or f"Host-{req.host_id}",
            name=req.host_ip or f"Host-{req.host_id}",
            ip=host_ip,
            ip_address=req.host_ip,
            status=req.status,
            last_heartbeat=now,
            last_agent_instance_id=req.agent_instance_id or "",
            ssh_port=22,
        )
        session.add(host)
        await session.flush()
    else:
        was_host_offline_in_pg = host.status == "OFFLINE" and req.status != "OFFLINE"
        host.status = req.status
        host.last_heartbeat = now
        if req.agent_instance_id:
            host.last_agent_instance_id = req.agent_instance_id
        if req.capabilities is not None:
            host.agent_capabilities = sorted(set(req.capabilities.capabilities))
            host.agent_capabilities_reported_at = now
            host.agent_capabilities_instance_id = req.agent_instance_id or None

    dev_map_in = {d.serial: d for d in req.devices}
    effective_changed = set(changed_serials)
    if was_host_offline_in_pg or periodic_reconcile:
        effective_changed.update(dev_map_in.keys())

    blocked_serials: set[str] = set()
    migrated_from_hosts: list[tuple[str, str]] = []

    target_serials = sorted(effective_changed | missing_serials)
    if target_serials:
        existing_rows = (
            await session.execute(select(Device).where(Device.serial.in_(target_serials)))
        ).scalars().all()
        existing_by_serial = {d.serial: d for d in existing_rows}

        existing_ids = [d.id for d in existing_rows if d.id is not None]
        active_lease_by_device: dict[int, DeviceLease] = {}
        if existing_ids:
            lease_rows = (
                await session.execute(
                    select(DeviceLease).where(
                        DeviceLease.device_id.in_(existing_ids),
                        DeviceLease.status == LeaseStatus.ACTIVE.value,
                    )
                )
            ).scalars().all()
            active_lease_by_device = {lease.device_id: lease for lease in lease_rows}

        for serial in sorted(effective_changed):
            dev_in = dev_map_in.get(serial)
            if dev_in is None:
                continue
            device = existing_by_serial.get(serial)
            if device is None:
                reported_platform = (dev_in.platform or "").strip().upper()
                device = Device(
                    serial=serial,
                    host_id=req.host_id,
                    model=dev_in.model or None,
                    product=dev_in.product or None,
                    platform=reported_platform if reported_platform not in ("", "UNKNOWN") else None,
                    build_display_id=dev_in.build_version or None,
                    adb_state=dev_in.adb_state,
                    adb_connected=bool(dev_in.adb_connected),
                    status=_derive_device_business_status(
                        adb_state=dev_in.adb_state,
                        adb_connected=bool(dev_in.adb_connected),
                        has_active_lease=False,
                    ),
                    last_seen=now,
                )
                session.add(device)
                continue

            # 保留 #3856 跨主机 ACTIVE 租约护栏：JOB/SCRIPT 阻断改绑，欠账 MAINTENANCE 同事务迁移
            active_lease = active_lease_by_device.get(device.id)
            if active_lease is not None and active_lease.host_id != req.host_id:
                is_maint = active_lease.lease_type == LeaseType.MAINTENANCE.value
                if is_maint and is_debt_lease(active_lease) and not is_placeholder_serial(serial):
                    active_lease.host_id = req.host_id
                elif not is_maint or is_placeholder_serial(serial):
                    logger.warning(
                        "v2_device_host_reassignment_blocked serial=%s reported_host=%s lease_host=%s",
                        serial,
                        req.host_id,
                        active_lease.host_id,
                    )
                    blocked_serials.add(serial)
                    continue

            expected_status = _derive_device_business_status(
                adb_state=dev_in.adb_state,
                adb_connected=bool(dev_in.adb_connected),
                has_active_lease=active_lease is not None,
            )
            reported_platform = (dev_in.platform or "").strip().upper()
            target_platform = (
                reported_platform
                if reported_platform and (reported_platform != "UNKNOWN" or not device.platform)
                else device.platform
            )
            target_model = dev_in.model or device.model
            target_product = dev_in.product or device.product
            target_build = dev_in.build_version or device.build_display_id

            # 周期兜底若行事实已完全一致，跳过写列避免冗余 UPDATE device 写放大
            row_diverged = (
                device.host_id != req.host_id
                or device.model != target_model
                or device.product != target_product
                or device.platform != target_platform
                or device.build_display_id != target_build
                or device.adb_state != dev_in.adb_state
                or bool(device.adb_connected) != bool(dev_in.adb_connected)
                or device.status != expected_status
            )
            if periodic_reconcile and not row_diverged and not was_host_offline_in_pg:
                continue

            if device.host_id and device.host_id != req.host_id:
                migrated_from_hosts.append((str(device.host_id), serial))

            device.host_id = req.host_id
            device.model = target_model
            device.product = target_product
            device.platform = target_platform
            device.build_display_id = target_build
            device.adb_state = dev_in.adb_state
            device.adb_connected = bool(dev_in.adb_connected)
            device.last_seen = now
            device.status = expected_status

        for serial in sorted(missing_serials):
            device = existing_by_serial.get(serial)
            if device is None or device.host_id != req.host_id:
                continue
            device.status = "OFFLINE"
            device.adb_connected = False
            device.adb_state = "offline"

    if periodic_reconcile or was_host_offline_in_pg:
        stale_host_devices = (
            await session.execute(
                select(Device).where(
                    Device.host_id == req.host_id,
                    or_(Device.status != "OFFLINE", Device.adb_connected.is_(True)),
                )
            )
        ).scalars().all()
        for dev in stale_host_devices:
            if dev.serial not in dev_map_in:
                dev.status = "OFFLINE"
                dev.adb_connected = False
                dev.adb_state = "offline"

    await session.commit()
    return blocked_serials, migrated_from_hosts


async def publish_host_capabilities(
    caps: HostCapabilitiesIn,
    *,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
) -> HostCapabilitiesOut:
    """将主机能力与脚本/工具包摘要写入 NATS KV ``host_capabilities``（零同步 RPC 准入事实源）。"""
    active_bus = _require_nats_bus(bus)
    ts = now or datetime.now(timezone.utc)
    now_ms = int(ts.timestamp() * 1000)
    proto = _build_capabilities_proto(caps, now_ms)
    key = host_capabilities_key(caps.host_id)
    await active_bus.kv_put(KV_HOST_CAPABILITIES, key, proto.SerializeToString())

    # 广播轻量变更事件，唤醒处于 QUEUED 退避中的准入消费者
    await active_bus.publish_core(
        f"stp.events.host.capabilities.{encode_kv_segment(caps.host_id)}",
        proto.SerializeToString(),
    )
    return HostCapabilitiesOut(
        host_id=proto.host_id,
        agent_version=proto.agent_version,
        priv_version=proto.priv_version,
        capabilities=list(proto.capabilities),
        installed_packages=[
            PackageDigestIn(
                name=p.name,
                version=p.version,
                kind=p.kind or "script",
                sha256=p.sha256,
            )
            for p in proto.installed_packages
        ],
        flash_k_lane_limit=proto.flash_k_lane_limit,
        vbus_slot_count=proto.vbus_slot_count,
        reported_at_unix_ms=proto.reported_at_unix_ms,
        age_seconds=0.0,
        stale=False,
    )


async def read_host_capabilities(
    host_id: str,
    *,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
    max_age_seconds: Optional[int] = None,
) -> Optional[HostCapabilitiesOut]:
    """从 NATS KV ``host_capabilities`` 读取主机能力快照并评估新鲜度。"""
    active_bus = _require_nats_bus(bus)
    raw = await active_bus.kv_get(KV_HOST_CAPABILITIES, host_capabilities_key(host_id))
    if not raw:
        return None
    proto = agent_v2_pb2.HostCapabilitiesSnapshot()
    proto.ParseFromString(raw)

    ts = now or datetime.now(timezone.utc)
    now_ms = int(ts.timestamp() * 1000)
    age_seconds = max(0.0, (now_ms - proto.reported_at_unix_ms) / 1000.0)
    threshold = (
        max_age_seconds
        if max_age_seconds is not None
        else get_telemetry_admission_v2_settings().stp_v2_host_capability_max_age_seconds
    )
    return HostCapabilitiesOut(
        host_id=proto.host_id or host_id,
        agent_version=proto.agent_version,
        priv_version=proto.priv_version,
        capabilities=list(proto.capabilities),
        installed_packages=[
            PackageDigestIn(
                name=p.name,
                version=p.version,
                kind=p.kind or "script",
                sha256=p.sha256,
            )
            for p in proto.installed_packages
        ],
        flash_k_lane_limit=proto.flash_k_lane_limit or 1,
        vbus_slot_count=proto.vbus_slot_count,
        reported_at_unix_ms=proto.reported_at_unix_ms,
        age_seconds=round(age_seconds, 3),
        stale=age_seconds > threshold,
    )


async def _load_pg_confirmed_state(bus: NatsBus, host_id: str) -> Optional[HostStructuralState]:
    """从 NATS KV ``host_capabilities/pgsync.<host>`` 加载 PG 已确认提交的结构态检查点。"""
    raw = await bus.kv_get(KV_HOST_CAPABILITIES, host_pg_sync_key(host_id))
    return _deserialize_structural_state(raw) if raw else None


async def _save_pg_confirmed_state(bus: NatsBus, state: HostStructuralState) -> None:
    """将 PG 已确认提交的结构态检查点写入 NATS KV（仅在 PG commit 成功后调用）。"""
    await bus.kv_put(KV_HOST_CAPABILITIES, host_pg_sync_key(state.host_id), _serialize_structural_state(state))


async def reconcile_device_presence_put(
    serial: str,
    raw_value: bytes,
    *,
    bus: Optional[NatsBus],
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    cache: Optional[TelemetryEdgeCache] = None,
    bucket: str = KV_DEVICE_PRESENCE,
    put_revision: Optional[int] = None,
    now: Optional[datetime] = None,
    emit_ui_event: Optional[Callable[[str, str, dict[str, Any]], Awaitable[None]]] = None,
) -> bool:
    """薄接入包装：向 ``telemetry_kv_presence.reconcile_device_presence_put`` 注入本模块缓存与回调。"""
    return await _reconcile_device_presence_put_impl(
        serial,
        raw_value,
        bus=bus,
        session_factory=session_factory,
        cache=cache if cache is not None else _edge_cache,
        bucket=bucket,
        put_revision=put_revision,
        now=now,
        emit_ui_event=emit_ui_event or _emit_fleet_ui_event_best_effort,
        load_pg_confirmed_state=_load_pg_confirmed_state,
        save_pg_confirmed_state=_save_pg_confirmed_state,
    )


async def _kv_device_is_live(
    bus: Optional[NatsBus],
    *,
    bucket: str,
    serial: str,
    expired_revision: Optional[int] = None,
) -> bool:
    """检查设备在 NATS KV 中是否已有更新的存活写入（防止迟到 DEL/PURGE 覆写新 PUT）。"""
    if bus is None or not bus.is_connected:
        return False
    key = device_presence_key(serial)
    kv_get_entry = getattr(bus, "kv_get_entry", None)
    if callable(kv_get_entry):
        pair = await kv_get_entry(bucket, key)
        if pair is None:
            return False
        _, current_rev = pair
        if expired_revision is not None and current_rev <= expired_revision:
            return False
        return True
    raw = await bus.kv_get(bucket, key)
    return raw is not None


async def get_fresh_v2_host_observed_at(
    host_id: str,
    *,
    bus: Optional[NatsBus] = None,
    now: Optional[datetime] = None,
    bucket: str = KV_DEVICE_PRESENCE,
) -> Optional[datetime]:
    """查询主机在 V2 NATS KV 中是否存在新鲜在线快照（供 V1 ``session_watchdog`` 过渡兼容）。"""
    active_bus = bus
    if active_bus is None:
        if not is_telemetry_kv_enabled() or not is_nats_ready():
            return None
        active_bus = get_nats_bus()
    elif not active_bus.is_connected:
        return None

    raw = await active_bus.kv_get(bucket, host_presence_key(host_id))
    if not raw:
        return None
    proto = agent_v2_pb2.HostTelemetrySnapshot()
    proto.ParseFromString(raw)
    if proto.observed_at_unix_ms <= 0:
        return None

    observed_at = datetime.fromtimestamp(proto.observed_at_unix_ms / 1000.0, tz=timezone.utc)
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    presence_ttl = float(get_nats_settings().stp_v2_nats_kv_presence_ttl_seconds)
    age_seconds = (ref_now - observed_at).total_seconds()
    if age_seconds > presence_ttl:
        return None
    return observed_at


async def ingest_host_telemetry_v2(
    req: V2HeartbeatRequest,
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    cache: Optional[TelemetryEdgeCache] = None,
    now: Optional[datetime] = None,
    presence_bucket: str = KV_DEVICE_PRESENCE,
) -> V2HeartbeatOut:
    """V2 心跳主入口：全量瞬时遥测写 NATS KV，仅结构性边沿触发异步 PG 短事务。"""
    active_bus = _require_nats_bus(bus)
    edge_cache = cache if cache is not None else _edge_cache
    ts = now or datetime.now(timezone.utc)
    now_ms = int(ts.timestamp() * 1000)

    # 1) 取上一拍「PG 已确认提交」结构态：进程缓存未命中时仅回查 pgsync 检查点，
    #    绝不将未确认落库的瞬时 host.<id> 当成 PG 事实（修复 R3）。
    prev = edge_cache.get(req.host_id)
    if prev is None:
        prev = await _load_pg_confirmed_state(active_bus, req.host_id)

    # 2) 并发写入 NATS KV（host + 全部 devices；TTL + delete marker 驱动离线检测）
    h_key = host_presence_key(req.host_id)
    host_proto = _build_host_proto(req, now_ms)
    kv_writes = [
        active_bus.kv_put(presence_bucket, h_key, host_proto.SerializeToString()),
        *(
            active_bus.kv_put(
                presence_bucket,
                device_presence_key(dev.serial),
                dev.SerializeToString(),
            )
            for dev in host_proto.devices
        ),
    ]
    await asyncio.gather(*kv_writes)
    kv_keys_written = len(kv_writes)

    capabilities_updated = False
    if req.capabilities is not None:
        caps_proto = _build_capabilities_proto(req.capabilities, now_ms)
        await active_bus.kv_put(
            KV_HOST_CAPABILITIES,
            host_capabilities_key(req.host_id),
            caps_proto.SerializeToString(),
        )
        kv_keys_written += 1
        capabilities_updated = True

    # 3) 结构性边沿检测：稳态巡检零 PG 连接、零 SQL
    settings = get_telemetry_admission_v2_settings()
    edges, changed_serials, missing_serials = detect_telemetry_edges(
        prev,
        req,
        now_ms=now_ms,
        pg_fallback_interval_seconds=settings.stp_v2_telemetry_pg_fallback_interval_seconds,
    )

    pg_write_performed = False
    if edges:
        periodic_reconcile = edges == ["pg_periodic_sync"]
        async with session_factory() as session:
            blocked_serials, migrated_from = await _persist_edges_to_pg(
                session,
                req,
                now=ts,
                changed_serials=changed_serials,
                missing_serials=missing_serials,
                periodic_reconcile=periodic_reconcile,
            )
        pg_write_performed = True

        # 仅将真正落库成功的设备结构态记入缓存与 pgsync 检查点；
        # 租约护栏阻断的设备不进入确认态，保证租约释放后下一拍立即对账收敛（修复 R3）。
        confirmed_devices = _structural_from_request(req)
        for serial in blocked_serials:
            if prev is not None and serial in prev.devices:
                confirmed_devices[serial] = prev.devices[serial]
            else:
                confirmed_devices.pop(serial, None)

        confirmed_state = HostStructuralState(
            host_id=req.host_id,
            status=req.status,
            agent_instance_id=req.agent_instance_id,
            devices=confirmed_devices,
            last_pg_sync_unix_ms=now_ms,
        )
        edge_cache.put(confirmed_state)
        await _save_pg_confirmed_state(active_bus, confirmed_state)

        for old_host_id, serial in migrated_from:
            edge_cache.remove_device(old_host_id, serial)

        # 向 NATS 核心总线发布轻量状态边事件供 WS EventHub 扇出
        await active_bus.publish_core(
            f"stp.events.presence.host.{encode_kv_segment(req.host_id)}",
            host_proto.SerializeToString(),
        )
        if is_ws_v2_enabled():
            await _emit_fleet_ui_event_best_effort(
                ROOM_FLEET_DEVICES,
                "v2.host.telemetry_edge",
                {
                    "host_id": req.host_id,
                    "status": req.status,
                    "agent_instance_id": req.agent_instance_id,
                    "edges": list(edges),
                    "device_count": len(req.devices),
                    "online_device_count": sum(
                        1
                        for d in req.devices
                        if d.adb_connected and d.adb_state not in ("offline", "unknown", "")
                    ),
                    "observed_at_unix_ms": now_ms,
                },
            )
    elif prev is not None:
        # 冷缓存从 pgsync 检查点命中且本拍无边沿：回温进程缓存，保留真实 last_pg_sync_unix_ms
        edge_cache.put(prev)

    online_healthy = sum(
        1 for d in req.devices if d.adb_connected and d.adb_state not in ("offline", "unknown", "")
    )
    return V2HeartbeatOut(
        host_id=req.host_id,
        kv_keys_written=kv_keys_written,
        pg_write_performed=pg_write_performed,
        edges_detected=edges,
        devices_processed=len(req.devices),
        capabilities_updated=capabilities_updated,
        suggested_interval_seconds=_suggested_heartbeat_interval(online_healthy),
        observed_at=ts,
    )


async def read_host_presence(
    host_id: str,
    *,
    bus: Optional[NatsBus] = None,
    presence_bucket: str = KV_DEVICE_PRESENCE,
) -> HostPresenceOut:
    """直接从 NATS KV 读取主机与设备实时在线快照（零 PG 查询）。"""
    active_bus = _require_nats_bus(bus)
    raw = await active_bus.kv_get(presence_bucket, host_presence_key(host_id))
    caps = await read_host_capabilities(host_id, bus=active_bus)
    if not raw:
        return HostPresenceOut(host_id=host_id, present=False, capabilities=caps)

    proto = agent_v2_pb2.HostTelemetrySnapshot()
    proto.ParseFromString(raw)
    devices = [
        DevicePresenceView(
            serial=d.serial,
            host_id=d.host_id or proto.host_id,
            adb_state=d.adb_state,
            boot_completed=bool(d.boot_completed),
            product=d.product,
            model=d.model,
            build_version=d.build_version,
            platform=_proto_to_platform_str(d.platform),
            battery_level=d.battery_level,
            temperature_c=round(float(d.temperature_c), 2),
            data_free_mb=d.data_free_mb,
            usb_path=d.usb_path,
            observed_at_unix_ms=d.observed_at_unix_ms,
        )
        for d in proto.devices
    ]
    return HostPresenceOut(
        host_id=proto.host_id or host_id,
        present=True,
        agent_instance_id=proto.agent_instance_id,
        cpu_percent=round(float(proto.cpu_percent), 2),
        memory_percent=round(float(proto.memory_percent), 2),
        hdd_free_gb=proto.hdd_free_gb,
        active_jobs=proto.active_jobs,
        observed_at_unix_ms=proto.observed_at_unix_ms,
        devices=devices,
        capabilities=caps,
    )


def _device_presence_view_from_proto(
    d: Any,
    *,
    default_host_id: str = "",
) -> DevicePresenceView:
    return DevicePresenceView(
        serial=str(d.serial or ""),
        host_id=str(d.host_id or default_host_id),
        adb_state=str(d.adb_state or ""),
        boot_completed=bool(d.boot_completed),
        product=str(d.product or ""),
        model=str(d.model or ""),
        build_version=str(d.build_version or ""),
        platform=_proto_to_platform_str(d.platform),
        battery_level=int(d.battery_level),
        temperature_c=round(float(d.temperature_c), 2),
        data_free_mb=int(d.data_free_mb),
        usb_path=str(d.usb_path or ""),
        observed_at_unix_ms=int(d.observed_at_unix_ms),
    )


async def read_fleet_live_telemetry_bounded(
    *,
    host_ids: Sequence[str] = (),
    serials: Sequence[str] = (),
    bus: Optional[NatsBus] = None,
    presence_bucket: str = KV_DEVICE_PRESENCE,
    max_items: int = 200,
) -> dict[str, Any]:
    """有界定点读取机队实时 KV 遥测（仅按显式 host_id/serial 读单键，绝不整桶扫描）。

    过滤集为空或总数超过 ``max_items`` 时抛出 ``ValueError``，由路由层转为 4xx。
    """
    unique_hosts = list(dict.fromkeys(str(h).strip() for h in host_ids if str(h).strip()))
    unique_serials = list(dict.fromkeys(str(s).strip() for s in serials if str(s).strip()))
    if not unique_hosts and not unique_serials:
        raise ValueError("at least one host_id or serial filter is required")
    if len(unique_hosts) + len(unique_serials) > int(max_items):
        raise ValueError(
            f"filter selector count {len(unique_hosts) + len(unique_serials)} exceeds hard limit {max_items}"
        )
    active_bus = _require_nats_bus(bus)

    async def _read_host(host_id: str) -> Optional[HostPresenceOut]:
        try:
            raw = await active_bus.kv_get(presence_bucket, host_presence_key(host_id))
        except (NatsBusError, ServiceUnavailable):
            raise
        except Exception:
            logger.debug("v2_fleet_kv_read_host_failed host_id=%s", host_id, exc_info=True)
            return None
        if not raw:
            return None
        try:
            proto = agent_v2_pb2.HostTelemetrySnapshot()
            proto.ParseFromString(raw)
        except Exception:
            logger.debug("v2_fleet_kv_parse_host_failed host_id=%s", host_id, exc_info=True)
            return None
        devices = [
            _device_presence_view_from_proto(d, default_host_id=str(proto.host_id or host_id))
            for d in proto.devices
        ]
        return HostPresenceOut(
            host_id=str(proto.host_id or host_id),
            present=True,
            agent_instance_id=str(proto.agent_instance_id or ""),
            cpu_percent=round(float(proto.cpu_percent), 2),
            memory_percent=round(float(proto.memory_percent), 2),
            hdd_free_gb=int(proto.hdd_free_gb),
            active_jobs=int(proto.active_jobs),
            observed_at_unix_ms=int(proto.observed_at_unix_ms),
            devices=devices,
            capabilities=None,
        )

    async def _read_serial(serial: str) -> Optional[DevicePresenceView]:
        try:
            raw = await active_bus.kv_get(presence_bucket, device_presence_key(serial))
        except (NatsBusError, ServiceUnavailable):
            raise
        except Exception:
            logger.debug("v2_fleet_kv_read_serial_failed serial=%s", serial, exc_info=True)
            return None
        if not raw:
            return None
        try:
            proto = agent_v2_pb2.DeviceTelemetryDelta()
            proto.ParseFromString(raw)
        except Exception:
            logger.debug("v2_fleet_kv_parse_serial_failed serial=%s", serial, exc_info=True)
            return None
        view = _device_presence_view_from_proto(proto)
        if not view.serial:
            view.serial = serial
        return view

    host_results, serial_results = await asyncio.gather(
        asyncio.gather(*(_read_host(h) for h in unique_hosts)),
        asyncio.gather(*(_read_serial(s) for s in unique_serials)),
    )
    hosts: list[HostPresenceOut] = []
    missing_hosts: list[str] = []
    for host_id, item in zip(unique_hosts, host_results, strict=True):
        if item is None:
            missing_hosts.append(host_id)
        else:
            hosts.append(item)
    devices: list[DevicePresenceView] = []
    missing_serials: list[str] = []
    for serial, item in zip(unique_serials, serial_results, strict=True):
        if item is None:
            missing_serials.append(serial)
        else:
            devices.append(item)
    return {
        "hosts": hosts,
        "devices": devices,
        "missing_host_ids": missing_hosts,
        "missing_serials": missing_serials,
    }


async def mark_device_offline_on_kv_expiry(
    serial: str,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    cache: Optional[TelemetryEdgeCache] = None,
    bucket: str = KV_DEVICE_PRESENCE,
    expired_revision: Optional[int] = None,
) -> bool:
    """响应 NATS KV ``device_presence`` TTL 过期事件，异步标记设备 OFFLINE（ADR-0074 D3.3）。

    内置迟到 DEL/PURGE 与新 PUT 交错竞态守卫：标记前及持有 PG ``FOR UPDATE`` 行锁后
    均复验 KV 是否已出现更新的存活写入，避免将刚恢复上报的设备误写成 OFFLINE。
    """
    edge_cache = cache if cache is not None else _edge_cache

    if await _kv_device_is_live(bus, bucket=bucket, serial=serial, expired_revision=expired_revision):
        logger.debug(
            "v2_kv_expiry_ignored_fresh_put serial=%s expired_rev=%s",
            serial,
            expired_revision,
        )
        return False

    flipped = False
    affected_host_id: Optional[str] = None
    async with session_factory() as session:
        device = (
            await session.execute(
                select(Device).where(Device.serial == serial).with_for_update()
            )
        ).scalar_one_or_none()
        if device is not None and not (
            device.status == "OFFLINE"
            and device.adb_connected is False
            and device.adb_state == "offline"
        ):
            # 行锁内二次复验 KV，闭合锁前到加锁间的微小竞态窗口
            if await _kv_device_is_live(
                bus,
                bucket=bucket,
                serial=serial,
                expired_revision=expired_revision,
            ):
                await session.rollback()
                return False
            affected_host_id = str(device.host_id) if device.host_id else None
            device.status = "OFFLINE"
            device.adb_connected = False
            device.adb_state = "offline"
            await session.commit()
            flipped = True

    if flipped:
        edge_cache.mark_device_offline(serial)
        if bus is not None and bus.is_connected:
            if affected_host_id:
                cached_host = edge_cache.get(affected_host_id)
                if cached_host is None:
                    cached_host = await _load_pg_confirmed_state(bus, affected_host_id)
                    if cached_host is not None:
                        edge_cache.put(cached_host)
                        edge_cache.mark_device_offline(serial)
                        cached_host = edge_cache.get(affected_host_id)
                if cached_host is not None:
                    await _save_pg_confirmed_state(bus, cached_host)
            await bus.publish_core(
                f"stp.events.presence.device_offline.{encode_kv_segment(serial)}",
                serial.encode("utf-8"),
            )
        if is_ws_v2_enabled():
            await _emit_fleet_ui_event_best_effort(
                ROOM_FLEET_DEVICES,
                "v2.device.offline_edge",
                {
                    "serial": serial,
                    "host_id": affected_host_id or "",
                    "reason": "kv_ttl_expired",
                    "expired_revision": int(expired_revision) if expired_revision is not None else 0,
                },
            )
    return flipped


async def reconcile_offline_devices_against_kv_snapshot(
    live_serials: set[str],
    *,
    bus: NatsBus,
    bucket: str = KV_DEVICE_PRESENCE,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    cache: Optional[TelemetryEdgeCache] = None,
) -> int:
    """Watcher 启动/重连对账：收敛 watcher 不可用窗口内已过期的 V2 纳管设备离线态。

    仅对已由 V2 纳管（存在 ``pgsync.*`` / ``host.*`` 能力登记或缓存记录）的主机做差集对账，
    不误伤过渡期内仍走 V1 心跳的主机设备。
    """
    edge_cache = cache if cache is not None else _edge_cache
    v2_host_ids = set(edge_cache.host_ids())
    for key in await bus.kv_keys(KV_HOST_CAPABILITIES):
        if key.startswith("pgsync."):
            v2_host_ids.add(decode_kv_segment(key[7:]))
        elif key.startswith("host."):
            v2_host_ids.add(decode_kv_segment(key[5:]))
    if not v2_host_ids:
        return 0

    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Device.serial).where(
                    Device.host_id.in_(sorted(v2_host_ids)),
                    or_(Device.status != "OFFLINE", Device.adb_connected.is_(True)),
                )
            )
        ).scalars().all()

    flipped = 0
    for serial in sorted(rows):
        if serial in live_serials:
            continue
        if await mark_device_offline_on_kv_expiry(
            str(serial),
            session_factory=session_factory,
            bus=bus,
            cache=edge_cache,
            bucket=bucket,
        ):
            flipped += 1
    return flipped


class DevicePresenceWatcher:
    """监听 NATS KV ``device_presence`` 的 ``dev.*`` TTL 过期事件，取代定时扫库 watchdog。"""

    def __init__(
        self,
        *,
        bus: Optional[NatsBus] = None,
        session_factory: Callable[[], Any] = AsyncSessionLocal,
        cache: Optional[TelemetryEdgeCache] = None,
        bucket: str = KV_DEVICE_PRESENCE,
        reconcile_on_start: bool = True,
    ) -> None:
        self._bus = bus
        self._session_factory = session_factory
        self._cache = cache if cache is not None else _edge_cache
        self._bucket = bucket
        self._reconcile_on_start = reconcile_on_start
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self._task = asyncio.create_task(self._watch_loop(), name="v2-device-presence-watcher")

    async def wait_ready(self, *, timeout: float = 5.0) -> None:
        """等待 ``kv.watch("dev.*")`` 订阅就绪并完成初始快照对账。"""
        await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                bus = self._bus or get_nats_bus()
                kv = await bus.get_kv(self._bucket)
                # nats-py==2.17.0 KeyValue.watch 使用 DeliverPolicy.LAST_PER_SUBJECT，
                # 先重放当前最新条目（含未过期的 DEL/PURGE 标记），随后发射 None 表示初始快照结束。
                watcher = await kv.watch("dev.*")
                initial_sync_done = False
                live_serials_at_snapshot: set[str] = set()
                live_entries_at_snapshot: dict[str, tuple[bytes, int]] = {}
                try:
                    async for entry in watcher:
                        if self._stop_event.is_set():
                            break
                        if entry is None:
                            if not initial_sync_done:
                                initial_sync_done = True
                                if self._reconcile_on_start:
                                    await reconcile_offline_devices_against_kv_snapshot(
                                        live_serials_at_snapshot,
                                        bus=bus,
                                        bucket=self._bucket,
                                        session_factory=self._session_factory,
                                        cache=self._cache,
                                    )
                                    for snap_serial, (snap_raw, snap_rev) in sorted(
                                        live_entries_at_snapshot.items()
                                    ):
                                        if self._stop_event.is_set():
                                            break
                                        await reconcile_device_presence_put(
                                            snap_serial,
                                            snap_raw,
                                            bus=bus,
                                            session_factory=self._session_factory,
                                            cache=self._cache,
                                            bucket=self._bucket,
                                            put_revision=snap_rev,
                                            emit_ui_event=_emit_fleet_ui_event_best_effort,
                                        )
                                live_serials_at_snapshot.clear()
                                live_entries_at_snapshot.clear()
                                self._ready_event.set()
                            continue
                        if not entry.key.startswith("dev."):
                            continue
                        serial = decode_kv_segment(entry.key[4:])
                        if entry.operation in ("DEL", "PURGE"):
                            live_serials_at_snapshot.discard(serial)
                            live_entries_at_snapshot.pop(serial, None)
                            await mark_device_offline_on_kv_expiry(
                                serial,
                                session_factory=self._session_factory,
                                bus=bus,
                                cache=self._cache,
                                bucket=self._bucket,
                                expired_revision=int(entry.revision),
                            )
                        elif not initial_sync_done:
                            live_serials_at_snapshot.add(serial)
                            live_entries_at_snapshot[serial] = (
                                bytes(entry.value or b""),
                                int(entry.revision),
                            )
                        else:
                            await reconcile_device_presence_put(
                                serial,
                                bytes(entry.value or b""),
                                bus=bus,
                                session_factory=self._session_factory,
                                cache=self._cache,
                                bucket=self._bucket,
                                put_revision=int(entry.revision),
                                emit_ui_event=_emit_fleet_ui_event_best_effort,
                            )
                finally:
                    await watcher.stop()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("v2_device_presence_watcher_error_retrying", exc_info=True)
                await asyncio.sleep(2.0)


_presence_watcher: Optional[DevicePresenceWatcher] = None


async def start_presence_watcher() -> Optional[DevicePresenceWatcher]:
    global _presence_watcher
    if not is_telemetry_kv_enabled() or not is_nats_ready():
        return None
    if _presence_watcher is None:
        _presence_watcher = DevicePresenceWatcher()
    await _presence_watcher.start()
    return _presence_watcher


async def stop_presence_watcher() -> None:
    global _presence_watcher
    watcher = _presence_watcher
    _presence_watcher = None
    if watcher is not None:
        await watcher.stop()


def get_presence_watcher() -> Optional[DevicePresenceWatcher]:
    """只读返回模块级 DevicePresenceWatcher 单例（供监控健康聚合）。"""
    return _presence_watcher


def get_presence_watcher_status() -> dict[str, Any]:
    watcher = _presence_watcher
    return {
        "enabled": bool(is_telemetry_kv_enabled()),
        "running": bool(watcher is not None and watcher.is_running),
    }
