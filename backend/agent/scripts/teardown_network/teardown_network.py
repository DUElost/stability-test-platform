"""Unified network supply teardown & return-probe script (ADR-0066 D3.2/D4.4-4.5).

Supports:
- ``mode="probe"`` (init return_check / VBUS deferred probe): read-only dual-side
  verification confirming ``sys.usb.state == "adb"`` and zero active host
  ``stp-agent-priv usbnet-status`` binding for this device/port.
- ``mode="disarm"`` (teardown_disarm / ReturnDebtConsumer):
  - For ``usb_net`` (or any active USB-Net footprint): revokes local auto-heal
    BEFORE acquiring device lock, reverts device USB gadget back to pure ``adb``,
    restores WiFi if disabled during setup, executes ``usbnet-detach`` with
    ``(session_id, generation)`` to detach & record wrapper revocation, and emits
    dual-side ``disarm_results["usb_net"]`` evidence for control-plane ruling.
  - For ``wifi``: when ``disconnect_on_teardown=true``, reverts WiFi per the
    pre-setup snapshot and reads back confirmation.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, Optional

from _adb import (
    adb_path,
    adb_shell_quiet,
    device_serial,
    env,
    output_result,
    params,
    progress_stamp,
    session_env,
)

try:
    from backend.agent.settings import get_usb_net_settings
    from backend.agent.usb_net_manager import (
        UsbNetLedger,
        _host_has_active_binding,
        _rollback_manual_wifi,
        device_usbnet_lock,
        probe_usbnet_host_status,
        run_priv_usbnet,
        teardown_usbnet_session,
    )
except ImportError:
    try:
        from agent.settings import get_usb_net_settings
        from agent.usb_net_manager import (
            UsbNetLedger,
            _host_has_active_binding,
            _rollback_manual_wifi,
            device_usbnet_lock,
            probe_usbnet_host_status,
            run_priv_usbnet,
            teardown_usbnet_session,
        )
    except ImportError:  # pragma: no cover - direct package execution
        from settings import get_usb_net_settings
        from usb_net_manager import (
            UsbNetLedger,
            _host_has_active_binding,
            _rollback_manual_wifi,
            device_usbnet_lock,
            probe_usbnet_host_status,
            run_priv_usbnet,
            teardown_usbnet_session,
        )

_SCRIPT_NAME = "teardown_network"
_SCRIPT_VERSION = "1.0.0"


def _load_wifi_snapshot() -> Optional[dict[str, Any]]:
    log_dir = env("STP_LOG_DIR", "").strip()
    if not log_dir:
        return None
    path = Path(log_dir) / "network_snapshot.json"
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None


def _read_device_usb_state() -> str:
    try:
        res = adb_shell_quiet("getprop sys.usb.state", timeout=6)
    except Exception:
        return "unknown"
    if res.returncode != 0:
        return "unknown"
    val = (res.stdout or "").strip().lower()
    return val or "unknown"


def _probe_host_bridge_detached(
    serial: str,
    *,
    session_id: Optional[int] = None,
    usb_devpath: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    cfg = get_usb_net_settings()
    if not cfg.stp_usb_net_enabled:
        return True, None
    raw = run_priv_usbnet(["usbnet-status"])
    data = raw.get("data")
    if not raw["ok"]:
        if "STP_USBNET_DISABLED" in (raw.get("stderr") or ""):
            return True, None
        return False, raw.get("stderr") or "usbnet-status failed"
    if not isinstance(data, dict):
        return False, "invalid usbnet-status payload"
    has_binding = _host_has_active_binding(
        data, session_id=session_id, serial=serial, usb_devpath=usb_devpath,
    )
    return (not has_binding), ("active host bridge binding present" if has_binding else None)


def _emit_usbnet_verdict(
    *,
    mode: str,
    device_usb_state: str,
    host_bridge_detached: bool,
    success: bool,
    readback: str,
    kind: str,
    summary: str,
) -> None:
    disarm_result = "confirmed" if (success and readback == "clear" and device_usb_state == "adb" and host_bridge_detached) else "failed"
    evidence = {
        "mode": mode,
        "readback": readback,
        "kind": kind,
        "success": bool(success),
        "device_usb_state": device_usb_state,
        "host_bridge_detached": bool(host_bridge_detached),
        "script_name": _SCRIPT_NAME,
        "script_version": _SCRIPT_VERSION,
    }
    output_result(
        bool(success),
        disarm_result=disarm_result,
        readback=readback,
        readback_summary=summary,
        mode=mode,
        evidence=evidence,
    )


def _run_probe(serial: str, sess: dict[str, Any]) -> None:
    progress_stamp({"phase": "usbnet_probe", "serial": serial})
    dev_state = _read_device_usb_state()
    sid = int(sess["session_id"]) if sess.get("session_id") is not None else None
    devpath = str(sess.get("usb_devpath") or "").strip() or None
    host_detached, host_err = _probe_host_bridge_detached(
        serial, session_id=sid, usb_devpath=devpath,
    )
    if dev_state == "unknown":
        _emit_usbnet_verdict(
            mode="probe",
            device_usb_state=dev_state,
            host_bridge_detached=host_detached,
            success=False,
            readback="readback_failed",
            kind="transient",
            summary="unable to read sys.usb.state via adb",
        )
        return
    clear = dev_state == "adb" and host_detached
    readback = "clear" if clear else "footprint"
    kind = "ok" if clear else "footprint"
    summary = "clear" if clear else (host_err or f"usb_state={dev_state}")
    _emit_usbnet_verdict(
        mode="probe",
        device_usb_state=dev_state,
        host_bridge_detached=host_detached,
        success=clear,
        readback=readback,
        kind=kind,
        summary=summary,
    )


def _run_disarm(serial: str, args: dict[str, Any], sess: dict[str, Any]) -> None:
    adb = adb_path()
    ledger = UsbNetLedger()
    tracked_rows = ledger.get_by_serial(serial)
    param_sessions = args.get("usbnet_sessions") if isinstance(args.get("usbnet_sessions"), list) else []
    resource_type = str(args.get("resource_type") or sess.get("resource_type") or "").strip().lower()

    dev_state_before = _read_device_usb_state()
    host_detached_before, _ = _probe_host_bridge_detached(serial)
    has_usbnet_footprint = (
        resource_type == "usb_net"
        or bool(param_sessions)
        or bool(tracked_rows)
        or ("rndis" in dev_state_before or "ncm" in dev_state_before)
        or not host_detached_before
    )

    if has_usbnet_footprint:
        progress_stamp({"phase": "usbnet_disarm", "serial": serial})
        # Collect unique (session_id, generation, usb_devpath, prior_wifi_on) targets
        targets: list[dict[str, Any]] = []
        seen: set[tuple[Any, Any]] = set()

        def _add_target(sid: Any, gen: Any, devpath: Any, prior_wifi: Any) -> None:
            key = (sid, gen)
            if sid is not None and key in seen:
                return
            seen.add(key)
            targets.append({
                "session_id": int(sid) if sid is not None else None,
                "generation": int(gen) if gen is not None else None,
                "usb_devpath": str(devpath or "").strip() or None,
                "prior_wifi_on": prior_wifi,
            })

        if sess.get("resource_type") == "usb_net" or sess.get("session_id") is not None:
            _add_target(sess.get("session_id"), sess.get("generation"), sess.get("usb_devpath"), None)
        for item in param_sessions:
            if isinstance(item, dict):
                _add_target(item.get("session_id"), item.get("generation"), item.get("usb_devpath"), None)
        for row in tracked_rows:
            _add_target(row.get("session_id"), row.get("generation"), row.get("usb_devpath"), row.get("prior_wifi_on"))

        primary = targets[0] if targets else {
            "session_id": None, "generation": None, "usb_devpath": None, "prior_wifi_on": None,
        }
        verdict = teardown_usbnet_session(
            adb_path=adb,
            serial=serial,
            session_id=primary["session_id"],
            generation=primary["generation"],
            usb_devpath=primary["usb_devpath"],
            prior_wifi_on=primary["prior_wifi_on"],
            ledger=ledger,
        )
        # Detach any extra tracked sessions for this serial
        extra_ok = True
        for extra in targets[1:]:
            if extra["session_id"] is not None and extra["generation"] is not None:
                with device_usbnet_lock(serial, ledger_path=ledger.path):
                    det = run_priv_usbnet(
                        [
                            "usbnet-detach",
                            "--session-id", str(extra["session_id"]),
                            "--generation", str(extra["generation"]),
                        ]
                    )
                if not det["ok"] and "STP_USBNET_DISABLED" not in (det.get("stderr") or ""):
                    extra_ok = False

        overall_ok = bool(verdict["success"] and extra_ok)
        _emit_usbnet_verdict(
            mode="disarm",
            device_usb_state=verdict["device_usb_state"],
            host_bridge_detached=bool(verdict["host_bridge_detached"] and extra_ok),
            success=overall_ok,
            readback=verdict["readback"] if overall_ok else ("footprint" if verdict["readback"] == "clear" else verdict["readback"]),
            kind=verdict["kind"] if overall_ok else "footprint",
            summary=verdict.get("host_detail") or ("clear" if overall_ok else f"usb_state={verdict['device_usb_state']}"),
        )
        return

    # Pure WiFi or skipped network branch
    disconnect_wifi = bool(args.get("disconnect_on_teardown", False))
    snap = _load_wifi_snapshot()
    if disconnect_wifi and snap and snap.get("resource_type") == "wifi":
        progress_stamp({"phase": "wifi_teardown_rollback", "serial": serial})
        wb = _rollback_manual_wifi(adb, serial, snap)
        if not wb.get("confirmed"):
            _emit_usbnet_verdict(
                mode="disarm",
                device_usb_state=dev_state_before,
                host_bridge_detached=host_detached_before,
                success=False,
                readback="readback_failed",
                kind="wifi_rollback_failed",
                summary=str(wb.get("error") or "wifi rollback failed"),
            )
            return

    _emit_usbnet_verdict(
        mode="disarm",
        device_usb_state="adb" if dev_state_before == "adb" else dev_state_before,
        host_bridge_detached=bool(host_detached_before),
        success=(dev_state_before == "adb" and host_detached_before),
        readback="clear" if (dev_state_before == "adb" and host_detached_before) else "readback_failed",
        kind="ok" if (dev_state_before == "adb" and host_detached_before) else "transient",
        summary="clear" if (dev_state_before == "adb" and host_detached_before) else f"usb_state={dev_state_before}",
    )


def main() -> None:
    if "--check-env" in sys.argv[1:]:
        output_result(True, ready=True)
        return
    serial = device_serial()
    args = params()
    sess = session_env()
    mode = str(args.get("mode") or "disarm").strip().lower()
    if mode not in ("probe", "disarm"):
        mode = "disarm"

    if mode == "probe":
        _run_probe(serial, sess)
    else:
        _run_disarm(serial, args, sess)


if __name__ == "__main__":
    main()
