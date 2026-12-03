"""设备页批量静音 / 取消静音（复用脚本库 ``device_silence``）。

控制面选取最新已启用的 ``device_silence`` 版本，按 ``host_id`` 分组并经白名单
Agent control ``set_device_silence`` 并发执行；BUSY 设备仍下发（Monkey 长稳现场
需要静音）。Agent 按 ADR-0051 包身份解析并拉起同一脚本包。
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from typing import List, Sequence

from sqlalchemy.orm import Session, joinedload

from backend.api.schemas.device import (
    BulkSilenceDeviceResult,
    BulkSilenceOut,
)
from backend.models.host import Device, Host
from backend.models.script import Script
from backend.realtime.socketio_server import (
    AgentNotConnectedError,
    AgentRpcError,
    call_agent_rpc,
)
from backend.services.errors import Conflict, NotFound
from backend.services.script_retirement import version_key

logger = logging.getLogger(__name__)

_DEVICE_SILENCE_SCRIPT_NAME = "device_silence"
_AGENT_PARALLEL_WORKERS = 8


def _rpc_timeout_seconds(serial_count: int) -> float:
    batches = max(1, math.ceil(serial_count / _AGENT_PARALLEL_WORKERS))
    return float(max(60, min(300, batches * 95 + 15)))


def _resolve_active_device_silence_script(db: Session) -> Script:
    candidates = (
        db.query(Script)
        .filter(
            Script.name == _DEVICE_SILENCE_SCRIPT_NAME,
            Script.is_active.is_(True),
        )
        .all()
    )
    if not candidates:
        raise Conflict(
            {
                "code": "DEVICE_SILENCE_SCRIPT_NOT_FOUND",
                "message": (
                    "脚本库中未找到已启用的 device_silence 脚本，"
                    "请先在脚本管理页扫描并启用该脚本"
                ),
            }
        )

    chosen = max(
        candidates,
        key=lambda row: (bool(row.package_sha256), version_key(row.version)),
    )
    if not chosen.package_sha256:
        raise Conflict(
            {
                "code": "DEVICE_SILENCE_SCRIPT_UNPACKAGED",
                "message": (
                    f"脚本 device_silence@{chosen.version} 尚未登记包校验，"
                    "请先在脚本管理页执行扫描"
                ),
            }
        )
    return chosen


async def _dispatch_host_silence(
    host_id: str,
    host_devices: List[Device],
    *,
    script_payload: dict,
    step_params: dict,
) -> List[BulkSilenceDeviceResult]:
    serials = [d.serial for d in host_devices]
    serial_to_device = {d.serial: d for d in host_devices}
    results: List[BulkSilenceDeviceResult] = []
    try:
        ack = await call_agent_rpc(
            host_id,
            "control",
            {
                "command": "set_device_silence",
                "payload": {
                    "serials": serials,
                    "script": script_payload,
                    "params": step_params,
                },
            },
            timeout=_rpc_timeout_seconds(len(serials)),
        )
    except AgentNotConnectedError:
        return [
            BulkSilenceDeviceResult(
                device_id=device.id,
                serial=device.serial,
                status="failed",
                error="agent not connected",
            )
            for device in host_devices
        ]
    except AgentRpcError as exc:
        return [
            BulkSilenceDeviceResult(
                device_id=device.id,
                serial=device.serial,
                status="failed",
                error=f"agent rpc failed: {exc}",
            )
            for device in host_devices
        ]

    if not isinstance(ack, dict) or not ack.get("ok"):
        err = (
            (ack.get("error") if isinstance(ack, dict) else None)
            or "agent rejected"
        )
        return [
            BulkSilenceDeviceResult(
                device_id=device.id,
                serial=device.serial,
                status="failed",
                error=str(err)[:200],
            )
            for device in host_devices
        ]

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
                BulkSilenceDeviceResult(
                    device_id=device.id,
                    serial=serial,
                    status="ok",
                )
            )
        else:
            results.append(
                BulkSilenceDeviceResult(
                    device_id=device.id,
                    serial=serial,
                    status="failed",
                    error=str(row.get("error") or "device_silence failed")[:200],
                )
            )

    for serial, device in serial_to_device.items():
        if serial not in seen:
            results.append(
                BulkSilenceDeviceResult(
                    device_id=device.id,
                    serial=serial,
                    status="failed",
                    error="missing agent result",
                )
            )
    return results


async def bulk_set_device_silence(
    db: Session,
    *,
    device_ids: Sequence[int],
    enabled: bool,
) -> BulkSilenceOut:
    """Group selected devices by host and RPC ``set_device_silence`` concurrently."""
    devices = (
        db.query(Device)
        .options(joinedload(Device.host))
        .filter(Device.id.in_(list(device_ids)))
        .all()
    )
    if len(devices) != len(set(device_ids)):
        raise NotFound("one or more devices not found")

    script = _resolve_active_device_silence_script(db)
    script_payload = {
        "name": script.name,
        "version": script.version,
        "script_type": script.script_type,
        "nfs_path": script.nfs_path,
        "package_sha256": script.package_sha256,
    }
    step_params = dict(script.default_params or {})
    step_params["enabled"] = enabled

    results: List[BulkSilenceDeviceResult] = []
    by_host: dict[str, list[Device]] = defaultdict(list)

    for device in devices:
        host: Host | None = device.host
        if not device.host_id or host is None:
            results.append(
                BulkSilenceDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="no host",
                )
            )
            continue
        if host.status != "ONLINE":
            results.append(
                BulkSilenceDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="host offline",
                )
            )
            continue
        # BUSY 不跳过：Monkey 长稳等占用态仍需现场静音。
        by_host[device.host_id].append(device)

    if by_host:
        per_host_results = await asyncio.gather(
            *(
                _dispatch_host_silence(
                    host_id,
                    host_devices,
                    script_payload=script_payload,
                    step_params=step_params,
                )
                for host_id, host_devices in by_host.items()
            )
        )
        for batch in per_host_results:
            results.extend(batch)

    ok_n = sum(1 for r in results if r.status == "ok")
    failed_n = sum(1 for r in results if r.status == "failed")
    skipped_n = sum(1 for r in results if r.status == "skipped")
    logger.info(
        "bulk_silence script_version=%s enabled=%s ok=%d failed=%d skipped=%d",
        script.version,
        enabled,
        ok_n,
        failed_n,
        skipped_n,
    )
    return BulkSilenceOut(
        enabled=enabled,
        script_version=script.version,
        ok=ok_n,
        failed=failed_n,
        skipped=skipped_n,
        results=results,
    )
