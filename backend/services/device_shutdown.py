"""设备页批量快捷设备关机（``adb shell setprop sys.powerctl shutdown``）。

按 ``host_id`` 分组并发调用 Agent 白名单 control ``shutdown_devices``；
无 host / host 离线 / 设备 BUSY（测试中）计入 skipped，Agent 未连或执行失败计入 failed。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from typing import List, Sequence

from sqlalchemy.orm import Session, joinedload

from backend.api.schemas.device import (
    BulkShutdownDeviceResult,
    BulkShutdownOut,
)
from backend.models.host import Device, Host
from backend.realtime.socketio_server import (
    AgentNotConnectedError,
    AgentRpcError,
    call_agent_rpc,
)
from backend.services.errors import NotFound

logger = logging.getLogger(__name__)

_AGENT_PARALLEL_WORKERS = 8


def _rpc_timeout_seconds(serial_count: int) -> float:
    batches = max(1, math.ceil(serial_count / _AGENT_PARALLEL_WORKERS))
    return float(max(30, min(120, batches * 20 + 10)))


def _fail_host_devices(
    host_devices: List[Device],
    error: str,
) -> List[BulkShutdownDeviceResult]:
    return [
        BulkShutdownDeviceResult(
            device_id=device.id,
            serial=device.serial,
            status="failed",
            error=error[:200],
        )
        for device in host_devices
    ]


async def _dispatch_host_shutdown(
    host_id: str,
    host_devices: List[Device],
) -> List[BulkShutdownDeviceResult]:
    serials = [d.serial for d in host_devices]
    serial_to_device = {d.serial: d for d in host_devices}
    results: List[BulkShutdownDeviceResult] = []
    try:
        ack = await call_agent_rpc(
            host_id,
            "control",
            {
                "command": "shutdown_devices",
                "payload": {"serials": serials},
            },
            timeout=_rpc_timeout_seconds(len(serials)),
        )
    except AgentNotConnectedError:
        return _fail_host_devices(host_devices, "agent not connected")
    except AgentRpcError as exc:
        return _fail_host_devices(host_devices, f"agent rpc failed: {exc}")

    if not isinstance(ack, dict) or not ack.get("ok"):
        err = (
            (ack.get("error") if isinstance(ack, dict) else None)
            or "agent rejected"
        )
        return _fail_host_devices(host_devices, str(err))

    ack_results = ack.get("results") or []
    seen: set[str] = set()
    for row in ack_results:
        if not isinstance(row, dict):
            continue
        serial = row.get("serial")
        if not isinstance(serial, str) or serial not in serial_to_device:
            continue
        seen.add(serial)
        device = serial_to_device[serial]
        if row.get("ok"):
            results.append(
                BulkShutdownDeviceResult(
                    device_id=device.id,
                    serial=serial,
                    status="ok",
                )
            )
        else:
            results.append(
                BulkShutdownDeviceResult(
                    device_id=device.id,
                    serial=serial,
                    status="failed",
                    error=str(row.get("error") or "shutdown failed")[:200],
                )
            )

    for serial, device in serial_to_device.items():
        if serial not in seen:
            results.append(
                BulkShutdownDeviceResult(
                    device_id=device.id,
                    serial=serial,
                    status="failed",
                    error="missing agent result",
                )
            )
    return results


async def bulk_shutdown_devices(
    db: Session,
    *,
    device_ids: Sequence[int],
) -> BulkShutdownOut:
    """Group selected idle devices by host and RPC ``shutdown_devices`` concurrently."""
    devices = (
        db.query(Device)
        .options(joinedload(Device.host))
        .filter(Device.id.in_(list(device_ids)))
        .all()
    )
    if len(devices) != len(set(device_ids)):
        raise NotFound("one or more devices not found")

    results: List[BulkShutdownDeviceResult] = []
    by_host: dict[str, list[Device]] = defaultdict(list)

    for device in devices:
        host: Host | None = device.host
        if not device.host_id or host is None:
            results.append(
                BulkShutdownDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="no host",
                )
            )
            continue
        if host.status != "ONLINE":
            results.append(
                BulkShutdownDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="host offline",
                )
            )
            continue
        if device.status == "BUSY":
            results.append(
                BulkShutdownDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="device busy",
                )
            )
            continue
        by_host[device.host_id].append(device)

    if by_host:
        per_host_results = await asyncio.gather(
            *(
                _dispatch_host_shutdown(host_id, host_devices)
                for host_id, host_devices in by_host.items()
            )
        )
        for batch in per_host_results:
            results.extend(batch)

    ok_n = sum(1 for r in results if r.status == "ok")
    failed_n = sum(1 for r in results if r.status == "failed")
    skipped_n = sum(1 for r in results if r.status == "skipped")
    logger.info(
        "bulk_shutdown ok=%d failed=%d skipped=%d",
        ok_n,
        failed_n,
        skipped_n,
    )
    return BulkShutdownOut(
        ok=ok_n,
        failed=failed_n,
        skipped=skipped_n,
        results=results,
    )
