"""V2 设备在线态 KV ``PUT`` 边沿对账与共享结构态原语（ADR-0074 D3 / #4796）。

架构边界：
- 位于 ``backend.services`` 层（不依赖 fastapi/starlette，遵循 ``.importlinter`` C1/C2）；
- 与 ``telemetry_kv.py`` 保持严格单向依赖（``telemetry_kv -> telemetry_kv_presence``，遵循 C5 无环）；
- 全部 DB 写路径仅经 ``AsyncSessionLocal`` 执行短事务（严禁引入同步 DB）；
- 稳态高频心跳命中进程内 ``TelemetryEdgeCache`` 快路径（0 DB 会话、0 SQL、0 KV 写）；
- 冷缓存首次核验或真实状态变更按 ``Host → Device → DeviceLease`` 严格锁序落库，
  加锁前后二次核验 KV，闭合迟到 ``PUT`` 与较新 ``DEL/PURGE`` 交错竞态。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select

from backend.core.database import AsyncSessionLocal
from backend.core.device_serial import is_placeholder_serial
from backend.core.nats_bus import KV_DEVICE_PRESENCE, NatsBus
from backend.core.proto_v2 import agent_v2_pb2
from backend.models.device_lease import DeviceLease
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device, Host
from backend.realtime.event_hub import ROOM_FLEET_DEVICES, is_ws_v2_enabled, publish_ui_event
from backend.services.device_return import is_debt_lease

logger = logging.getLogger(__name__)

_SAFE_KV_CHAR_RE = re.compile(r"^[A-Za-z0-9_-]$")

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
            out.extend(f"={b:02X}" for b in ch.encode("utf-8"))
    return "".join(out) or "_"


def device_presence_key(serial: str) -> str:
    return f"dev.{encode_kv_segment(serial)}"


def _proto_to_platform_str(val: int) -> str:
    return _PROTO_TO_PLATFORM.get(val, "")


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
    return "BUSY" if has_active_lease else "ONLINE"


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


def _parse_device_delta(serial: str, raw_value: bytes) -> Optional[tuple[DeviceStructuralState, int]]:
    """解析 ``DeviceTelemetryDelta`` 并校验序列号与主机身份；毒丸或异常返回 ``None``。"""
    expected_serial = (serial or "").strip()
    if not expected_serial or not raw_value or not isinstance(raw_value, (bytes, bytearray)):
        return None
    delta = agent_v2_pb2.DeviceTelemetryDelta()
    try:
        delta.ParseFromString(bytes(raw_value))
    except Exception:  # noqa: BLE001 — 毒丸字节不得击穿 watcher 循环
        logger.debug("v2_kv_put_parse_failed serial=%s", expected_serial, exc_info=True)
        return None

    effective_serial = (delta.serial or "").strip() or expected_serial
    host_id = (delta.host_id or "").strip()
    adb_state = (delta.adb_state or "").strip()
    if not host_id or effective_serial != expected_serial:
        logger.debug(
            "v2_kv_put_invalid_identity key_serial=%s delta_serial=%s host_id=%s",
            expected_serial, delta.serial, delta.host_id,
        )
        return None

    # DeviceTelemetryDelta 以 adb_state 为权威在线判定依据：仅 adb_state == "device" 视为已连接。
    state = DeviceStructuralState(
        host_id=host_id, adb_state=adb_state, adb_connected=(adb_state == "device"),
        model=delta.model or "", product=delta.product or "",
        platform=_proto_to_platform_str(delta.platform),
        build_version=delta.build_version or "", usb_path=delta.usb_path or "",
    )
    return state, int(delta.observed_at_unix_ms or 0)


def _device_state_matches_confirmed(cached: DeviceStructuralState, incoming: DeviceStructuralState) -> bool:
    """稳态判等：连接态/主机一致，且非空元数据未偏离已确认态时无需落库。"""
    return (
        cached.host_id == incoming.host_id
        and cached.adb_state == incoming.adb_state
        and cached.adb_connected == incoming.adb_connected
        and not (
            (incoming.model and incoming.model != cached.model)
            or (incoming.product and incoming.product != cached.product)
            or (incoming.platform and incoming.platform != cached.platform)
            or (incoming.build_version and incoming.build_version != cached.build_version)
            or (incoming.usb_path and incoming.usb_path != cached.usb_path)
        )
    )


async def _kv_put_is_still_current(
    bus: Optional[NatsBus],
    *,
    bucket: str,
    serial: str,
    incoming_state: DeviceStructuralState,
    put_revision: Optional[int] = None,
) -> bool:
    """核验 KV 键仍存活且未被更新的删除或异态写入覆盖（闭合迟到 PUT 竞态）。"""
    if bus is None or not getattr(bus, "is_connected", True):
        return False
    key = device_presence_key(serial)
    kv_get_entry = getattr(bus, "kv_get_entry", None)
    if callable(kv_get_entry):
        entry = await kv_get_entry(bucket, key)
        if entry is None:
            return False
        if isinstance(entry, tuple) and len(entry) >= 2:
            current_raw, current_rev = entry[0], int(entry[1])
            current_op = entry[2] if len(entry) >= 3 else None
        else:
            current_raw = getattr(entry, "value", None)
            raw_rev = getattr(entry, "revision", None)
            current_rev = int(raw_rev) if raw_rev is not None else None
            current_op = getattr(entry, "operation", None)
        if current_op in ("DEL", "PURGE") or not current_raw:
            return False
        if put_revision is not None and current_rev is not None and current_rev > int(put_revision):
            parsed_current = _parse_device_delta(serial, current_raw)
            if parsed_current is None or parsed_current[0] != incoming_state:
                return False
        return True
    return bool(await bus.kv_get(bucket, key))


async def _default_emit_ui_event(room: str, event_type: str, payload: dict[str, Any]) -> None:
    if not is_ws_v2_enabled():
        return
    try:
        await publish_ui_event(room, event_type, payload)
    except Exception:  # noqa: BLE001 — best-effort 推送不阻断对账
        logger.debug("v2_fleet_ui_emit_failed room=%s type=%s", room, event_type, exc_info=True)


def _upsert_cache_device(
    cache: Any,
    *,
    host_id: str,
    host_status: str,
    agent_instance_id: str,
    serial: str,
    device_state: DeviceStructuralState,
    last_pg_sync_unix_ms: Optional[int],
) -> HostStructuralState:
    existing = cache.get(host_id)
    devices = dict(existing.devices) if existing is not None else {}
    devices[serial] = device_state
    updated = HostStructuralState(
        host_id=host_id,
        status=host_status,
        agent_instance_id=agent_instance_id or (existing.agent_instance_id if existing else ""),
        devices=devices,
        last_pg_sync_unix_ms=(
            last_pg_sync_unix_ms
            if last_pg_sync_unix_ms is not None
            else (existing.last_pg_sync_unix_ms if existing is not None else 0)
        ),
    )
    cache.put(updated)
    return updated


async def _sync_pgsync_after_commit(
    bus: Optional[NatsBus],
    *,
    host_id: str,
    host_status: str,
    agent_instance_id: str,
    serial: str,
    device_state: DeviceStructuralState,
    migrated_from_host_id: Optional[str],
    now_ms: int,
    fallback_devices: dict[str, DeviceStructuralState],
    load_pg_confirmed_state: Optional[Callable[[NatsBus, str], Awaitable[Optional[HostStructuralState]]]],
    save_pg_confirmed_state: Optional[Callable[[NatsBus, HostStructuralState], Awaitable[None]]],
) -> dict[str, DeviceStructuralState]:
    if (
        bus is None
        or not getattr(bus, "is_connected", True)
        or load_pg_confirmed_state is None
        or save_pg_confirmed_state is None
    ):
        return fallback_devices
    existing = await load_pg_confirmed_state(bus, host_id)
    merged = dict(existing.devices) if existing is not None else {}
    merged[serial] = device_state
    await save_pg_confirmed_state(
        bus,
        HostStructuralState(
            host_id=host_id, status=host_status,
            agent_instance_id=agent_instance_id or (existing.agent_instance_id if existing else ""),
            devices=merged, last_pg_sync_unix_ms=now_ms,
        ),
    )
    if migrated_from_host_id and migrated_from_host_id != host_id:
        old_pgsync = await load_pg_confirmed_state(bus, migrated_from_host_id)
        if old_pgsync is not None and serial in old_pgsync.devices:
            old_devices = dict(old_pgsync.devices)
            old_devices.pop(serial, None)
            await save_pg_confirmed_state(
                bus,
                HostStructuralState(
                    host_id=old_pgsync.host_id, status=old_pgsync.status,
                    agent_instance_id=old_pgsync.agent_instance_id,
                    devices=old_devices, last_pg_sync_unix_ms=now_ms,
                ),
            )
    return merged


async def reconcile_device_presence_put(
    serial: str,
    raw_value: bytes,
    *,
    bus: Optional[NatsBus],
    session_factory: Callable[[], Any] = AsyncSessionLocal,
    cache: Any = None,
    bucket: str = KV_DEVICE_PRESENCE,
    put_revision: Optional[int] = None,
    now: Optional[datetime] = None,
    emit_ui_event: Optional[Callable[[str, str, dict[str, Any]], Awaitable[None]]] = None,
    load_pg_confirmed_state: Optional[Callable[[NatsBus, str], Awaitable[Optional[HostStructuralState]]]] = None,
    save_pg_confirmed_state: Optional[Callable[[NatsBus, HostStructuralState], Awaitable[None]]] = None,
) -> bool:
    """响应 ``device_presence/dev.<serial>`` KV ``PUT`` 事件，按边沿语义异步对账 PG 设备状态。"""
    # ① 反序列化与身份校验（零 DB）
    parsed = _parse_device_delta(serial, raw_value)
    if parsed is None:
        return False
    incoming_state, delta_observed_ms = parsed
    host_id, adb_state, adb_connected = (
        incoming_state.host_id, incoming_state.adb_state, incoming_state.adb_connected,
    )

    # ② 稳态零写放大快路径（ADR-0074 D3）
    if cache is not None:
        cached_host = cache.get(host_id)
        if (
            cached_host is not None
            and cached_host.status != "OFFLINE"
            and serial in cached_host.devices
            and _device_state_matches_confirmed(cached_host.devices[serial], incoming_state)
        ):
            return False

    # ③ 迟到 PUT vs 较新 DEL/PURGE 或异态覆写前置检查
    if not await _kv_put_is_still_current(
        bus, bucket=bucket, serial=serial, incoming_state=incoming_state, put_revision=put_revision,
    ):
        logger.debug("v2_kv_put_ignored_stale_or_deleted serial=%s put_rev=%s", serial, put_revision)
        return False

    ts = now or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    now_ms = int(ts.timestamp() * 1000)

    # ④ 异步短事务落库（严格锁序 Host → Device → DeviceLease）
    pg_written = False
    migrated_from_host_id: Optional[str] = None
    confirmed_host_status = "ONLINE"
    confirmed_host_instance_id = ""
    confirmed_device_state = incoming_state
    final_device_status = _derive_device_business_status(
        adb_state=adb_state, adb_connected=adb_connected, has_active_lease=False,
    )

    async with session_factory() as session:
        host = (
            await session.execute(select(Host).where(Host.id == host_id).with_for_update())
        ).scalar_one_or_none()
        if host is None:
            await session.rollback()
            logger.debug("v2_kv_put_unknown_host_ignored serial=%s host_id=%s", serial, host_id)
            return False

        host_needs_revive = host.status == "OFFLINE" and adb_connected
        confirmed_host_status = "ONLINE" if host_needs_revive else str(host.status or "ONLINE")
        confirmed_host_instance_id = str(host.last_agent_instance_id or "")

        device = (
            await session.execute(select(Device).where(Device.serial == serial).with_for_update())
        ).scalar_one_or_none()

        active_lease: Optional[DeviceLease] = None
        lease_needs_migration = False
        row_diverged = True
        target_platform: Optional[str] = incoming_state.platform or None
        target_model: Optional[str] = incoming_state.model or None
        target_product: Optional[str] = incoming_state.product or None
        target_build: Optional[str] = incoming_state.build_version or None

        if device is not None:
            active_lease = (
                await session.execute(
                    select(DeviceLease)
                    .where(DeviceLease.device_id == device.id, DeviceLease.status == LeaseStatus.ACTIVE.value)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if active_lease is not None and active_lease.host_id != host_id:
                is_maint = active_lease.lease_type == LeaseType.MAINTENANCE.value
                if is_maint and is_debt_lease(active_lease) and not is_placeholder_serial(serial):
                    lease_needs_migration = True
                else:
                    logger.warning(
                        "v2_kv_put_device_host_reassignment_blocked serial=%s reported_host=%s lease_host=%s",
                        serial, host_id, active_lease.host_id,
                    )
                    await session.rollback()
                    return False

            final_device_status = (
                "MAINTENANCE"
                if device.status == "MAINTENANCE"
                else _derive_device_business_status(
                    adb_state=adb_state, adb_connected=adb_connected, has_active_lease=active_lease is not None,
                )
            )
            target_platform = incoming_state.platform or device.platform
            target_model = incoming_state.model or device.model
            target_product = incoming_state.product or device.product
            target_build = incoming_state.build_version or device.build_display_id
            confirmed_device_state = DeviceStructuralState(
                host_id=host_id, adb_state=adb_state, adb_connected=adb_connected,
                model=target_model or "", product=target_product or "",
                platform=target_platform or "", build_version=target_build or "",
                usb_path=incoming_state.usb_path,
            )
            row_diverged = (
                device.host_id != host_id
                or device.status != final_device_status
                or bool(device.adb_connected) != adb_connected
                or (device.adb_state or "") != adb_state
                or device.platform != target_platform
                or device.model != target_model
                or device.product != target_product
                or device.build_display_id != target_build
            )

        if device is not None and not (host_needs_revive or row_diverged or lease_needs_migration):
            await session.rollback()
        else:
            if not await _kv_put_is_still_current(
                bus, bucket=bucket, serial=serial, incoming_state=incoming_state, put_revision=put_revision,
            ):
                await session.rollback()
                return False
            if host_needs_revive:
                host.status = "ONLINE"
                host.last_heartbeat = ts
            if device is None:
                session.add(
                    Device(
                        serial=serial, host_id=host_id, model=target_model, product=target_product,
                        platform=target_platform, build_display_id=target_build,
                        adb_state=adb_state, adb_connected=adb_connected, status=final_device_status, last_seen=ts,
                    )
                )
            else:
                if lease_needs_migration and active_lease is not None:
                    active_lease.host_id = host_id
                if row_diverged:
                    if device.host_id and device.host_id != host_id:
                        migrated_from_host_id = str(device.host_id)
                    device.host_id = host_id
                    device.model = target_model
                    device.product = target_product
                    device.platform = target_platform
                    device.build_display_id = target_build
                    device.adb_state = adb_state
                    device.adb_connected = adb_connected
                    device.status = final_device_status
                    device.last_seen = ts
            await session.commit()
            pg_written = True

    # ⑤ 缓存回温、pgsync 同步与 UI 边沿事件（无写变更时不刷 pgsync / 不发多余 WS 事件）
    updated_cache_host = (
        _upsert_cache_device(
            cache,
            host_id=host_id, host_status=confirmed_host_status,
            agent_instance_id=confirmed_host_instance_id, serial=serial,
            device_state=confirmed_device_state, last_pg_sync_unix_ms=now_ms if pg_written else None,
        )
        if cache is not None
        else None
    )
    if cache is not None and migrated_from_host_id and migrated_from_host_id != host_id:
        cache.remove_device(migrated_from_host_id, serial)

    if not pg_written:
        return False

    persisted_devices = await _sync_pgsync_after_commit(
        bus,
        host_id=host_id, host_status=confirmed_host_status,
        agent_instance_id=confirmed_host_instance_id, serial=serial,
        device_state=confirmed_device_state, migrated_from_host_id=migrated_from_host_id,
        now_ms=now_ms,
        fallback_devices=(
            dict(updated_cache_host.devices) if updated_cache_host is not None else {serial: confirmed_device_state}
        ),
        load_pg_confirmed_state=load_pg_confirmed_state,
        save_pg_confirmed_state=save_pg_confirmed_state,
    )

    emitter = emit_ui_event if emit_ui_event is not None else _default_emit_ui_event
    online_count = sum(
        1 for d in persisted_devices.values() if d.adb_connected and d.adb_state not in ("offline", "unknown", "")
    )
    try:
        await emitter(
            ROOM_FLEET_DEVICES,
            "v2.host.telemetry_edge",
            {
                "host_id": host_id,
                "status": confirmed_host_status,
                "agent_instance_id": confirmed_host_instance_id,
                "serial": serial,
                "device_status": final_device_status,
                "edges": [f"device_presence_put:{serial}:{adb_state}"],
                "device_count": len(persisted_devices),
                "online_device_count": online_count,
                "observed_at_unix_ms": delta_observed_ms or now_ms,
            },
        )
    except Exception:  # noqa: BLE001 — UI 事件回调异常不得拖垮对账返回
        logger.debug("v2_kv_put_ui_emit_failed serial=%s host_id=%s", serial, host_id, exc_info=True)

    return True
