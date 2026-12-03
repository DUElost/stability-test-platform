"""Unified network supply setup script (WiFi & USB reverse tethering).

Implements ADR-0066 D3.2 / D3.4 / D4.1-D4.3 & #4212 B13-U4:
- ``wifi`` branch: captures prior ``wifi_on`` / SSID snapshot before mutating
  device WiFi, then connects with shell-safe quoting & exact-match readback.
- ``usb_net`` branch: fail-closed MTK / host capability / cooldown / root /
  EthernetTracker checks, persists controlled-device ledger obligation BEFORE
  switching device USB gadget to ``rndis``, acquires per-device lock, sets up
  managed bridge + attaches verified ``usbnet_grant``, renames ``rndis0`` ->
  ``usb0``, disables WiFi when needed so default route switches to ``usb0``,
  and validates real DNS + outbound HTTP/TCP egress bound strictly to ``usb0``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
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
        _detect_mtk_platform,
        _ensure_device_usb0_name,
        _gateway_from_cidr,
        _read_device_usb0_ip,
        _verify_usb0_real_egress,
        _wait_for_adb_device,
        device_usbnet_lock,
        find_usbnet_iface_for_devpath,
        is_egress_in_cooldown,
        probe_usbnet_host_status,
        run_priv_usbnet,
        teardown_usbnet_device_side,
    )
except ImportError:
    try:
        from agent.settings import get_usb_net_settings
        from agent.usb_net_manager import (
            UsbNetLedger,
            _detect_mtk_platform,
            _ensure_device_usb0_name,
            _gateway_from_cidr,
            _read_device_usb0_ip,
            _verify_usb0_real_egress,
            _wait_for_adb_device,
            device_usbnet_lock,
            find_usbnet_iface_for_devpath,
            is_egress_in_cooldown,
            probe_usbnet_host_status,
            run_priv_usbnet,
            teardown_usbnet_device_side,
        )
    except ImportError:  # pragma: no cover - direct package execution
        from settings import get_usb_net_settings
        from usb_net_manager import (
            UsbNetLedger,
            _detect_mtk_platform,
            _ensure_device_usb0_name,
            _gateway_from_cidr,
            _read_device_usb0_ip,
            _verify_usb0_real_egress,
            _wait_for_adb_device,
            device_usbnet_lock,
            find_usbnet_iface_for_devpath,
            is_egress_in_cooldown,
            probe_usbnet_host_status,
            run_priv_usbnet,
            teardown_usbnet_device_side,
        )

_SSID_VALUE_RE = re.compile(
    r"""(?<![A-Za-z])SSID"?\s*[:=]\s*(?P<value>"[^"]*"|'[^']*'|[^,\n]*)""",
    re.IGNORECASE,
)


def _labelled_ssids(status_text: str) -> list[str]:
    values: list[str] = []
    for match in _SSID_VALUE_RE.finditer(status_text or ""):
        value = match.group("value").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            values.append(value)
    return values


def _is_wifi_connected(ssid: str) -> bool:
    if not ssid:
        return False
    res = adb_shell_quiet("cmd -w wifi status", timeout=10)
    text = res.stdout or ""
    if ssid in _labelled_ssids(text):
        return True
    return f'"{ssid}"' in text or f"'{ssid}'" in text


