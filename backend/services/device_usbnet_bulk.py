"""设备页批量开关 USB 供网服务（B13-S2：复用 setup_network / teardown_network 脚本包）。"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy.orm import Session, joinedload

from backend.api.schemas.device import (
    BulkUsbNetDeviceResult,
    BulkUsbNetOut,
)
from backend.models.host import Device, Host
from backend.models.network_session import (
    ACTIVE_NETWORK_SESSION_STATUSES,
    DeviceNetworkSession,
)
from backend.models.script import Script
from backend.realtime.socketio_server import (
    AgentNotConnectedError,
    AgentRpcError,
    call_agent_control,
    call_agent_rpc,
)
from backend.services.errors import Conflict, NotFound, ServiceError, UnprocessableEntity
from backend.services.host_maintenance import in_maintenance_window
from backend.services.network_return import (
    report_manual_network_release_sync,
    request_manual_network_release_sync,
)
from backend.services.network_supply import (
    finalize_manual_usbnet_enable_sync,
    reserve_manual_usbnet_session_sync,
)
from backend.services.script_retirement import version_key

logger = logging.getLogger(__name__)

_AGENT_USBNET_WORKERS = 2


def _rpc_timeout_seconds(device_count: int) -> float:
    batches = max(1, math.ceil(device_count / _AGENT_USBNET_WORKERS))
    return float(max(90, min(600, batches * 95 + 20)))


def _service_error_code_msg(exc: ServiceError) -> tuple[str, str]:
    detail = exc.detail
    if isinstance(detail, Mapping):
        return str(detail.get("code") or ""), str(detail.get("message") or str(exc))
    return "", str(detail or exc)


def _resolve_active_packaged_script(db: Session, script_name: str) -> Script:
    candidates = (
        db.query(Script)
        .filter(Script.name == script_name, Script.is_active.is_(True))
        .all()
    )
    if not candidates:
        raise Conflict({
            "code": "USBNET_SCRIPT_NOT_FOUND",
            "message": f"脚本库中未找到已启用的 {script_name} 脚本，请先在脚本管理页扫描并启用该脚本",
        })
    chosen = max(
        candidates,
        key=lambda row: (bool(row.package_sha256), version_key(row.version)),
    )
    if not chosen.package_sha256:
        raise Conflict({
            "code": "USBNET_SCRIPT_UNPACKAGED",
            "message": f"脚本 {script_name}@{chosen.version} 尚未登记包校验，请先在脚本管理页执行扫描",
        })
    return chosen


def _script_descriptor(script: Script) -> dict[str, Any]:
    return {
        "name": script.name,
        "version": script.version,
        "script_type": script.script_type,
        "nfs_path": script.nfs_path,
        "package_sha256": script.package_sha256,
    }


async def _dispatch_host_usbnet_rpc(
    host_id: str,
    *,
    action: str,
    script_payload: dict[str, Any],
    items: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], Optional[str]]:
    """Invoke Agent whitelisted ``bulk_usb_net`` control RPC for one host."""
    try:
        ack = await call_agent_rpc(
            host_id,
            "control",
            {
                "command": "bulk_usb_net",
                "payload": {
                    "action": action,
                    "script": script_payload,
                    "items": items,
                },
            },
            timeout=_rpc_timeout_seconds(len(items)),
        )
    except AgentNotConnectedError:
        return host_id, [], "agent not connected"
    except AgentRpcError as exc:
        return host_id, [], f"agent rpc failed: {exc}"

    if not isinstance(ack, dict) or not ack.get("ok"):
        err = (ack.get("error") if isinstance(ack, dict) else None) or "agent rejected"
        return host_id, [], str(err)[:200]

    ack_rows = ack.get("results")
    if not isinstance(ack_rows, list):
        return host_id, [], "invalid agent results payload"
    return host_id, [r for r in ack_rows if isinstance(r, dict)], None


async def _push_host_usbnet_settlement_confirm(
    host_id: str,
    settled_sessions: list[dict[str, Any]],
) -> None:
    """Best-effort fast-path confirmation so Agent can clear settled RELEASING rows.

    ADR-0066 D5.2: Control plane only emits this AFTER committing DB ``RELEASED``.
    If lost or Agent is restarting, Agent's heartbeat reconciliation replays
    ``release-report`` and clears the matching ``(session_id, generation)`` safely.
    """
    if not settled_sessions:
        return
    try:
        await call_agent_control(
            host_id,
            "usbnet_settlement_confirm",
            payload={"sessions": settled_sessions},
            timeout=3.0,
        )
    except Exception as exc:
        logger.debug(
            "usbnet_settlement_confirm_push_skipped host=%s count=%d err=%s",
            host_id,
            len(settled_sessions),
            exc,
        )


def _reconcile_enable_host_results(
    db: Session,
    *,
    host_id: str,
    items: list[dict[str, Any]],
    ack_rows: list[dict[str, Any]],
    rpc_error: Optional[str],
    settled_out: Optional[list[dict[str, Any]]] = None,
) -> list[BulkUsbNetDeviceResult]:
    out: list[BulkUsbNetDeviceResult] = []
    by_serial = {str(row.get("serial")): row for row in ack_rows if row.get("serial")}

    for item in items:
        serial = str(item["serial"])
        device_id = int(item["device_id"])
        sess_id = int(item["session_id"])
        gen = int(item["generation"])
        row = by_serial.get(serial)

        if rpc_error is not None or row is None:
            err = rpc_error or "missing agent result"
            finalize_manual_usbnet_enable_sync(
                db,
                session_id=sess_id,
                host_id=host_id,
                generation=gen,
                success=False,
                rollback_clean=False,
                error_message=err,
            )
            out.append(BulkUsbNetDeviceResult(
                device_id=device_id,
                serial=serial,
                status="pending_cleanup",
                session_id=sess_id,
                error=f"{err[:160]}（已转待清理）",
            ))
            continue

        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        if row.get("ok") is True:
            assigned_ip = metrics.get("assigned_ip")
            snap_fields = {
                k: metrics[k]
                for k in (
                    "prior_wifi_on",
                    "prior_root_uid",
                    "root_elevated_by_session",
                    "iface",
                    "usb0_default_route",
                    "dns_ok",
                    "http_ok",
                    "target_http_status",
                    "tcp_ok",
                )
                if k in metrics
            }
            finalize_manual_usbnet_enable_sync(
                db,
                session_id=sess_id,
                host_id=host_id,
                generation=gen,
                success=True,
                assigned_ip=str(assigned_ip) if assigned_ip else None,
                prior_network_snapshot=snap_fields or None,
            )
            out.append(BulkUsbNetDeviceResult(
                device_id=device_id,
                serial=serial,
                status="enabled",
                session_id=sess_id,
                assigned_ip=str(assigned_ip) if assigned_ip else None,
                metrics=metrics or None,
            ))
        else:
            err = str(row.get("error") or "setup_network failed")[:200]
            rollback_clean = bool(
                row.get("rollback_clean") is True or metrics.get("rollback_clean") is True
            )
            fail_snap = {
                k: metrics[k]
                for k in ("prior_wifi_on", "prior_root_uid", "root_elevated_by_session", "error_stage")
                if k in metrics
            }
            settled = finalize_manual_usbnet_enable_sync(
                db,
                session_id=sess_id,
                host_id=host_id,
                generation=gen,
                success=False,
                rollback_clean=rollback_clean,
                prior_network_snapshot=fail_snap or None,
                error_message=err,
            )
            if rollback_clean and settled.get("status") == "RELEASED" and settled_out is not None:
                settled_out.append({
                    "session_id": sess_id,
                    "generation": gen,
                    "serial": serial,
                })
            out.append(BulkUsbNetDeviceResult(
                device_id=device_id,
                serial=serial,
                status="failed" if rollback_clean else "pending_cleanup",
                session_id=sess_id,
                error=err if rollback_clean else f"{err[:160]}（回滚未确认，已转待清理）",
                metrics=metrics or None,
            ))
    return out


def _reconcile_disable_host_results(
    db: Session,
    *,
    host_id: str,
    items: list[dict[str, Any]],
    ack_rows: list[dict[str, Any]],
    rpc_error: Optional[str],
    settled_out: Optional[list[dict[str, Any]]] = None,
) -> list[BulkUsbNetDeviceResult]:
    out: list[BulkUsbNetDeviceResult] = []
    by_serial = {str(row.get("serial")): row for row in ack_rows if row.get("serial")}

    for item in items:
        serial = str(item["serial"])
        device_id = int(item["device_id"])
        sess_id = int(item["session_id"])
        gen = int(item["generation"])
        row = by_serial.get(serial)

        if rpc_error is not None or row is None:
            err = rpc_error or "missing agent result"
            # Agent was unreachable: leave session RELEASING so heartbeat finishes release.
            out.append(BulkUsbNetDeviceResult(
                device_id=device_id,
                serial=serial,
                status="pending_cleanup",
                session_id=sess_id,
                error=f"{err[:160]}（已标记待清理）",
            ))
            continue

        evidence = row.get("evidence") if isinstance(row.get("evidence"), dict) else {}
        if "script_name" not in evidence:
            evidence = {**evidence, "script_name": "teardown_network"}
        if "script_version" not in evidence and item.get("script_version"):
            evidence["script_version"] = item["script_version"]

        confirmed = row.get("ok") is True and row.get("disarm_result") == "confirmed"
        if confirmed:
            try:
                rel_res = report_manual_network_release_sync(
                    db,
                    session_id=sess_id,
                    host_id=host_id,
                    generation=gen,
                    confirmed=True,
                    evidence=evidence,
                )
                if rel_res.get("status") == "RELEASED" and settled_out is not None:
                    settled_out.append({
                        "session_id": sess_id,
                        "generation": gen,
                        "serial": serial,
                    })
                out.append(BulkUsbNetDeviceResult(
                    device_id=device_id,
                    serial=serial,
                    status="disabled",
                    session_id=sess_id,
                ))
                continue
            except UnprocessableEntity as exc:
                _, msg = _service_error_code_msg(exc)
                err = msg
            except ServiceError as exc:
                _, msg = _service_error_code_msg(exc)
                out.append(BulkUsbNetDeviceResult(
                    device_id=device_id,
                    serial=serial,
                    status="failed",
                    session_id=sess_id,
                    error=msg[:200],
                ))
                continue
        else:
            err = str(row.get("error") or "teardown_network unconfirmed")[:200]

        report_manual_network_release_sync(
            db,
            session_id=sess_id,
            host_id=host_id,
            generation=gen,
            confirmed=False,
            evidence=evidence or None,
            error_message=err,
        )
        out.append(BulkUsbNetDeviceResult(
            device_id=device_id,
            serial=serial,
            status="pending_cleanup",
            session_id=sess_id,
            error=err,
        ))
    return out


async def bulk_manage_device_usbnet(
    db: Session,
    *,
    device_ids: Sequence[int],
    action: str,
    admin_username: str,
    admin_user_id: Optional[int] = None,
    request: Any = None,
) -> BulkUsbNetOut:
    """Batch enable/disable manual ``usb_net`` on selected ``/devices`` rows."""
    norm_ids = list(dict.fromkeys(int(did) for did in device_ids))
    devices = (
        db.query(Device)
        .options(joinedload(Device.host))
        .filter(Device.id.in_(norm_ids))
        .all()
    )
    if len(devices) != len(norm_ids):
        raise NotFound("one or more devices not found")
    by_id = {d.id: d for d in devices}
    ordered_devices = [by_id[did] for did in norm_ids]

    script_name = "setup_network" if action == "enable" else "teardown_network"
    script = _resolve_active_packaged_script(db, script_name)
    script_payload = _script_descriptor(script)
    default_params = dict(script.default_params or {})

    pre_results: dict[int, BulkUsbNetDeviceResult] = {}
    by_host: dict[str, list[dict[str, Any]]] = defaultdict(list)

    if action == "enable":
        for device in ordered_devices:
            host: Optional[Host] = device.host
            if not device.host_id or host is None or host.retired_at is not None:
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="no host or retired",
                )
                continue
            if host.status != "ONLINE":
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="host offline",
                )
                continue
            if in_maintenance_window(host.maintenance_until):
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="failed",
                    error="主机处于维护窗口",
                )
                continue
            if device.retired_at is not None or device.status == "OFFLINE":
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="device offline or retired",
                )
                continue
            try:
                reserved = reserve_manual_usbnet_session_sync(
                    db,
                    device_id=device.id,
                    admin_username=admin_username,
                    admin_user_id=admin_user_id,
                    request=request,
                )
            except ServiceError as exc:
                code, msg = _service_error_code_msg(exc)
                status = (
                    "in_use"
                    if code in ("DEVICE_BUSY_JOB", "DEVICE_LEASE_CONFLICT")
                    else "failed"
                )
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status=status,
                    error=msg[:200],
                )
                continue

            sess = reserved["session"]
            if reserved.get("already_enabled"):
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="already_enabled",
                    session_id=int(sess["id"]),
                    assigned_ip=sess.get("assigned_ip"),
                )
                continue

            by_host[device.host_id].append({
                "serial": device.serial,
                "device_id": device.id,
                "session_id": int(sess["id"]),
                "generation": int(sess["generation"]),
                "params": {
                    **default_params,
                    "resource_type": "usb_net",
                    "egress": "direct",
                    "required": True,
                },
                "network_session": {
                    "session_id": int(sess["id"]),
                    "generation": int(sess["generation"]),
                    "source": "manual",
                    "resource_pool_id": None,
                    "resource_type": "usb_net",
                    "egress": "direct",
                    "usb_devpath": sess.get("usb_devpath"),
                    "usbnet_grant": sess.get("usbnet_grant"),
                    "usbnet_grant_exp": sess.get("usbnet_grant_exp"),
                },
            })
    else:
        active_sessions = {
            s.device_id: s
            for s in db.query(DeviceNetworkSession)
            .filter(
                DeviceNetworkSession.device_id.in_(norm_ids),
                DeviceNetworkSession.status.in_(ACTIVE_NETWORK_SESSION_STATUSES),
            )
            .all()
        }
        for device in ordered_devices:
            sess = active_sessions.get(device.id)
            if sess is None:
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    error="无活跃 USB 供网会话",
                )
                continue
            if sess.resource_type != "usb_net":
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="skipped",
                    session_id=sess.id,
                    error=f"当前为 {sess.resource_type} 会话",
                )
                continue
            if sess.source == "job":
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="in_use",
                    session_id=sess.id,
                    error="计划任务开启的 USB 供网使用中（任务结束自动收尾）",
                )
                continue
            try:
                request_manual_network_release_sync(
                    db,
                    session_id=sess.id,
                    admin_username=admin_username,
                    admin_user_id=admin_user_id,
                    request=request,
                    require_idle_device=True,
                )
            except ServiceError as exc:
                code, msg = _service_error_code_msg(exc)
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="in_use" if code == "DEVICE_IN_USE" else "failed",
                    session_id=sess.id,
                    error=msg[:200],
                )
                continue

            if sess.generation is None:
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="failed",
                    session_id=sess.id,
                    error="session missing generation",
                )
                continue

            host = device.host
            if not device.host_id or host is None or host.status != "ONLINE":
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="pending_cleanup",
                    session_id=sess.id,
                    error="主机离线，已标记待清理（重连后自动归还）",
                )
                continue
            if in_maintenance_window(host.maintenance_until):
                pre_results[device.id] = BulkUsbNetDeviceResult(
                    device_id=device.id,
                    serial=device.serial,
                    status="pending_cleanup",
                    session_id=sess.id,
                    error="主机处于维护窗口，已标记待清理（维护结束后自动归还）",
                )
                continue

            snap_dict = (
                sess.prior_network_snapshot
                if isinstance(sess.prior_network_snapshot, Mapping)
                else {}
            )
            prior_wifi_on = snap_dict.get("prior_wifi_on")
            by_host[device.host_id].append({
                "serial": device.serial,
                "device_id": device.id,
                "session_id": sess.id,
                "generation": int(sess.generation),
                "script_version": script.version,
                "params": {
                    **default_params,
                    "mode": "disarm",
                    "resource_type": "usb_net",
                },
                "network_session": {
                    "session_id": sess.id,
                    "generation": int(sess.generation),
                    "source": "manual",
                    "resource_type": "usb_net",
                    "egress": sess.egress,
                    "usb_devpath": sess.usb_devpath,
                    "prior_wifi_on": prior_wifi_on,
                    "prior_root_uid": snap_dict.get("prior_root_uid"),
                    "root_elevated_by_session": snap_dict.get("root_elevated_by_session"),
                },
            })

    rpc_results_by_dev: dict[int, BulkUsbNetDeviceResult] = {}
    settled_by_host: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if by_host:
        batches = await asyncio.gather(
            *(
                _dispatch_host_usbnet_rpc(
                    hid,
                    action=action,
                    script_payload=script_payload,
                    items=items,
                )
                for hid, items in by_host.items()
            )
        )
        reconcile = (
            _reconcile_enable_host_results
            if action == "enable"
            else _reconcile_disable_host_results
        )
        for hid, ack_rows, rpc_err in batches:
            reconciled = reconcile(
                db,
                host_id=hid,
                items=by_host[hid],
                ack_rows=ack_rows,
                rpc_error=rpc_err,
                settled_out=settled_by_host[hid],
            )
            for item in reconciled:
                rpc_results_by_dev[item.device_id] = item

        # Fast-path settlement push AFTER DB commits RELEASED; lost pushes are
        # safely recovered by Agent's heartbeat release-report reconciliation.
        if any(settled_by_host.values()):
            await asyncio.gather(
                *(
                    _push_host_usbnet_settlement_confirm(hid, sessions)
                    for hid, sessions in settled_by_host.items()
                    if sessions
                )
            )

    ordered_results = [
        pre_results.get(did) or rpc_results_by_dev[did]
        for did in norm_ids
    ]
    ok_statuses = {"enabled", "disabled"}
    ok_n = sum(1 for r in ordered_results if r.status in ok_statuses)
    already_n = sum(1 for r in ordered_results if r.status == "already_enabled")
    in_use_n = sum(1 for r in ordered_results if r.status == "in_use")
    pending_n = sum(1 for r in ordered_results if r.status == "pending_cleanup")
    skipped_n = sum(1 for r in ordered_results if r.status == "skipped")
    failed_n = sum(1 for r in ordered_results if r.status == "failed")
    logger.info(
        "bulk_usb_net action=%s version=%s ok=%d already=%d in_use=%d pending=%d skipped=%d failed=%d",
        action, script.version, ok_n, already_n, in_use_n, pending_n, skipped_n, failed_n,
    )
    return BulkUsbNetOut(
        action=action,
        script_version=script.version,
        ok=ok_n,
        already_enabled=already_n,
        in_use=in_use_n,
        pending_cleanup=pending_n,
        skipped=skipped_n,
        failed=failed_n,
        results=ordered_results,
    )
