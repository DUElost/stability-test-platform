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
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
from typing import Any, Callable, Optional

from sqlalchemy import select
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
from backend.core.settings.v2_infra import get_telemetry_admission_v2_settings
from backend.models.device_lease import DeviceLease
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.services.agent_host_heartbeat import _suggested_heartbeat_interval
from backend.services.device_return import is_debt_lease
from backend.services.errors import ServiceUnavailable

logger = logging.getLogger(__name__)

_SAFE_KV_CHAR_RE = re.compile(r"^[A-Za-z0-9_-]$")
_KV_HEX_ESCAPE_RE = re.compile(r"=([0-9A-Fa-f]{2})")

_PLATFORM_TO_PROTO: dict[str, int] = {
    "MTK": agent_v2_pb2.DEVICE_PLATFORM_MTK,
    "UNISOC": agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
    "SPRD": agent_v2_pb2.DEVICE_PLATFORM_UNISOC,
    "OTHER": agent_v2_pb2.DEVICE_PLATFORM_OTHER,
    "QCOM": agent_v2_pb2.DEVICE_PLATFORM_OTHER,
}
_PROTO_TO_PLATFORM: dict[int, str] = {
    agent_v2_pb2.DEVICE_PLATFORM_UNSPECIFIED: "",
    agent_v2_pb2.DEVICE_PLATFORM_MTK: "MTK",
    agent_v2_pb2.DEVICE_PLATFORM_UNISOC: "UNISOC",
    agent_v2_pb2.DEVICE_PLATFORM_OTHER: "OTHER",
}


def encode_kv_segment(raw: str) -> str:
    """将 host_id / serial 无损编码为单段合法 NATS KV 键（允许 Wi-Fi ADB 冒号与点号）。"""
    out: list[str] = []
    for ch in raw:
        if _SAFE_KV_CHAR_RE.match(ch):
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append(f"={b:02X}")
    return "".join(out) or "_"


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


def device_presence_key(serial: str) -> str:
    return f"dev.{encode_kv_segment(serial)}"


def host_capabilities_key(host_id: str) -> str:
    return f"host.{encode_kv_segment(host_id)}"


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


def _proto_to_platform_str(val: int) -> str:
    return _PROTO_TO_PLATFORM.get(val, "")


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


@dataclass(frozen=True)
class DeviceStructuralState:
    """决定是否触发 PG 写事务的设备结构性指纹（不含高频电量/温度/磁盘波动）。"""

    host_id: str
    adb_state: str
    adb_connected: bool
    model: str
    product: str
    platform: str
    build_version: str
    usb_path: str


@dataclass(frozen=True)
class HostStructuralState:
    """决定是否触发 PG 写事务的主机结构性指纹。"""

    host_id: str
    status: str
    agent_instance_id: str
    devices: dict[str, DeviceStructuralState]
    last_pg_sync_unix_ms: int