def _save_wifi_snapshot(snapshot: dict[str, Any]) -> None:
    log_dir = env("STP_LOG_DIR", "").strip()
    if not log_dir:
        return
    try:
        path = Path(log_dir) / "network_snapshot.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _setup_wifi(args: dict[str, Any], sess: dict[str, Any]) -> None:
    ssid = str(args.get("ssid") or env("STP_WIFI_SSID", "")).strip()
    password = str(args.get("password") or env("STP_WIFI_PASSWORD", ""))
    timeout = int(args.get("timeout_seconds") or 30)

    if not ssid:
        output_result(False, error_message="wifi resource pool selected without SSID")
        return

    prior_wifi_res = adb_shell_quiet("settings get global wifi_on", timeout=6)
    prior_wifi_on = (
        prior_wifi_res.stdout.strip()
        if prior_wifi_res.returncode == 0 and prior_wifi_res.stdout.strip() in {"0", "1"}
        else None
    )
    prior_status_res = adb_shell_quiet("cmd -w wifi status", timeout=8)
    prior_ssids = _labelled_ssids(prior_status_res.stdout or "")
    snapshot = {
        "resource_type": "wifi",
        "egress": str(args.get("egress") or sess.get("egress") or "direct"),
        "prior_wifi_on": prior_wifi_on,
        "prior_ssid": prior_ssids[0] if prior_ssids else "",
        "applied_ssid": ssid,
    }
    _save_wifi_snapshot(snapshot)
    progress_stamp({"phase": "wifi_snapshot", "prior_wifi_on": prior_wifi_on, "ssid": ssid})

    if _is_wifi_connected(ssid):
        output_result(
            True,
            skipped=False,
            metrics={
                "resource_type": "wifi",
                "egress": snapshot["egress"],
                "ssid": ssid,
                "already_connected": True,
                "prior_network_snapshot": snapshot,
            },
        )
        return

    adb_shell_quiet("svc wifi enable", timeout=10)
    quoted_ssid = shlex.quote(ssid)
    if password:
        cmd = f"cmd -w wifi connect-network {quoted_ssid} wpa2 {shlex.quote(password)}"
    else:
        cmd = f"cmd -w wifi connect-network {quoted_ssid} open"
    res = adb_shell_quiet(cmd, timeout=timeout)
    if res.returncode != 0:
        output_result(
            False,
            error_message=(res.stderr or res.stdout or f"wifi connect-network failed rc={res.returncode}").strip(),
            metrics={"resource_type": "wifi", "ssid": ssid},
        )
        return

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _is_wifi_connected(ssid):
            output_result(
                True,
                metrics={
                    "resource_type": "wifi",
                    "egress": snapshot["egress"],
                    "ssid": ssid,
                    "prior_network_snapshot": snapshot,
                },
            )
            return
        time.sleep(1.0)

    output_result(
        False,
        error_message=f"timed out verifying connection to WiFi SSID {ssid!r}",
        metrics={"resource_type": "wifi", "ssid": ssid, "prior_network_snapshot": snapshot},
    )


def _rollback_usbnet(
    *,
    adb: str,
    serial: str,
    session_id: int,
    generation: int,
    usb_devpath: str,
    prior_wifi_on: Optional[str],
    ledger: UsbNetLedger,
) -> bool:
    ledger.mark_releasing(session_id=session_id, serial=serial)
    dev_res = teardown_usbnet_device_side(adb, serial, prior_wifi_on=prior_wifi_on)
    det_res = run_priv_usbnet(
        [
            "usbnet-detach",
            "--session-id", str(session_id),
            "--generation", str(generation),
            "--expect-devpath", usb_devpath,
        ]
    )
    return bool(
        isinstance(dev_res, dict)
        and dev_res.get("ok") is True
        and isinstance(det_res, dict)
        and det_res.get("ok") is True
    )


