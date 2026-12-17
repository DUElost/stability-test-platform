"""Unified network supply setup script (WiFi & USB reverse tethering).

Implements ADR-0066 D3.2 / D3.4 / D4.1-D4.3 & #4212 B13-U4:
- ``wifi`` branch: captures prior ``wifi_on`` / SSID snapshot before mutating
  device WiFi, then connects with shell-safe quoting & exact-match readback.
- ``usb_net`` branch: thin adapter delegating to
  ``usb_net_manager.provision_usbnet_session`` (fail-closed MTK / host /
  cooldown checks, single per-device lock, lock-held pre-flight snapshot and
  recovery ledger persisted BEFORE root/RNDIS mutation, controlled bounded
  auto-root on ``ro.debuggable=1``, EthernetTracker check, bridge + grant
  attach, ``usb0`` + DHCP, structured DNS/TCP/HTTP egress verification, and
  rollback keeping ``RELEASING`` until control-plane settlement confirmation).

Agent 代码前置依赖与发布顺序（#4212 2.6）：
- ``setup_network@1.0.3`` 依赖 PR 1 新增导出 ``usb_net_manager.provision_usbnet_session``；
- 必须先将目标主机 Agent 代码热更新至包含 PR 1 的版本，再发布并激活 ``setup_network@1.0.3``，
  不得在旧版 Agent 主机上提前下发/启用该版本（否则将触发 ``ImportError``）。
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import sys
import time
from typing import Any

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
    from backend.agent.usb_net_manager import provision_usbnet_session
except ImportError:
    try:
        from agent.usb_net_manager import provision_usbnet_session
    except ImportError:  # pragma: no cover - direct package execution
        from usb_net_manager import provision_usbnet_session

_SCRIPT_VERSION = "1.0.3"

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


def _setup_usbnet(args: dict[str, Any], sess: dict[str, Any]) -> None:
    serial = device_serial()
    adb = adb_path()
    egress = str(args.get("egress") or sess.get("egress") or "direct").strip().lower()
    raw_sid = args.get("session_id") if args.get("session_id") is not None else sess.get("session_id")
    raw_gen = args.get("generation") if args.get("generation") is not None else sess.get("generation")
    usb_devpath = str(args.get("usb_devpath") or sess.get("usb_devpath") or "").strip()
    usbnet_grant = str(args.get("usbnet_grant") or sess.get("usbnet_grant") or "").strip()
    usbnet_grant_exp = args.get("usbnet_grant_exp") or sess.get("usbnet_grant_exp")
    raw_dev_id = env("STP_DEVICE_ID", "").strip()
    raw_job_id = env("STP_JOB_ID", "").strip()
    source = str(
        args.get("source")
        or sess.get("source")
        or ("job" if raw_job_id.isdigit() else "manual")
    ).strip() or "job"

    result = provision_usbnet_session(
        adb_path=adb,
        serial=serial,
        session_id=int(raw_sid) if raw_sid is not None and str(raw_sid).strip() != "" else None,
        generation=int(raw_gen) if raw_gen is not None and str(raw_gen).strip() != "" else None,
        usb_devpath=usb_devpath,
        usbnet_grant=usbnet_grant,
        usbnet_grant_exp=int(usbnet_grant_exp) if usbnet_grant_exp else None,
        egress=egress,
        source=source,
        job_id=int(raw_job_id) if raw_job_id.isdigit() else None,
        device_id=int(raw_dev_id) if raw_dev_id.isdigit() else None,
        bridge_name=str(args.get("bridge_name") or ""),
        subnet_cidr=str(args.get("subnet_cidr") or "10.200.0.0/22"),
        disable_wifi_on_usb_net=bool(args.get("disable_wifi_on_usb_net", True)),
        require_validated=bool(args.get("require_validated", False)),
        progress_cb=progress_stamp,
        script_version=_SCRIPT_VERSION,
    )
    extra: dict[str, Any] = {}
    if result.get("error_message") is not None:
        extra["error_message"] = result["error_message"]
    if isinstance(result.get("metrics"), dict):
        extra["metrics"] = result["metrics"]
    if isinstance(result.get("evidence"), dict):
        extra["evidence"] = result["evidence"]
    output_result(bool(result.get("ok")), **extra)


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