class TelemetryEdgeCache:
    """进程内结构性态缓存（缓存未命中时从 NATS KV 重建，避免滚动重启写库风暴）。"""

    def __init__(self) -> None:
        self._hosts: dict[str, HostStructuralState] = {}

    def get(self, host_id: str) -> Optional[HostStructuralState]:
        return self._hosts.get(host_id)

    def put(self, state: HostStructuralState) -> None:
        self._hosts[state.host_id] = state

    def mark_device_offline(self, serial: str) -> None:
        for host_id, st in list(self._hosts.items()):
            dev = st.devices.get(serial)
            if dev is not None and (dev.adb_connected or dev.adb_state != "offline"):
                updated = dict(st.devices)
                updated[serial] = DeviceStructuralState(
                    host_id=dev.host_id,
                    adb_state="offline",
                    adb_connected=False,
                    model=dev.model,
                    product=dev.product,
                    platform=dev.platform,
                    build_version=dev.build_version,
                    usb_path=dev.usb_path,
                )
                self._hosts[host_id] = HostStructuralState(
                    host_id=st.host_id,
                    status=st.status,
                    agent_instance_id=st.agent_instance_id,
                    devices=updated,
                    last_pg_sync_unix_ms=st.last_pg_sync_unix_ms,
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


def _structural_from_kv_proto(
    proto: agent_v2_pb2.HostTelemetrySnapshot,
) -> HostStructuralState:
    devices: dict[str, DeviceStructuralState] = {}
    for d in proto.devices:
        adb_connected = d.adb_state == "device"
        devices[d.serial] = DeviceStructuralState(
            host_id=d.host_id or proto.host_id,
            adb_state=d.adb_state,
            adb_connected=adb_connected,
            model=d.model,
            product=d.product,
            platform=_proto_to_platform_str(d.platform),
            build_version=d.build_version,
            usb_path=d.usb_path,
        )
    return HostStructuralState(
        host_id=proto.host_id,
        status="ONLINE",
        agent_instance_id=proto.agent_instance_id,
        devices=devices,
        last_pg_sync_unix_ms=proto.observed_at_unix_ms,
    )


def detect_telemetry_edges(
    prev: Optional[HostStructuralState],
    req: V2HeartbeatRequest,
    *,
    now_ms: int,
    pg_fallback_interval_seconds: int,
) -> tuple[list[str], set[str], set[str]]:
    """对比上一拍结构性状态，返回 ``(edge_reasons, changed_serials, missing_serials)``。"""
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

    return edges, changed_serials, missing_serials


async def _persist_edges_to_pg(
    session: AsyncSession,
    req: V2HeartbeatRequest,
    *,
    now: datetime,
    changed_serials: set[str],
    missing_serials: set[str],
) -> None:
    """短异步事务：仅将结构性边沿变化落盘至 PostgreSQL（遵循 #3856 / ADR-0038 / #73）。"""
    host = await session.get(Host, req.host_id)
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
        host.status = req.status
        host.last_heartbeat = now
        if req.agent_instance_id:
            host.last_agent_instance_id = req.agent_instance_id
        if req.capabilities is not None:
            host.agent_capabilities = sorted(set(req.capabilities.capabilities))
            host.agent_capabilities_reported_at = now
            host.agent_capabilities_instance_id = req.agent_instance_id or None

    dev_map_in = {d.serial: d for d in req.devices}
    target_serials = sorted(changed_serials | missing_serials)
    if not target_serials:
        await session.commit()
        return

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

    for serial in sorted(changed_serials):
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
                continue

        device.host_id = req.host_id
        if dev_in.model:
            device.model = dev_in.model
        if dev_in.product:
            device.product = dev_in.product
        # #73：不让 UNKNOWN 抹掉已判定的 SoC 平台
        reported_platform = (dev_in.platform or "").strip().upper()
        if reported_platform and (reported_platform != "UNKNOWN" or not device.platform):
            device.platform = reported_platform
        if dev_in.build_version:
            device.build_display_id = dev_in.build_version
        device.adb_state = dev_in.adb_state
        device.adb_connected = bool(dev_in.adb_connected)
        device.last_seen = now
        device.status = _derive_device_business_status(
            adb_state=dev_in.adb_state,
            adb_connected=bool(dev_in.adb_connected),
            has_active_lease=active_lease is not None,
        )

    for serial in sorted(missing_serials):
        device = existing_by_serial.get(serial)
        if device is None or device.host_id != req.host_id:
            continue
        device.status = "OFFLINE"
        device.adb_connected = False
        device.adb_state = "offline"

    await session.commit()


def _derive_device_business_status(
    *,
    adb_state: str,
    adb_connected: bool,
    has_active_lease: bool,
) -> str:
    if adb_state not in ("device", "offline", "unknown", "", None) and not adb_connected:
        return "ERROR"
    if not adb_connected:
        return "OFFLINE"
    if has_active_lease:
        return "BUSY"
    return "ONLINE"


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


async def ingest_host_telemetry_v2(
    req: V2HeartbeatRequest,
    *,
    bus: Optional[NatsBus] = None,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    cache: Optional[TelemetryEdgeCache] = None,
    now: Optional[datetime] = None,
) -> V2HeartbeatOut:
    """V2 心跳主入口：全量瞬时遥测写 NATS KV，仅结构性边沿触发异步 PG 短事务。"""
    active_bus = _require_nats_bus(bus)
    edge_cache = cache if cache is not None else _edge_cache
    ts = now or datetime.now(timezone.utc)
    now_ms = int(ts.timestamp() * 1000)

    # 1) 取上一拍结构态：进程缓存未命中时回查 NATS KV，防止控制面滚动重启引发全网写库风暴
    prev = edge_cache.get(req.host_id)
    h_key = host_presence_key(req.host_id)
    if prev is None:
        raw_prev = await active_bus.kv_get(KV_DEVICE_PRESENCE, h_key)
        if raw_prev:
            prev_proto = agent_v2_pb2.HostTelemetrySnapshot()
            prev_proto.ParseFromString(raw_prev)
            prev = _structural_from_kv_proto(prev_proto)

    # 2) 并发写入 NATS KV（host + 全部 devices；TTL 由 bucket 统一驱动离线检测）
    host_proto = _build_host_proto(req, now_ms)
    kv_writes = [
        active_bus.kv_put(KV_DEVICE_PRESENCE, h_key, host_proto.SerializeToString()),
        *(
            active_bus.kv_put(
                KV_DEVICE_PRESENCE,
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
    last_pg_sync_ms = prev.last_pg_sync_unix_ms if prev is not None else now_ms
    if edges:
        async with session_factory() as session:
            await _persist_edges_to_pg(
                session,
                req,
                now=ts,
                changed_serials=changed_serials,
                missing_serials=missing_serials,
            )
        pg_write_performed = True
        last_pg_sync_ms = now_ms
        # 向 NATS 核心总线发布轻量状态边事件供 WS EventHub 扇出
        await active_bus.publish_core(
            f"stp.events.presence.host.{encode_kv_segment(req.host_id)}",
            host_proto.SerializeToString(),
        )

    edge_cache.put(
        HostStructuralState(
            host_id=req.host_id,
            status=req.status,
            agent_instance_id=req.agent_instance_id,
            devices=_structural_from_request(req),
            last_pg_sync_unix_ms=last_pg_sync_ms,
        )
    )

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
) -> HostPresenceOut:
    """直接从 NATS KV 读取主机与设备实时在线快照（零 PG 查询）。"""
    active_bus = _require_nats_bus(bus)
    raw = await active_bus.kv_get(KV_DEVICE_PRESENCE, host_presence_key(host_id))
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


async def mark_device_offline_on_kv_expiry(
    serial: str,
    *,
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    bus: Optional[NatsBus] = None,
    cache: Optional[TelemetryEdgeCache] = None,
) -> bool:
    """响应 NATS KV ``device_presence`` TTL 过期事件，异步标记设备 OFFLINE（ADR-0074 D3.3）。"""
    edge_cache = cache if cache is not None else _edge_cache
    edge_cache.mark_device_offline(serial)

    flipped = False
    async with session_factory() as session:
        device = (
            await session.execute(select(Device).where(Device.serial == serial))
        ).scalar_one_or_none()
        if device is not None and not (
            device.status == "OFFLINE"
            and device.adb_connected is False
            and device.adb_state == "offline"
        ):
            device.status = "OFFLINE"
            device.adb_connected = False
            device.adb_state = "offline"
            await session.commit()
            flipped = True

    if flipped and bus is not None and bus.is_connected:
        await bus.publish_core(
            f"stp.events.presence.device_offline.{encode_kv_segment(serial)}",
            serial.encode("utf-8"),
        )
    return flipped


class DevicePresenceWatcher:
    """监听 NATS KV ``device_presence`` 的 ``dev.*`` TTL 过期事件，取代定时扫库 watchdog。"""

    def __init__(
        self,
        *,
        bus: Optional[NatsBus] = None,
        session_factory: Callable[[], Any] = AsyncSessionLocal,
        cache: Optional[TelemetryEdgeCache] = None,
    ) -> None:
        self._bus = bus
        self._session_factory = session_factory
        self._cache = cache if cache is not None else _edge_cache
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._watch_loop(), name="v2-device-presence-watcher")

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
                kv = await bus.get_kv(KV_DEVICE_PRESENCE)
                watcher = await kv.watch("dev.*", updates_only=True)
                try:
                    async for entry in watcher:
                        if self._stop_event.is_set():
                            break
                        if entry is None:
                            continue
                        if entry.operation in ("DEL", "PURGE") and entry.key.startswith("dev."):
                            serial = decode_kv_segment(entry.key[4:])
                            await mark_device_offline_on_kv_expiry(
                                serial,
                                session_factory=self._session_factory,
                                bus=bus,
                                cache=self._cache,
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