def _setup_usbnet(args: dict[str, Any], sess: dict[str, Any]) -> None:
    serial = device_serial()
    adb = adb_path()
    cfg = get_usb_net_settings()
    egress = str(args.get("egress") or sess.get("egress") or "direct").strip().lower()
    if egress != "direct":
        output_result(
            False,
            error_message=f"usb_net egress={egress!r} is disabled in Phase 1; select a direct usb_net or wifi pool",
            metrics={"resource_type": "usb_net", "rollback_clean": True},
        )
        return

    # #4212 §2 Q3: fail-closed on non-MTK / unverified platforms before touching device.
    is_mtk, platform_desc = _detect_mtk_platform(adb, serial)
    if not is_mtk:
        output_result(
            False,
            error_message=(
                f"usb_net is restricted to verified MTK devices (detected {platform_desc!r}); "
                "please select a wifi resource pool"
            ),
            metrics={"resource_type": "usb_net", "platform": platform_desc, "rollback_clean": True},
        )
        return

    # Host capability + teardown cooldown check.
    host_status = probe_usbnet_host_status()
    if not host_status.get("capability"):
        output_result(
            False,
            error_message=(
                f"host does not expose usb_net capability ({host_status.get('reason')}); "
                "check STP_USB_NET_ENABLED and /etc/stp-usbnet.conf or choose a wifi pool"
            ),
            metrics={"resource_type": "usb_net", "rollback_clean": True},
        )
        return

    in_cd, retry_after = is_egress_in_cooldown(egress, host_status)
    if in_cd:
        output_result(
            False,
            error_message=f"usb_net egress {egress!r} is in teardown cooldown (retry after {retry_after}s)",
            metrics={"resource_type": "usb_net", "retry_after_seconds": retry_after, "rollback_clean": True},
        )
        return

    # Device root & EthernetTracker checks (ADR-0066 D4.2).
    id_res = adb_shell_quiet("id -u", timeout=6)
    if id_res.returncode != 0 or id_res.stdout.strip() != "0":
        output_result(
            False,
            error_message="usb_net requires rooted device (id -u == 0); please switch to a wifi resource pool",
            metrics={"resource_type": "usb_net", "rollback_clean": True},
        )
        return

    eth_res = adb_shell_quiet("dumpsys ethernet", timeout=8)
    eth_text = (eth_res.stdout or "").lower()
    if eth_res.returncode != 0 or ("ethernet state: enabled" not in eth_text and "isstarted: true" not in eth_text):
        output_result(
            False,
            error_message="device EthernetTracker is not enabled (dumpsys ethernet); please switch to a wifi pool",
            metrics={"resource_type": "usb_net", "rollback_clean": True},
        )
        return

    # Required session / grant identity from claim.
    raw_sid = args.get("session_id") if args.get("session_id") is not None else sess.get("session_id")
    raw_gen = args.get("generation") if args.get("generation") is not None else sess.get("generation")
    usb_devpath = str(args.get("usb_devpath") or sess.get("usb_devpath") or "").strip()
    usbnet_grant = str(args.get("usbnet_grant") or sess.get("usbnet_grant") or "").strip()
    usbnet_grant_exp = args.get("usbnet_grant_exp") or sess.get("usbnet_grant_exp")
    if raw_sid is None or raw_gen is None or not usb_devpath or not usbnet_grant:
        output_result(
            False,
            error_message="usb_net session metadata/usbnet_grant missing from job claim payload",
            metrics={"resource_type": "usb_net", "rollback_clean": True},
        )
        return

    session_id = int(raw_sid)
    generation = int(raw_gen)
    subnet_cidr = str(args.get("subnet_cidr") or "10.200.0.0/22")
    bridge_name = str(args.get("bridge_name") or "")
    disable_wifi = bool(args.get("disable_wifi_on_usb_net", True))
    require_validated = bool(args.get("require_validated", False))
    raw_dev_id = env("STP_DEVICE_ID", "").strip()
    raw_job_id = env("STP_JOB_ID", "").strip()

    prior_wifi_res = adb_shell_quiet("settings get global wifi_on", timeout=6)
    prior_wifi_on = (
        prior_wifi_res.stdout.strip()
        if prior_wifi_res.returncode == 0 and prior_wifi_res.stdout.strip() in {"0", "1"}
        else None
    )

    # ADR-0066 D4.3 & D5.1: Persist recovery obligation BEFORE mutating device USB mode.
    ledger = UsbNetLedger()
    ledger.register_provisioning(
        session_id=session_id,
        generation=generation,
        serial=serial,
        usb_devpath=usb_devpath,
        egress=egress,
        source="job",
        job_id=int(raw_job_id) if raw_job_id.isdigit() else None,
        device_id=int(raw_dev_id) if raw_dev_id.isdigit() else None,
        bridge_name=bridge_name,
        subnet_cidr=subnet_cidr,
        usbnet_grant=usbnet_grant,
        usbnet_grant_exp=int(usbnet_grant_exp) if usbnet_grant_exp else None,
        disable_wifi_on_usb_net=disable_wifi,
        prior_wifi_on=prior_wifi_on,
        require_validated=require_validated,
    )

    with device_usbnet_lock(serial, ledger_path=ledger.path):
        progress_stamp({"phase": "usbnet_ensure_bridge", "egress": egress, "session_id": session_id})
        br_res = run_priv_usbnet(["usbnet-ensure-bridge", "--egress", egress])
        if not br_res["ok"]:
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message=f"usbnet-ensure-bridge failed: {br_res['stderr'] or br_res['stdout']}",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean},
            )
            return

        progress_stamp({"phase": "usbnet_set_rndis", "serial": serial})
        adb_shell_quiet("svc usb setFunctions rndis", timeout=10)
        if not _wait_for_adb_device(adb, serial, cfg.stp_usb_net_adb_reconnect_timeout_seconds):
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message="device did not reconnect over ADB after switching to RNDIS",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean},
            )
            return

        # Locate host RNDIS/NCM interface (poll briefly for kernel driver bind)
        iface: Optional[str] = None
        iface_deadline = time.monotonic() + 10.0
        while time.monotonic() < iface_deadline:
            iface = find_usbnet_iface_for_devpath(usb_devpath)
            if iface:
                break
            time.sleep(0.5)
        if not iface:
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message=f"host USB-Net interface not found for usb_devpath={usb_devpath!r}",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean},
            )
            return

        progress_stamp({"phase": "usbnet_attach", "iface": iface, "usb_devpath": usb_devpath})
        att_res = run_priv_usbnet(
            [
                "usbnet-attach",
                "--grant", usbnet_grant,
                "--iface", iface,
                "--expect-devpath", usb_devpath,
            ]
        )
        if not att_res["ok"]:
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message=f"usbnet-attach failed: {att_res['stderr'] or att_res['stdout']}",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean},
            )
            return

        if not _ensure_device_usb0_name(adb, serial):
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message="device side usb0/rndis0 interface did not appear",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean},
            )
            return

        assigned_ip: Optional[str] = None
        ip_deadline = time.monotonic() + 15.0
        while time.monotonic() < ip_deadline:
            assigned_ip = _read_device_usb0_ip(adb, serial, subnet_cidr)
            if assigned_ip:
                break
            time.sleep(1.0)
        if not assigned_ip:
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message=f"device usb0 failed to obtain DHCP IP in {subnet_cidr}",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean},
            )
            return

        progress_stamp({"phase": "usbnet_verify_egress", "assigned_ip": assigned_ip})
        ok_net, diag, err_net = _verify_usb0_real_egress(
            adb,
            serial,
            gateway_ip=_gateway_from_cidr(subnet_cidr),
            dns_host=cfg.stp_usb_net_dns_probe_host,
            http_url=cfg.stp_usb_net_http_probe_url,
            timeout=cfg.stp_usb_net_probe_timeout_seconds,
            disable_wifi_on_usb_net=disable_wifi,
            require_validated=require_validated,
        )
        if not ok_net:
            rollback_clean = _rollback_usbnet(
                adb=adb, serial=serial, session_id=session_id, generation=generation,
                usb_devpath=usb_devpath, prior_wifi_on=prior_wifi_on, ledger=ledger,
            )
            output_result(
                False,
                error_message=err_net or "usb0 real egress verification failed",
                metrics={"resource_type": "usb_net", "session_id": session_id, "rollback_clean": rollback_clean, **diag},
            )
            return

        ledger.update_entry(
            session_id,
            status="ACTIVE",
            assigned_ip=assigned_ip,
            prior_wifi_on=diag.get("prior_wifi_on") if diag.get("prior_wifi_on") is not None else prior_wifi_on,
        )
        output_result(
            True,
            metrics={
                "resource_type": "usb_net",
                "egress": egress,
                "session_id": session_id,
                "generation": generation,
                "usb_devpath": usb_devpath,
                "iface": iface,
                "assigned_ip": assigned_ip,
                **diag,
            },
        )


