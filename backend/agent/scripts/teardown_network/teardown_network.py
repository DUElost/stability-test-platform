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

Agent 代码前置依赖与发布顺序（#4212 2.6）：
- ``teardown_network@1.0.3`` 依赖 PR 1 在 ``usb_net_manager.teardown_usbnet_session`` 新增的关键字参数
  （``prior_root_uid``、``root_elevated_by_session``、``script_name``、``script_version``）；
- 必须先将目标主机 Agent 代码热更新至包含 PR 1 的版本，再发布并激活 ``teardown_network@1.0.3``，
  不得在旧版 Agent 主机上提前下发/启用该版本（否则将触发 ``TypeError``）。

多会话 disarm（#4604）：
- 无 ``STP_NETWORK_SESSION`` 且本机账本同 serial 存在多条会话（如旧 ``RELEASING`` 100 +
  较新 ``ACTIVE`` 101）时，优先选择最新 ``ACTIVE`` 会话作为 primary，先把同 serial 全部会话
  落账 ``RELEASING`` + ``auto_heal_enabled=False``，再完成全部 detach 与条件 ``adb unroot``，
  防止心跳自愈协程复活 RNDIS。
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
_SCRIPT_VERSION = "1.0.3"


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
    extra_evidence: Optional[dict[str, Any]] = None,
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
    if extra_evidence:
        for k, v in extra_evidence.items():
            if k not in evidence:
                evidence[k] = v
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
        # Collect unique (session_id, generation) targets, merging snapshot/devpath across sources
        targets: list[dict[str, Any]] = []
        by_key: dict[tuple[int, Optional[int]], dict[str, Any]] = {}

        def _norm_int(val: Any) -> Optional[int]:
            if val is None or val == "":
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        def _norm_prior_wifi(val: Any) -> Optional[str]:
            if val in {"0", "1"}:
                return str(val)
            if val in {0, 1} and not isinstance(val, bool):
                return str(val)
            return None

        def _add_target(
            sid: Any,
            gen: Any,
            devpath: Any,
            prior_wifi: Any,
            prior_root_uid: Any = None,
            root_elevated: Any = None,
        ) -> None:
            sid_i = _norm_int(sid)
            gen_i = _norm_int(gen)
            devpath_s = str(devpath or "").strip() or None
            prior_wifi_s = _norm_prior_wifi(prior_wifi)
            prior_root_s = str(prior_root_uid).strip() if prior_root_uid not in (None, "") else None
            root_elev_b = bool(root_elevated) if root_elevated is not None else None
            if sid_i is not None:
                key = (sid_i, gen_i)
                existing = by_key.get(key)
                if existing is not None:
                    if not existing["usb_devpath"] and devpath_s:
                        existing["usb_devpath"] = devpath_s
                    if existing["prior_wifi_on"] is None and prior_wifi_s is not None:
                        existing["prior_wifi_on"] = prior_wifi_s
                    if existing["prior_root_uid"] is None and prior_root_s is not None:
                        existing["prior_root_uid"] = prior_root_s
                    if existing["root_elevated_by_session"] is None and root_elev_b is not None:
                        existing["root_elevated_by_session"] = root_elev_b
                    return
            entry = {
                "session_id": sid_i,
                "generation": gen_i,
                "usb_devpath": devpath_s,
                "prior_wifi_on": prior_wifi_s,
                "prior_root_uid": prior_root_s,
                "root_elevated_by_session": root_elev_b,
            }
            if sid_i is not None:
                by_key[(sid_i, gen_i)] = entry
            targets.append(entry)

        if sess.get("resource_type") == "usb_net" or sess.get("session_id") is not None:
            _add_target(
                sess.get("session_id"),
                sess.get("generation"),
                sess.get("usb_devpath"),
                sess.get("prior_wifi_on"),
                sess.get("prior_root_uid"),
                sess.get("root_elevated_by_session"),
            )
        for item in param_sessions:
            if isinstance(item, dict):
                _add_target(
                    item.get("session_id"),
                    item.get("generation"),
                    item.get("usb_devpath"),
                    item.get("prior_wifi_on"),
                    item.get("prior_root_uid"),
                    item.get("root_elevated_by_session"),
                )
        for row in tracked_rows:
            _add_target(
                row.get("session_id"),
                row.get("generation"),
                row.get("usb_devpath"),
                row.get("prior_wifi_on"),
                row.get("prior_root_uid"),
                row.get("root_elevated_by_session"),
            )

        row_status: dict[int, str] = {}
        for row in tracked_rows:
            try:
                row_status[int(row.get("session_id"))] = str(row.get("status") or "")
            except (TypeError, ValueError):
                continue

        def _target_sid(entry: dict[str, Any]) -> int:
            val = entry.get("session_id")
            try:
                return int(val) if val is not None else -1
            except (TypeError, ValueError):
                return -1

        active_indices = [
            idx for idx, entry in enumerate(targets)
            if entry.get("session_id") is not None
            and row_status.get(_target_sid(entry)) == "ACTIVE"
        ]
        provisioning_indices = [
            idx for idx, entry in enumerate(targets)
            if entry.get("session_id") is not None
            and row_status.get(_target_sid(entry)) == "PROVISIONING"
        ]
        if active_indices:
            primary_idx = max(active_indices, key=lambda idx: _target_sid(targets[idx]))
        elif provisioning_indices:
            primary_idx = max(provisioning_indices, key=lambda idx: _target_sid(targets[idx]))
        else:
            explicit_sid = _norm_int(sess.get("session_id"))
            if explicit_sid is not None:
                primary_idx = next(
                    (
                        idx for idx, entry in enumerate(targets)
                        if entry.get("session_id") == explicit_sid
                    ),
                    0,
                )
            else:
                tracked_indices = [
                    idx for idx, entry in enumerate(targets)
                    if entry.get("session_id") is not None
                    and _target_sid(entry) in row_status
                ]
                primary_idx = (
                    max(tracked_indices, key=lambda idx: _target_sid(targets[idx]))
                    if tracked_indices else 0
                )

        if targets:
            primary = dict(targets[primary_idx])
            # Merge first-recovery snapshots across sibling sessions (#4604): an old
            # RELEASING row may own prior_wifi_on / root elevation while the newest
            # ACTIVE row drives teardown, and unroot must still run once all clear.
            def _first_non_empty(field: str) -> Any:
                for entry in targets:
                    val = entry.get(field)
                    if val not in (None, ""):
                        return val
                return None

            if primary.get("usb_devpath") is None:
                primary["usb_devpath"] = _first_non_empty("usb_devpath")
            if primary.get("prior_wifi_on") is None:
                primary["prior_wifi_on"] = _first_non_empty("prior_wifi_on")
            if primary.get("prior_root_uid") in (None, "", "0"):
                elevated_prior = next(
                    (
                        entry.get("prior_root_uid")
                        for entry in targets
                        if entry.get("root_elevated_by_session") is True
                        and entry.get("prior_root_uid") not in (None, "", "0")
                    ),
                    None,
                )
                if elevated_prior is not None:
                    primary["prior_root_uid"] = elevated_prior
                elif primary.get("prior_root_uid") is None:
                    primary["prior_root_uid"] = _first_non_empty("prior_root_uid")
            if primary.get("root_elevated_by_session") is not True:
                primary["root_elevated_by_session"] = any(
                    entry.get("root_elevated_by_session") is True for entry in targets
                )
        else:
            primary = {
                "session_id": None,
                "generation": None,
                "usb_devpath": None,
                "prior_wifi_on": None,
                "prior_root_uid": None,
                "root_elevated_by_session": None,
            }

        # Revoke auto-heal & mark EVERY ledger session on this serial RELEASING before
        # touching hardware (ADR-0066 D5.2, #4604): unroot's "other active" guard must no
        # longer skip, and heartbeat self-heal must not resurrect RNDIS mid-teardown.
        ledger.mark_releasing(serial=serial)

        verdict = teardown_usbnet_session(
            adb_path=adb,
            serial=serial,
            session_id=primary["session_id"],
            generation=primary["generation"],
            usb_devpath=primary["usb_devpath"],
            prior_wifi_on=primary["prior_wifi_on"],
            prior_root_uid=primary["prior_root_uid"],
            root_elevated_by_session=primary["root_elevated_by_session"],
            ledger=ledger,
            script_name=_SCRIPT_NAME,
            script_version=_SCRIPT_VERSION,
        )
        # Detach & record every other target session for this serial (#4604)
        extra_ok = True
        primary_sid = primary.get("session_id")
        for idx, extra in enumerate(targets):
            if idx == primary_idx:
                continue
            if extra["session_id"] is None or extra["generation"] is None:
                continue
            with device_usbnet_lock(serial, ledger_path=ledger.path):
                det = run_priv_usbnet(
                    [
                        "usbnet-detach",
                        "--session-id", str(extra["session_id"]),
                        "--generation", str(extra["generation"]),
                    ]
                )
            det_ok = bool(det["ok"] or "STP_USBNET_DISABLED" in (det.get("stderr") or ""))
            if not det_ok:
                extra_ok = False
            extra_clear = bool(
                det_ok
                and verdict.get("success")
                and verdict.get("device_usb_state") == "adb"
                and bool(verdict.get("host_bridge_detached"))
            )
            extra_session_evidence: dict[str, Any] = {
                "mode": "disarm",
                "readback": "clear" if extra_clear else "footprint",
                "kind": "ok" if extra_clear else "footprint",
                "success": extra_clear,
                "device_usb_state": verdict.get("device_usb_state"),
                "host_bridge_detached": bool(det_ok and verdict.get("host_bridge_detached")),
                "wifi_restore_attempted": bool(verdict.get("wifi_restore_attempted", False)),
                "wifi_restore_ok": bool(verdict.get("wifi_restore_ok", True)),
                "root_restore_attempted": bool(verdict.get("root_restore_attempted", False)),
                "root_restore_ok": bool(verdict.get("root_restore_ok", True)),
                "script_name": _SCRIPT_NAME,
                "script_version": _SCRIPT_VERSION,
                "primary_session_id": primary_sid,
                "extra_session_detach": True,
            }
            ledger.update_entry(
                int(extra["session_id"]),
                auto_heal_enabled=False,
                status="RELEASING",
                local_teardown_confirmed=extra_clear,
                local_teardown_evidence=extra_session_evidence if extra_clear else None,
            )

        overall_ok = bool(verdict["success"] and extra_ok)
        if not overall_ok and primary_sid is not None:
            # Never leave the primary row locally confirmed when any sibling session
            # (or the primary itself) is not fully clear.
            ledger.update_entry(
                int(primary_sid),
                local_teardown_confirmed=False,
                local_teardown_evidence=None,
            )
        wifi_restore_ok = bool(verdict.get("wifi_restore_ok", True))
        extra_evidence: dict[str, Any] = {
            "wifi_restore_attempted": bool(verdict.get("wifi_restore_attempted", False)),
            "wifi_restore_ok": wifi_restore_ok,
            "root_restore_attempted": bool(verdict.get("root_restore_attempted", False)),
            "root_restore_ok": bool(verdict.get("root_restore_ok", True)),
        }
        if verdict.get("wifi_restore_error"):
            extra_evidence["wifi_restore_error"] = verdict["wifi_restore_error"]
        if verdict.get("root_restore_error"):
            extra_evidence["root_restore_error"] = verdict["root_restore_error"]
        summary = (
            verdict.get("wifi_restore_error")
            or verdict.get("host_detail")
            or ("clear" if overall_ok else f"usb_state={verdict['device_usb_state']}")
        )
        _emit_usbnet_verdict(
            mode="disarm",
            device_usb_state=verdict["device_usb_state"],
            host_bridge_detached=bool(verdict["host_bridge_detached"] and extra_ok),
            success=overall_ok,
            readback=verdict["readback"] if overall_ok else ("footprint" if verdict["readback"] == "clear" else verdict["readback"]),
            kind=verdict["kind"] if overall_ok else (verdict["kind"] if not wifi_restore_ok else "footprint"),
            summary=summary,
            extra_evidence=extra_evidence,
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