def main() -> None:
    if "--check-env" in sys.argv[1:]:
        output_result(True, ready=True)
        return
    args = params()
    sess = session_env()

    resource_type = str(args.get("resource_type") or sess.get("resource_type") or "").strip().lower()
    has_pool = args.get("network_pool_id") is not None or bool(args.get("ssid")) or bool(sess)
    required = bool(args.get("required", False))

    if not has_pool and not resource_type:
        if required:
            output_result(False, error_message="network_pool_id is required when setup_network.required=true")
        else:
            output_result(True, skipped=True, reason="no_network_pool_selected")
        return

    if not resource_type:
        resource_type = "wifi"

    req_type = str(args.get("required_type") or "").strip().lower()
    if req_type and req_type != resource_type:
        output_result(
            False,
            error_message=f"allocated resource_type={resource_type!r} violates required_type={req_type!r}",
        )
        return

    req_egress = str(args.get("required_egress") or "").strip().lower()
    actual_egress = str(args.get("egress") or sess.get("egress") or "direct").strip().lower()
    if req_egress and req_egress != actual_egress:
        output_result(
            False,
            error_message=f"allocated egress={actual_egress!r} violates required_egress={req_egress!r}",
        )
        return

    if resource_type == "wifi":
        _setup_wifi(args, sess)
    elif resource_type == "usb_net":
        _setup_usbnet(args, sess)
    else:
        output_result(False, error_message=f"unsupported resource_type={resource_type!r}")


if __name__ == "__main__":
    main()
