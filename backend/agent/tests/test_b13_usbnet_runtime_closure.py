"""B13/B17 PR 1 Agent runtime closure tests (#4212, #4392, ADR-0066 v2.2).

Covers:
- Controlled bounded auto-root prep (`ro.debuggable=1` only, idempotent skip when
  already root, non-debuggable fail-closed before ledger/adb root, `adb root` rc=0
  with `id -u` still 2000 rejected, post-reconnect serial & `usb_devpath` mismatch
  rejected, conditional `adb unroot` only when elevated by this session and safe).
- Structured egress probe (`gateway`, `default_network`, `dns`, `egress`,
  `error_stage`), missing `getent`/`curl` without stderr pollution, real `toybox nc`
  HTTP 204 vs 503 vs TCP-only `nc -z` (`http_ok is None`, never `True`).
- Unified single-lock ledger semantics: first-snapshot preservation, real `source`
  preservation, crashed `PROVISIONING` PID recovery, legacy `.84`-style `RELEASING`
  non-mutating readback, lost fast-path confirmation replay via heartbeat, late/old
  session confirmation never touching a newer `ACTIVE` session on the same serial,
  `409/410` grant-renew revocation with local teardown & conditional unroot, and
  `control_handler.usbnet_settlement_confirm`.
- Normalized default DNS contract (`backend/agent/contracts/usb_net.py`) symmetry
  with Ansible defaults (zero `114.114.114.114` drift).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock

import requests

from backend.agent import api_client
from backend.agent import usb_net_manager as um
from backend.agent.contracts.usb_net import (
    DEFAULT_USBNET_DIRECT_BRIDGE,
    DEFAULT_USBNET_DIRECT_SUBNET_CIDR,
    DEFAULT_USBNET_UPSTREAM_DNS,
    default_direct_egress_profile,
    default_usbnet_egress_profiles,
)
from backend.agent.control_handler import ControlHandlerDeps, build_control_handler
from backend.agent.settings import reset_agent_settings_caches
from backend.agent.usb_net_manager import (
    UsbNetLedger,
    UsbNetRuntimeCoordinator,
    confirm_usbnet_session_settled,
    device_usbnet_lock,
    provision_usbnet_session,
    teardown_usbnet_session,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SETUP_SCRIPT_DIR = REPO_ROOT / "backend" / "agent" / "scripts" / "setup_network"
TEARDOWN_SCRIPT_DIR = REPO_ROOT / "backend" / "agent" / "scripts" / "teardown_network"


def _load_script(name: str, directory: Path, filename: str):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    sys.modules.pop("_adb", None)
    spec = importlib.util.spec_from_file_location(name, directory / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_dumpsys_connectivity(*, default_id: str = "102", usb0_validated: bool = True) -> str:
    usb0_caps = (
        "NOT_METERED&INTERNET&NOT_RESTRICTED&TRUSTED&NOT_VPN&VALIDATED"
        if usb0_validated
        else "NOT_METERED&INTERNET&NOT_RESTRICTED&TRUSTED&NOT_VPN"
    )
    return (
        f"Active default network: {default_id}\n"
        "Current Networks:\n"
        "  NetworkAgentInfo{network{101}  ni{WIFI[] - WIFI, state: CONNECTED/CONNECTED}  "
        "nc{[ Transports: WIFI Capabilities: INTERNET&NOT_RESTRICTED&TRUSTED&NOT_VPN&VALIDATED]}  "
        "lp{{InterfaceName: wlan0 LinkAddresses: [ 192.168.1.50/24 ]}}}\n"
        f"  NetworkAgentInfo{{network{{102}}  ni{{ETHERNET[] - ETHERNET, state: CONNECTED/CONNECTED}}  "
        f"nc{{[ Transports: ETHERNET Capabilities: {usb0_caps}]}}  "
        "lp{{InterfaceName: usb0 LinkAddresses: [ 10.200.1.100/22 ]}}}\n"
    )


def _patch_advancing_clock(monkeypatch, *, start: float = 1_000.0):
    state = {"now": start}

    def fake_clock() -> float:
        return state["now"]

    def fake_sleep(seconds: float) -> None:
        state["now"] += max(0.01, float(seconds))

    monkeypatch.setattr(um.time, "time", fake_clock)
    monkeypatch.setattr(um.time, "monotonic", fake_clock)
    monkeypatch.setattr(um.time, "sleep", fake_sleep)
    return state


def _control_handler():
    deps = ControlHandlerDeps(
        job_runner_state=MagicMock(),
        coordinator=MagicMock(),
        operation_scheduler=MagicMock(),
        heartbeat_thread=MagicMock(),
    )
    return build_control_handler(
        deps=deps,
        mq_producer=MagicMock(),
        host_id="h-pr1",
        api_url="http://cp.invalid",
        agent_secret="sec",
        adb_path="adb",
        local_db=MagicMock(),
        active_jobs_lock=MagicMock(),
        active_job_ids=set(),
        ensure_adb_server=MagicMock(return_value=True),
    )


# ── 1. Controlled Automatic Root Preparation & Conditional Unroot ───────────


def test_controlled_auto_root_success_and_conditional_unroot_lifecycle(monkeypatch, tmp_path):
    _patch_advancing_clock(monkeypatch)
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    state = {"uid": "2000", "usb_state": "adb", "wifi_on": "1", "root_calls": 0, "unroot_calls": 0}
    adb_log: list[list[str]] = []

    def fake_run_adb(_adb, serial, args, **_k):
        adb_log.append(list(args))
        cmd = " ".join(args)
        if args == ["get-serialno"]:
            return 0, serial, ""
        if args == ["root"]:
            # Recovery ledger MUST be persisted BEFORE adb root executes!
            saved = UsbNetLedger(ledger_path).get_entry(501)
            assert saved is not None
            assert saved["status"] == "PROVISIONING"
            assert saved["recovery_required"] is True
            assert saved["prior_root_uid"] == "2000"
            assert saved["prior_wifi_on"] == "1"
            assert saved["source"] == "manual"
            state["root_calls"] += 1
            state["uid"] = "0"
            return 0, "restarting adbd as root", ""
        if args == ["unroot"]:
            state["unroot_calls"] += 1
            state["uid"] = "2000"
            return 0, "restarting adbd as non root", ""
        if "id -u" in cmd:
            return 0, state["uid"], ""
        if "getprop ro.debuggable" in cmd:
            return 0, "1", ""
        if "getprop sys.usb.state" in cmd:
            return 0, state["usb_state"], ""
        if "settings get global wifi_on" in cmd:
            return 0, state["wifi_on"], ""
        if "dumpsys ethernet" in cmd:
            assert state["uid"] == "0"
            return 0, "Ethernet State: enabled", ""
        if "svc usb setFunctions rndis" in cmd:
            state["usb_state"] = "rndis,adb"
            return 0, "", ""
        if args == ["shell", "svc", "usb", "setFunctions"]:
            state["usb_state"] = "adb"
            return 0, "", ""
        if "svc wifi disable" in cmd:
            state["wifi_on"] = "0"
            return 0, "", ""
        if "svc wifi enable" in cmd:
            state["wifi_on"] = "1"
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_detect_mtk_platform", lambda *_a: (True, "mt6768"))
    monkeypatch.setattr(um, "_run_adb", fake_run_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(um, "find_usbnet_iface_for_devpath", lambda *_a: "usb0host")
    monkeypatch.setattr(um, "_ensure_device_usb0_name", lambda *_a: True)
    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: "10.200.1.100")
    monkeypatch.setattr(
        um,
        "_verify_usb0_real_egress",
        lambda *_a, **_k: (True, {"prior_wifi_on": "1", "dns_ok": True, "tcp_ok": True, "http_ok": True}, None),
    )

    priv_runner = lambda args, **_k: {
        "ok": True,
        "rc": 0,
        "stdout": "",
        "stderr": "",
        "data": {"usbnet_enabled": True, "active_bindings": [], "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}}},
    }

    res = provision_usbnet_session(
        adb_path="adb",
        serial="MTK-AUTO-ROOT",
        session_id=501,
        generation=1,
        usb_devpath="1-5.2",
        usbnet_grant="signed-grant",
        usbnet_grant_exp=2_000_000_000,
        source="manual",
        ledger=UsbNetLedger(ledger_path),
        priv_runner=priv_runner,
        devpath_scanner=lambda: {"MTK-AUTO-ROOT": "1-5.2"},
    )
    assert res["ok"] is True
    assert state["root_calls"] == 1
    assert res["metrics"]["prior_root_uid"] == "2000"
    assert res["metrics"]["root_elevated_by_session"] is True
    assert res["metrics"]["root_prep"]["status"] == "elevated"

    entry = UsbNetLedger(ledger_path).get_entry(501)
    assert entry is not None
    assert entry["status"] == "ACTIVE"
    assert entry["source"] == "manual"
    assert entry["prior_root_uid"] == "2000"
    assert entry["root_elevated_by_session"] is True

    # Teardown conditionally executes adb unroot because THIS session elevated root
    td = teardown_usbnet_session(
        adb_path="adb",
        serial="MTK-AUTO-ROOT",
        session_id=501,
        generation=1,
        usb_devpath="1-5.2",
        ledger=UsbNetLedger(ledger_path),
        priv_runner=priv_runner,
    )
    assert td["success"] is True
    assert state["unroot_calls"] == 1
    assert state["uid"] == "2000"
    assert td["root_restore_attempted"] is True
    assert td["root_restore_ok"] is True
    # Entry stays RELEASING with local_teardown_confirmed=True until control plane confirms
    after_td = UsbNetLedger(ledger_path).get_entry(501)
    assert after_td is not None
    assert after_td["status"] == "RELEASING"
    assert after_td["local_teardown_confirmed"] is True


def test_controlled_auto_root_already_root_skips_root_and_skips_unroot(monkeypatch, tmp_path):
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    cmds: list[list[str]] = []

    def fake_run_adb(_adb, serial, args, **_k):
        cmds.append(list(args))
        cmd = " ".join(args)
        if args == ["get-serialno"]:
            return 0, serial, ""
        if "id -u" in cmd:
            return 0, "0", ""
        if "dumpsys ethernet" in cmd:
            return 0, "Ethernet State: enabled", ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        if "getprop sys.usb.state" in cmd:
            return 0, "adb", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_detect_mtk_platform", lambda *_a: (True, "mt6768"))
    monkeypatch.setattr(um, "_run_adb", fake_run_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(um, "find_usbnet_iface_for_devpath", lambda *_a: "usb0host")
    monkeypatch.setattr(um, "_ensure_device_usb0_name", lambda *_a: True)
    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: "10.200.1.101")
    monkeypatch.setattr(um, "_verify_usb0_real_egress", lambda *_a, **_k: (True, {"prior_wifi_on": "0"}, None))
    priv_runner = lambda args, **_k: {
        "ok": True,
        "rc": 0,
        "stdout": "",
        "stderr": "",
        "data": {"usbnet_enabled": True, "active_bindings": [], "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}}},
    }

    res = provision_usbnet_session(
        adb_path="adb",
        serial="MTK-ALREADY-ROOT",
        session_id=502,
        generation=1,
        usb_devpath="1-5.3",
        usbnet_grant="signed-grant",
        usbnet_grant_exp=2_000_000_000,
        ledger=UsbNetLedger(ledger_path),
        priv_runner=priv_runner,
        devpath_scanner=lambda: {"MTK-ALREADY-ROOT": "1-5.3"},
    )
    assert res["ok"] is True
    assert res["metrics"]["root_prep"]["status"] == "already_root"
    assert res["metrics"]["root_elevated_by_session"] is False
    assert ["root"] not in cmds

    td = teardown_usbnet_session(
        adb_path="adb",
        serial="MTK-ALREADY-ROOT",
        session_id=502,
        generation=1,
        usb_devpath="1-5.3",
        ledger=UsbNetLedger(ledger_path),
        priv_runner=priv_runner,
    )
    assert td["success"] is True
    assert td["root_restore_attempted"] is False
    assert ["unroot"] not in cmds


def test_controlled_auto_root_fail_closed_cases(monkeypatch, tmp_path):
    _patch_advancing_clock(monkeypatch)
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()
    priv_runner = lambda args, **_k: {
        "ok": True,
        "rc": 0,
        "stdout": "",
        "stderr": "",
        "data": {"usbnet_enabled": True, "active_bindings": [], "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}}},
    }
    monkeypatch.setattr(um, "_detect_mtk_platform", lambda *_a: (True, "mt6768"))
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)

    # Case A: ro.debuggable=0 -> fail-closed BEFORE creating ledger or invoking adb root
    ledger_a = UsbNetLedger(tmp_path / "ledger-a.json")
    adb_a: list[list[str]] = []

    def fake_adb_nondebug(_adb, _s, args, **_k):
        adb_a.append(list(args))
        cmd = " ".join(args)
        if "id -u" in cmd:
            return 0, "2000", ""
        if "getprop ro.debuggable" in cmd:
            return 0, "0", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_nondebug)
    res_a = provision_usbnet_session(
        adb_path="adb",
        serial="MTK-USER",
        session_id=510,
        generation=1,
        usb_devpath="1-5.4",
        usbnet_grant="signed-grant",
        ledger=ledger_a,
        priv_runner=priv_runner,
    )
    assert res_a["ok"] is False
    assert res_a["metrics"]["error_stage"] == "root_unsupported"
    assert ["root"] not in adb_a
    assert ledger_a.get_entry(510) is None

    # Case B: ro.debuggable=1 and `adb root` returns rc=0, but `id -u` remains 2000 -> fail-closed + rollback
    ledger_b = UsbNetLedger(tmp_path / "ledger-b.json")
    root_attempts = {"n": 0}

    def fake_adb_fake_root(_adb, serial, args, **_k):
        cmd = " ".join(args)
        if args == ["get-serialno"]:
            return 0, serial, ""
        if args == ["get-state"]:
            return 0, "device", ""
        if "sys.boot_completed" in cmd:
            return 0, "1", ""
        if args == ["root"]:
            root_attempts["n"] += 1
            return 0, "adbd cannot run as root", ""
        if "id -u" in cmd:
            return 0, "2000", ""
        if "getprop ro.debuggable" in cmd:
            return 0, "1", ""
        if "getprop sys.usb.state" in cmd:
            return 0, "adb", ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_fake_root)
    res_b = provision_usbnet_session(
        adb_path="adb",
        serial="MTK-STILL-2000",
        session_id=511,
        generation=1,
        usb_devpath="1-5.5",
        usbnet_grant="signed-grant",
        root_budget_seconds=12.0,
        root_max_attempts=2,
        ledger=ledger_b,
        priv_runner=priv_runner,
        devpath_scanner=lambda: {"MTK-STILL-2000": "1-5.5"},
    )
    assert res_b["ok"] is False
    assert res_b["metrics"]["error_stage"] == "root_prepare"
    assert root_attempts["n"] == 2
    assert res_b["rollback_clean"] is True
    assert ledger_b.get_entry(511)["status"] == "RELEASING"
    assert ledger_b.get_entry(511)["local_teardown_confirmed"] is True

    # Case C: post-reconnect usb_devpath mismatch after adb root -> fail-closed immediately
    ledger_c = UsbNetLedger(tmp_path / "ledger-c.json")
    scans = iter([{"MTK-MOVED": "1-5.6"}, {"MTK-MOVED": "1-9.9"}])
    res_c = provision_usbnet_session(
        adb_path="adb",
        serial="MTK-MOVED",
        session_id=512,
        generation=1,
        usb_devpath="1-5.6",
        usbnet_grant="signed-grant",
        ledger=ledger_c,
        priv_runner=priv_runner,
        devpath_scanner=lambda: next(scans, {"MTK-MOVED": "1-9.9"}),
    )
    assert res_c["ok"] is False
    assert res_c["metrics"]["error_stage"] == "root_prepare"
    assert "usb_devpath" in res_c["error_message"]
    assert res_c["metrics"]["root_prep"]["status"] == "identity_mismatch"


def test_unroot_skipped_when_other_active_session_exists_on_serial(monkeypatch, tmp_path):
    ledger = UsbNetLedger(tmp_path / "usbnet-sessions.json")
    ledger.register_provisioning(
        session_id=520,
        generation=1,
        serial="MTK-SHARED",
        usb_devpath="1-2.1",
        prior_root_uid="2000",
        root_elevated_by_session=True,
    )
    ledger.register_provisioning(
        session_id=521,
        generation=2,
        serial="MTK-SHARED",
        usb_devpath="1-2.1",
    )
    ledger.update_entry(521, status="ACTIVE")

    cmds: list[list[str]] = []
    monkeypatch.setattr(
        um,
        "_run_adb",
        lambda _a, _s, args, **_k: (cmds.append(list(args)), (0, "adb", ""))[1],
    )
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)

    td = teardown_usbnet_session(
        adb_path="adb",
        serial="MTK-SHARED",
        session_id=520,
        generation=1,
        usb_devpath="1-2.1",
        ledger=ledger,
        priv_runner=lambda *_a, **_k: {"ok": True, "rc": 0, "stdout": "", "stderr": ""},
    )
    assert td["success"] is True
    assert td["root_restore_attempted"] is False
    assert ["unroot"] not in cmds


# ── 2. Structured Egress Probe & Missing getent/curl Semantics ──────────────


def test_structured_egress_probe_handles_missing_getent_curl_and_honest_http_vs_tcp(monkeypatch):
    conn_usb0 = _make_dumpsys_connectivity(default_id="102", usb0_validated=True)

    # Case 1: Missing getent (falls back to ping_usb0, zero getent stderr), missing curl,
    # http:// target -> toybox nc returns HTTP/1.1 204 No Content -> http_ok=True, status=204
    def fake_adb_toybox_http(_a, _s, args, **_k):
        cmd = " ".join(args)
        if "dumpsys connectivity" in cmd:
            return 0, conn_usb0, ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        if "STP_DNS_METHOD=ping_usb0" in cmd:
            return (
                0,
                "STP_DNS_METHOD=ping_usb0 STP_DNS_GETENT_MISSING=1\n"
                "PING connect.rom.miui.com (120.92.113.99) from 10.200.1.100 usb0: 56(84) bytes\n",
                "",
            )
        if "STP_EGRESS_METHOD=toybox_nc_http" in cmd:
            return (
                0,
                "STP_EGRESS_CURL_MISSING=1\nSTP_EGRESS_METHOD=toybox_nc_http\n"
                "STP_HTTP_LINE=HTTP/1.1 204 No Content\n",
                "",
            )
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_toybox_http)
    ok, diag, err = um._verify_usb0_real_egress(
        "adb",
        "MTK-EGRESS",
        gateway_ip="10.200.0.1",
        dns_host="connect.rom.miui.com",
        http_url="http://connect.rom.miui.com/generate_204",
        timeout=5,
        disable_wifi_on_usb_net=False,
        require_validated=False,
    )
    assert ok is True and err is None
    assert diag["error_stage"] is None
    assert diag["dns"]["getent_available"] is False
    assert diag["dns"]["method"] == "ping_usb0"
    assert diag["dns"]["resolved_ip"] == "120.92.113.99"
    assert diag["dns"]["stderr"] == ""
    assert diag["egress"]["curl_available"] is False
    assert diag["egress"]["method"] == "toybox_nc_http"
    assert diag["tcp_ok"] is True
    assert diag["http_ok"] is True
    assert diag["target_http_status"] == 204

    # Case 2: Missing curl on https:// -> toybox nc -z TCP-only -> tcp_ok=True, http_ok is None (NEVER True!)
    def fake_adb_toybox_tcp(_a, _s, args, **_k):
        cmd = " ".join(args)
        if "dumpsys connectivity" in cmd:
            return 0, conn_usb0, ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        if "STP_DNS_METHOD=ping_usb0" in cmd:
            return 1, "STP_DNS_METHOD=ping_usb0 STP_DNS_GETENT_MISSING=1\nPING example.com (93.184.216.34): 56 data bytes\n", ""
        if "STP_EGRESS_METHOD=toybox_nc_tcp" in cmd:
            return 0, "STP_EGRESS_CURL_MISSING=1\nSTP_EGRESS_METHOD=toybox_nc_tcp\n", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_toybox_tcp)
    ok_tcp, diag_tcp, err_tcp = um._verify_usb0_real_egress(
        "adb",
        "MTK-EGRESS",
        gateway_ip="10.200.0.1",
        dns_host="example.com",
        http_url="https://example.com/",
        timeout=5,
        disable_wifi_on_usb_net=False,
        require_validated=False,
    )
    assert ok_tcp is True and err_tcp is None
    # ICMP blocked upstream still recognizes DNS resolution to IPv4, with icmp_ok=False
    assert diag_tcp["dns"]["ok"] is True
    assert diag_tcp["dns"]["resolved_ip"] == "93.184.216.34"
    assert diag_tcp["dns"]["icmp_ok"] is False
    assert diag_tcp["egress"]["method"] == "toybox_nc_tcp"
    assert diag_tcp["tcp_ok"] is True
    assert diag_tcp["http_ok"] is None

    # Case 3: Missing curl, http:// returns HTTP 503 -> MUST fail egress with http_ok=False!
    def fake_adb_http_503(_a, _s, args, **_k):
        cmd = " ".join(args)
        if "dumpsys connectivity" in cmd:
            return 0, conn_usb0, ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        if "STP_DNS_METHOD=ping_usb0" in cmd:
            return 0, "STP_DNS_METHOD=ping_usb0\nPING h (1.2.3.4)\n", ""
        if "STP_EGRESS_METHOD=toybox_nc_http" in cmd:
            return (
                1,
                "STP_EGRESS_CURL_MISSING=1\nSTP_EGRESS_METHOD=toybox_nc_http\n"
                "STP_HTTP_LINE=HTTP/1.1 503 Service Unavailable\n",
                "",
            )
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_http_503)
    ok_503, diag_503, err_503 = um._verify_usb0_real_egress(
        "adb",
        "MTK-EGRESS",
        gateway_ip="10.200.0.1",
        dns_host="example.com",
        http_url="http://example.com/generate_204",
        timeout=5,
        disable_wifi_on_usb_net=False,
        require_validated=False,
    )
    assert ok_503 is False and err_503 is not None
    assert diag_503["error_stage"] == "egress"
    assert diag_503["tcp_ok"] is True
    assert diag_503["http_ok"] is False
    assert diag_503["target_http_status"] == 503


# ── 3. First Snapshot Preservation & Ledger Reconciliation Closure ──────────


def test_ledger_preserves_first_recovery_snapshot_and_generation_safe_confirm(tmp_path):
    ledger = UsbNetLedger(tmp_path / "usbnet-sessions.json")
    first = ledger.register_provisioning(
        session_id=601,
        generation=1,
        serial="MTK-SNAP",
        usb_devpath="1-1.1",
        source="manual",
        prior_wifi_on="1",
        prior_root_uid="2000",
        root_elevated_by_session=True,
    )
    assert first["prior_wifi_on"] == "1"
    assert first["prior_root_uid"] == "2000"
    assert first["root_elevated_by_session"] is True

    # Re-entering provisioning (retry after partial disable) MUST NOT overwrite first snapshot!
    second = ledger.register_provisioning(
        session_id=601,
        generation=1,
        serial="MTK-SNAP",
        usb_devpath="1-1.1",
        source="manual",
        prior_wifi_on="0",
        prior_root_uid="0",
        root_elevated_by_session=False,
    )
    assert second["prior_wifi_on"] == "1"
    assert second["prior_root_uid"] == "2000"
    assert second["root_elevated_by_session"] is True

    # Unconfirmed RELEASING row MUST NOT be cleared when require_local_confirmed=True
    ledger.mark_releasing(session_id=601, serial="MTK-SNAP")
    assert confirm_usbnet_session_settled(ledger, session_id=601, generation=1, require_local_confirmed=True) is False
    assert ledger.get_entry(601) is not None

    # Wrong generation MUST NOT clear even when locally confirmed
    ledger.update_entry(601, local_teardown_confirmed=True, local_teardown_evidence={"success": True})
    assert confirm_usbnet_session_settled(ledger, session_id=601, generation=2, require_local_confirmed=True) is False
    assert ledger.get_entry(601) is not None

    # Exact (session_id, generation) + local_teardown_confirmed=True clears cleanly
    assert confirm_usbnet_session_settled(ledger, session_id=601, generation=1, require_local_confirmed=True) is True
    assert ledger.get_entry(601) is None


def test_control_handler_usbnet_settlement_confirm_respects_generation_and_local_flag(monkeypatch, tmp_path):
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    reset_agent_settings_caches()

    ledger = UsbNetLedger(ledger_path)
    ledger.register_provisioning(session_id=701, generation=1, serial="SER-701", usb_devpath="1-3.1")
    ledger.update_entry(701, status="RELEASING", auto_heal_enabled=False, local_teardown_confirmed=True)
    ledger.register_provisioning(session_id=702, generation=3, serial="SER-702", usb_devpath="1-3.2")
    ledger.update_entry(702, status="ACTIVE", auto_heal_enabled=True)

    handle = _control_handler()
    ack = handle({
        "command": "usbnet_settlement_confirm",
        "payload": {
            "sessions": [
                {"session_id": 701, "generation": 1, "serial": "SER-701"},
                # Active session or wrong generation must be ignored safely
                {"session_id": 702, "generation": 3, "serial": "SER-702"},
                {"session_id": 702, "generation": 2, "serial": "SER-702"},
            ],
        },
    })
    assert ack == {"ok": True, "settled": 1}
    assert ledger.get_entry(701) is None
    assert ledger.get_entry(702) is not None and ledger.get_entry(702)["status"] == "ACTIVE"


def test_heartbeat_recovers_crashed_provisioning_legacy_releasing_and_protects_newer_session(
    monkeypatch, tmp_path,
):
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()
    ledger = UsbNetLedger(ledger_path)

    # 1) Legacy .84-style RELEASING entry (no local_teardown_confirmed, wrong historical source="job")
    ledger.register_provisioning(
        session_id=44,
        generation=1,
        serial="SER-LEGACY84",
        usb_devpath="1-5.2",
        source="job",
    )
    ledger.update_entry(44, status="RELEASING", auto_heal_enabled=False)

    # 2) Crashed PROVISIONING entry (dead PID 999999)
    ledger.register_provisioning(
        session_id=45,
        generation=1,
        serial="SER-CRASH",
        usb_devpath="1-5.3",
        source="manual",
        provisioner_pid=999999,
    )

    # 3) Old RELEASING session (46, gen=1) coexisting with NEWER ACTIVE session (47, gen=2) on SAME serial!
    ledger.register_provisioning(
        session_id=46,
        generation=1,
        serial="SER-SHARED",
        usb_devpath="1-5.4",
        source="manual",
    )
    ledger.update_entry(46, status="RELEASING", auto_heal_enabled=False)
    ledger.register_provisioning(
        session_id=47,
        generation=2,
        serial="SER-SHARED",
        usb_devpath="1-5.4",
        source="manual",
    )
    ledger.update_entry(47, status="ACTIVE", auto_heal_enabled=True, assigned_ip="10.200.1.47")

    adb_cmds: list[tuple[str, list[str]]] = []

    def fake_run_adb(_adb, serial, args, **_k):
        adb_cmds.append((serial, list(args)))
        cmd = " ".join(args)
        if "getprop sys.usb.state" in cmd:
            return 0, "adb", ""
        if "ip -4 addr show dev usb0" in cmd and serial == "SER-SHARED":
            return 0, "inet 10.200.1.47/22 scope global usb0", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_run_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(um, "_pid_is_dead", lambda pid: int(pid) == 999999)

    priv_calls: list[list[str]] = []

    def fake_priv(args, **_k):
        priv_calls.append(list(args))
        return {
            "ok": True,
            "rc": 0,
            "stdout": "",
            "stderr": "",
            "data": {
                "usbnet_enabled": True,
                "active_bindings": [
                    {"session_id": 47, "generation": 2, "device_serial": "SER-SHARED", "usb_devpath": "1-5.4"},
                ],
                "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}},
            },
        }

    reported: list[tuple[int, int, dict]] = []

    def fake_report(_url, sid, *, host_id, generation, confirmed, evidence=None, error_message=None):
        reported.append((int(sid), int(generation), dict(evidence or {})))
        return {"session_id": sid, "status": "RELEASED", "idempotent": True}

    monkeypatch.setattr(api_client, "report_manual_network_release", fake_report)

    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h-84",
        adb_path="adb",
        ledger=ledger,
        priv_runner=fake_priv,
    )
    coord.handle_heartbeat_response(
        {"pending_usbnet_revokes": [], "pending_manual_network_releases": []},
        [
            {"serial": "SER-LEGACY84", "adb_connected": True},
            {"serial": "SER-CRASH", "adb_connected": True},
            {"serial": "SER-SHARED", "adb_connected": True},
        ],
    )
    assert coord.wait_idle(timeout=5.0) is True

    # All 3 old sessions (44, 45, 46) settled and removed; newer active session 47 untouched!
    assert ledger.get_entry(44) is None
    assert ledger.get_entry(45) is None
    assert ledger.get_entry(46) is None
    kept_47 = ledger.get_entry(47)
    assert kept_47 is not None and kept_47["status"] == "ACTIVE" and kept_47["generation"] == 2

    # Legacy .84 row (already sys.usb.state == adb) MUST NOT have called `svc usb setFunctions`!
    assert not any(s == "SER-LEGACY84" and "setFunctions" in " ".join(a) for s, a in adb_cmds)
    # Shared serial MUST NOT have called `svc usb setFunctions` (would kill active session 47!)
    assert not any(s == "SER-SHARED" and "setFunctions" in " ".join(a) for s, a in adb_cmds)
    # Crashed PROVISIONING row 45 DID execute teardown
    assert any(s == "SER-CRASH" and "setFunctions" in " ".join(a) for s, a in adb_cmds)
    # Old session 46 detached with exact (46, 1) and NEVER detached (47, 2)
    assert any("usbnet-detach" in c and "46" in c for c in priv_calls)
    assert not any("usbnet-detach" in c and "47" in c for c in priv_calls)
    assert {sid for sid, _, _ in reported} == {44, 45, 46}


# ── 4. Normalized Default DNS Contract & Ansible Symmetry ───────────────────


def test_normalized_usbnet_dns_defaults_and_ansible_symmetry():
    assert DEFAULT_USBNET_DIRECT_BRIDGE == "br-stpusb-dir"
    assert DEFAULT_USBNET_DIRECT_SUBNET_CIDR == "10.200.0.0/22"
    assert DEFAULT_USBNET_UPSTREAM_DNS == ("223.5.5.5", "223.6.6.6")
    direct = default_direct_egress_profile()
    assert direct["upstream_dns"] == ["223.5.5.5", "223.6.6.6"]
    assert default_usbnet_egress_profiles()["direct"] == direct

    group_vars = (REPO_ROOT / "tools" / "ansible" / "group_vars" / "linux_hosts.yml").read_text(encoding="utf-8")
    converge_yml = (REPO_ROOT / "tools" / "ansible" / "playbooks" / "converge_host_capabilities.yml").read_text(encoding="utf-8")
    update_yml = (REPO_ROOT / "tools" / "ansible" / "playbooks" / "update_agent.yml").read_text(encoding="utf-8")
    host_caps_py = (REPO_ROOT / "backend" / "services" / "host_capabilities.py").read_text(encoding="utf-8")

    # Zero drifted 114.114.114.114 default across contract, control plane & Ansible
    for name, text in (
        ("linux_hosts.yml", group_vars),
        ("converge_host_capabilities.yml", converge_yml),
        ("update_agent.yml", update_yml),
        ("host_capabilities.py", host_caps_py),
    ):
        assert "114.114.114.114" not in text, f"stale DNS default 114.114.114.114 remained in {name}"

    assert "223.5.5.5" in group_vars and "223.6.6.6" in group_vars
    assert "agent_usbnet_default_egress_profiles" in converge_yml
    assert "agent_usbnet_default_egress_profiles" in update_yml
    assert "default_direct_egress_profile" in host_caps_py


# ── 5. Round-1 Review Closure Regressions (5 blocking + non-blocking #7) ────


def test_heartbeat_response_is_non_blocking_per_serial_and_deduplicates_inflight(
    monkeypatch, tmp_path,
):
    """Finding #1: handle_heartbeat_response must never block heartbeat thread on root/heal."""
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    ledger = UsbNetLedger(ledger_path)
    ledger.register_provisioning(
        session_id=801,
        generation=1,
        serial="MTK-ASYNC",
        usb_devpath="1-8.1",
        subnet_cidr="10.200.0.0/22",
        usbnet_grant="valid-grant",
        usbnet_grant_exp=2_000_000_000,
    )
    ledger.update_entry(801, status="ACTIVE", auto_heal_enabled=True)

    entered = threading.Event()
    release = threading.Event()
    observed_tids: list[int] = []
    inflight_counter = {"cur": 0, "max": 0}
    counter_lock = threading.Lock()

    def slow_ensure_root(*_a, **_k):
        with counter_lock:
            inflight_counter["cur"] += 1
            inflight_counter["max"] = max(inflight_counter["max"], inflight_counter["cur"])
            observed_tids.append(threading.get_ident())
        entered.set()
        release.wait(timeout=5.0)
        with counter_lock:
            inflight_counter["cur"] -= 1
        return {"ok": False, "status": "failed", "elevated": False, "error": "simulated slow root"}

    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: None)
    monkeypatch.setattr(um, "ensure_usbnet_device_root", slow_ensure_root)

    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h-async",
        adb_path="adb",
        ledger=ledger,
        priv_runner=lambda *_a, **_k: {
            "ok": True,
            "rc": 0,
            "stdout": "",
            "stderr": "",
            "data": {
                "usbnet_enabled": True,
                "active_bindings": [],
                "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}},
            },
        },
        clock=lambda: 500.0,
        wall_clock=lambda: 500.0,
    )

    caller_tid = threading.get_ident()
    t0 = time.monotonic()
    coord.handle_heartbeat_response(
        {"pending_usbnet_revokes": [], "pending_manual_network_releases": []},
        [{"serial": "MTK-ASYNC", "adb_connected": True}],
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"handle_heartbeat_response blocked heartbeat thread for {elapsed:.2f}s"
    assert entered.wait(timeout=3.0) is True
    assert observed_tids and observed_tids[0] != caller_tid

    # Second heartbeat tick while MTK-ASYNC is still in-flight must NOT block or overlap
    t1 = time.monotonic()
    coord.handle_heartbeat_response(
        {"pending_usbnet_revokes": [], "pending_manual_network_releases": []},
        [{"serial": "MTK-ASYNC", "adb_connected": True}],
    )
    assert (time.monotonic() - t1) < 0.5
    assert inflight_counter["max"] == 1

    release.set()
    assert coord.wait_idle(timeout=5.0) is True
    assert inflight_counter["max"] == 1


def _start_local_tcp_server(response_bytes: bytes | None, *, hold_seconds: float = 2.5):
    """Spin up an ephemeral 127.0.0.1 TCP responder (None = silent TCP blackhole)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop_ev = threading.Event()

    def _serve():
        srv.settimeout(0.2)
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(0.5)
                try:
                    conn.recv(1024)
                except socket.timeout:
                    pass
                if response_bytes is not None:
                    conn.sendall(response_bytes)
                else:
                    stop_ev.wait(timeout=hold_seconds)
            except OSError:
                pass
            finally:
                conn.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()

    def _close():
        stop_ev.set()
        try:
            srv.close()
        except OSError:
            pass
        t.join(timeout=1.0)

    return port, _close


def test_http_probe_without_curl_fails_on_tcp_blackhole_and_passes_on_real_http_204(
    monkeypatch, tmp_path,
):
    """Finding #2: execute actual egress shell command via /bin/sh with NO curl against real sockets."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for tool in ("grep", "head", "tr", "sleep"):
        found = shutil.which(tool)
        assert found, f"required POSIX tool {tool} missing"
        os.symlink(found, fake_bin / tool)

    # Minimal toybox shim implementing `toybox nc -4 [-z] [-w N] host port`
    toybox_shim = fake_bin / "toybox"
    toybox_shim.write_text(
        f"#!{sys.executable}\n"
        "import select, socket, sys\n"
        "args = sys.argv[1:]\n"
        "if not args or args[0] != 'nc':\n"
        "    sys.exit(2)\n"
        "args = args[1:]\n"
        "zero = False\n"
        "timeout = 2.0\n"
        "pos = []\n"
        "i = 0\n"
        "while i < len(args):\n"
        "    if args[i] == '-4':\n"
        "        i += 1\n"
        "    elif args[i] == '-z':\n"
        "        zero = True; i += 1\n"
        "    elif args[i] == '-w' and i + 1 < len(args):\n"
        "        timeout = float(args[i + 1]); i += 2\n"
        "    else:\n"
        "        pos.append(args[i]); i += 1\n"
        "host, port = pos[0], int(pos[1])\n"
        "s = socket.create_connection((host, port), timeout=timeout)\n"
        "s.settimeout(timeout)\n"
        "if zero:\n"
        "    s.close(); sys.exit(0)\n"
        "r, _, _ = select.select([sys.stdin], [], [], 0.3)\n"
        "if r:\n"
        "    data = os.read(0, 4096) if hasattr(sys, 'os') else sys.stdin.buffer.read1(4096)\n"
        "    if data:\n"
        "        s.sendall(data)\n"
        "try:\n"
        "    chunks = []\n"
        "    while True:\n"
        "        b = s.recv(4096)\n"
        "        if not b:\n"
        "            break\n"
        "        chunks.append(b)\n"
        "    sys.stdout.buffer.write(b''.join(chunks))\n"
        "    sys.stdout.buffer.flush()\n"
        "except socket.timeout:\n"
        "    sys.stderr.write('nc: read timed out\\n')\n"
        "    sys.exit(1)\n"
        "finally:\n"
        "    s.close()\n",
        encoding="utf-8",
    )
    toybox_shim.chmod(0o755)
    conn_usb0 = _make_dumpsys_connectivity(default_id="102", usb0_validated=True)

    def run_real_shell_for_egress(_adb, _serial, args, timeout=10):
        cmd = " ".join(args)
        if "dumpsys connectivity" in cmd:
            return 0, conn_usb0, ""
        if "settings get global wifi_on" in cmd:
            return 0, "0", ""
        if "STP_DNS_METHOD=ping_usb0" in cmd:
            return 0, "STP_DNS_METHOD=ping_usb0\nPING 127.0.0.1 (127.0.0.1)\n", ""
        if len(args) == 2 and args[0] == "shell" and "STP_EGRESS_METHOD=" in args[1]:
            proc = subprocess.run(
                ["/bin/sh", "-c", args[1]],
                env={"PATH": str(fake_bin)},
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return int(proc.returncode), proc.stdout or "", proc.stderr or ""
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", run_real_shell_for_egress)

    # A) Silent TCP blackhole on http:// MUST FAIL (never fall back to nc -z -> ok=True!)
    p_bh, close_bh = _start_local_tcp_server(None, hold_seconds=2.5)
    try:
        ok_bh, diag_bh, err_bh = um._verify_usb0_real_egress(
            "adb",
            "MTK-BH",
            gateway_ip="10.200.0.1",
            dns_host="127.0.0.1",
            http_url=f"http://127.0.0.1:{p_bh}/generate_204",
            timeout=1,
            disable_wifi_on_usb_net=False,
            require_validated=False,
        )
        assert ok_bh is False and err_bh is not None
        assert diag_bh["error_stage"] == "egress"
        assert diag_bh["egress"]["method"] == "toybox_nc_http"
        assert diag_bh["http_ok"] is False
        assert "timed out" in (diag_bh["egress"]["stderr"] or "")

        # Same silent port on https:// without curl -> honest TCP-only check (`http_ok is None`)
        ok_tls, diag_tls, err_tls = um._verify_usb0_real_egress(
            "adb",
            "MTK-BH",
            gateway_ip="10.200.0.1",
            dns_host="127.0.0.1",
            http_url=f"https://127.0.0.1:{p_bh}/",
            timeout=1,
            disable_wifi_on_usb_net=False,
            require_validated=False,
        )
        assert ok_tls is True and err_tls is None
        assert diag_tls["egress"]["method"] == "toybox_nc_tcp"
        assert diag_tls["tcp_ok"] is True
        assert diag_tls["http_ok"] is None
    finally:
        close_bh()

    # B) Real HTTP 204 over toybox nc -> PASS with http_ok=True & status=204
    p_204, close_204 = _start_local_tcp_server(
        b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    )
    try:
        ok_204, diag_204, err_204 = um._verify_usb0_real_egress(
            "adb",
            "MTK-204",
            gateway_ip="10.200.0.1",
            dns_host="127.0.0.1",
            http_url=f"http://127.0.0.1:{p_204}/generate_204",
            timeout=2,
            disable_wifi_on_usb_net=False,
            require_validated=False,
        )
        assert ok_204 is True and err_204 is None
        assert diag_204["egress"]["method"] == "toybox_nc_http"
        assert diag_204["tcp_ok"] is True
        assert diag_204["http_ok"] is True
        assert diag_204["target_http_status"] == 204
    finally:
        close_204()

    # C) Real HTTP 503 over toybox nc -> FAIL with http_ok=False & status=503
    p_503, close_503 = _start_local_tcp_server(
        b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    )
    try:
        ok_503, diag_503, err_503 = um._verify_usb0_real_egress(
            "adb",
            "MTK-503",
            gateway_ip="10.200.0.1",
            dns_host="127.0.0.1",
            http_url=f"http://127.0.0.1:{p_503}/generate_204",
            timeout=2,
            disable_wifi_on_usb_net=False,
            require_validated=False,
        )
        assert ok_503 is False and err_503 is not None
        assert diag_503["error_stage"] == "egress"
        assert diag_503["egress"]["method"] == "toybox_nc_http"
        assert diag_503["tcp_ok"] is True
        assert diag_503["http_ok"] is False
        assert diag_503["target_http_status"] == 503
    finally:
        close_503()


def test_release_report_non_json_200_fails_closed_and_preserves_releasing_ledger(
    monkeypatch, tmp_path,
):
    """Finding #3: HTTP 200 non-JSON proxy HTML must NOT clear local RELEASING rows."""
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    ledger = UsbNetLedger(ledger_path)
    # Row 901: local RELEASING row reconciled via _reconcile_local_ledger_entries
    ledger.register_provisioning(session_id=901, generation=1, serial="SER-NONJSON-1", usb_devpath="1-4.1")
    ledger.update_entry(
        901,
        status="RELEASING",
        auto_heal_enabled=False,
        local_teardown_confirmed=True,
        local_teardown_evidence={"mode": "disarm", "device_usb_state": "adb", "host_bridge_detached": True},
    )
    # Row 902: pending manual release delivered by heartbeat
    ledger.register_provisioning(session_id=902, generation=2, serial="SER-NONJSON-2", usb_devpath="1-4.2")
    ledger.update_entry(
        902,
        status="RELEASING",
        auto_heal_enabled=False,
        local_teardown_confirmed=True,
        local_teardown_evidence={"mode": "disarm", "device_usb_state": "adb", "host_bridge_detached": True},
    )

    def fake_non_json_post(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"<html><body>proxy maintenance</body></html>"
        return resp

    monkeypatch.setattr(api_client.requests, "post", fake_non_json_post)

    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h-nonjson",
        adb_path="adb",
        ledger=ledger,
        priv_runner=lambda *_a, **_k: {"ok": True, "rc": 0, "stdout": "", "stderr": "", "data": {}},
    )
    coord.handle_heartbeat_response(
        {
            "pending_usbnet_revokes": [],
            "pending_manual_network_releases": [
                {
                    "session_id": 902,
                    "generation": 2,
                    "serial": "SER-NONJSON-2",
                    "resource_type": "usb_net",
                    "usb_devpath": "1-4.2",
                }
            ],
        },
        [
            {"serial": "SER-NONJSON-1", "adb_connected": True},
            {"serial": "SER-NONJSON-2", "adb_connected": True},
        ],
    )
    assert coord.wait_idle(timeout=5.0) is True
    # BOTH rows MUST remain RELEASING until explicit {"status": "RELEASED"} arrives
    assert ledger.get_entry(901) is not None and ledger.get_entry(901)["status"] == "RELEASING"
    assert ledger.get_entry(902) is not None and ledger.get_entry(902)["status"] == "RELEASING"


def test_provision_captures_root_and_wifi_snapshot_inside_device_lock_during_concurrent_teardown(
    monkeypatch, tmp_path,
):
    """Finding #4: concurrent teardown finishing unroot+wifi restore must not poison next snapshot."""
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    serial = "MTK-RACE-LOCK"
    hw = {"uid": "0", "wifi_on": "0", "usb_state": "rndis,adb", "root_calls": 0, "unroot_calls": 0}
    lock_held = threading.Event()

    def concurrent_teardown_holder():
        with device_usbnet_lock(serial, ledger_path=ledger_path):
            lock_held.set()
            # Keep lock briefly while provision_usbnet_session starts waiting on the lock
            time.sleep(0.15)
            # Finish teardown: restore pure adb, restore WiFi=1, and adb unroot -> uid=2000
            hw["usb_state"] = "adb"
            hw["wifi_on"] = "1"
            hw["uid"] = "2000"

    def fake_run_adb(_adb, ser, args, **_k):
        cmd = " ".join(args)
        if args == ["get-serialno"]:
            return 0, ser, ""
        if args == ["root"]:
            hw["root_calls"] += 1
            hw["uid"] = "0"
            return 0, "restarting adbd as root", ""
        if args == ["unroot"]:
            hw["unroot_calls"] += 1
            hw["uid"] = "2000"
            return 0, "restarting adbd as non root", ""
        if "id -u" in cmd:
            return 0, hw["uid"], ""
        if "getprop ro.debuggable" in cmd:
            return 0, "1", ""
        if "settings get global wifi_on" in cmd:
            return 0, hw["wifi_on"], ""
        if "dumpsys ethernet" in cmd:
            return 0, "Ethernet State: enabled", ""
        if "getprop sys.usb.state" in cmd:
            return 0, hw["usb_state"], ""
        if "svc usb setFunctions rndis" in cmd:
            hw["usb_state"] = "rndis,adb"
            return 0, "", ""
        if args == ["shell", "svc", "usb", "setFunctions"]:
            hw["usb_state"] = "adb"
            return 0, "", ""
        if "svc wifi enable" in cmd:
            hw["wifi_on"] = "1"
            return 0, "", ""
        if "svc wifi disable" in cmd:
            hw["wifi_on"] = "0"
            return 0, "", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_detect_mtk_platform", lambda *_a: (True, "mt6768"))
    monkeypatch.setattr(um, "_run_adb", fake_run_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(um, "find_usbnet_iface_for_devpath", lambda *_a: "usb0host")
    monkeypatch.setattr(um, "_ensure_device_usb0_name", lambda *_a: True)
    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: "10.200.1.99")
    monkeypatch.setattr(
        um,
        "_verify_usb0_real_egress",
        lambda *_a, **_k: (True, {"prior_wifi_on": hw["wifi_on"]}, None),
    )
    priv_runner = lambda *_a, **_k: {
        "ok": True,
        "rc": 0,
        "stdout": "",
        "stderr": "",
        "data": {"usbnet_enabled": True, "active_bindings": [], "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}}},
    }

    t_td = threading.Thread(target=concurrent_teardown_holder, daemon=True)
    t_td.start()
    assert lock_held.wait(timeout=2.0) is True

    res = provision_usbnet_session(
        adb_path="adb",
        serial=serial,
        session_id=950,
        generation=2,
        usb_devpath="1-5.9",
        usbnet_grant="signed-grant",
        usbnet_grant_exp=2_000_000_000,
        source="manual",
        ledger=UsbNetLedger(ledger_path),
        priv_runner=priv_runner,
        devpath_scanner=lambda: {serial: "1-5.9"},
    )
    t_td.join(timeout=2.0)
    assert res["ok"] is True
    # Snapshot MUST reflect post-teardown state (uid="2000", wifi_on="1"), NOT pre-lock stale "0"/"0"!
    assert hw["root_calls"] == 1
    assert res["metrics"]["prior_root_uid"] == "2000"
    assert res["metrics"]["prior_wifi_on"] == "1"
    assert res["metrics"]["root_elevated_by_session"] is True

    # Simulate WiFi disabled during session -> teardown must restore BOTH unroot AND WiFi=1!
    hw["wifi_on"] = "0"
    td = teardown_usbnet_session(
        adb_path="adb",
        serial=serial,
        session_id=950,
        generation=2,
        usb_devpath="1-5.9",
        ledger=UsbNetLedger(ledger_path),
        priv_runner=priv_runner,
    )
    assert td["success"] is True
    assert td["root_restore_attempted"] is True and td["root_restore_ok"] is True
    assert td["wifi_restore_attempted"] is True and td["wifi_restore_ok"] is True
    assert hw["uid"] == "2000" and hw["unroot_calls"] == 1
    assert hw["wifi_on"] == "1"


def test_legacy_releasing_readback_restores_wifi_when_crashed_after_adb_reset(
    monkeypatch, tmp_path,
):
    """Non-blocking #7: RELEASING row already at sys.usb.state==adb still restores prior_wifi_on=1 if wifi_on==0."""
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    ledger = UsbNetLedger(ledger_path)
    ledger.register_provisioning(
        session_id=960,
        generation=1,
        serial="SER-WIFI-CRASH",
        usb_devpath="1-6.5",
        source="manual",
        prior_wifi_on="1",
    )
    ledger.update_entry(960, status="RELEASING", auto_heal_enabled=False)

    hw = {"wifi_on": "0", "wifi_enables": 0, "setfunctions": 0}

    def fake_adb(_a, _s, args, **_k):
        cmd = " ".join(args)
        if "getprop sys.usb.state" in cmd:
            return 0, "adb", ""
        if "settings get global wifi_on" in cmd:
            return 0, hw["wifi_on"], ""
        if "svc wifi enable" in cmd:
            hw["wifi_enables"] += 1
            hw["wifi_on"] = "1"
            return 0, "", ""
        if "setFunctions" in cmd:
            hw["setfunctions"] += 1
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb)
    monkeypatch.setattr(
        api_client,
        "report_manual_network_release",
        lambda *_a, **_k: {"status": "RELEASED", "idempotent": True},
    )

    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h-wifi",
        adb_path="adb",
        ledger=ledger,
        priv_runner=lambda *_a, **_k: {
            "ok": True,
            "rc": 0,
            "stdout": "",
            "stderr": "",
            "data": {"usbnet_enabled": True, "active_bindings": []},
        },
    )
    coord.handle_heartbeat_response(
        {"pending_usbnet_revokes": [], "pending_manual_network_releases": []},
        [{"serial": "SER-WIFI-CRASH", "adb_connected": True}],
    )
    assert coord.wait_idle(timeout=5.0) is True
    assert hw["setfunctions"] == 0
    assert hw["wifi_enables"] == 1
    assert hw["wifi_on"] == "1"
    assert ledger.get_entry(960) is None


def test_script_docstrings_declare_agent_upgrade_prerequisite():
    """Finding #5: setup_network@1.0.3 & teardown_network@1.0.2 must document Agent code dependency."""
    setup_src = (SETUP_SCRIPT_DIR / "setup_network.py").read_text(encoding="utf-8")
    td_src = (TEARDOWN_SCRIPT_DIR / "teardown_network.py").read_text(encoding="utf-8")
    assert "setup_network@1.0.3" in setup_src and "provision_usbnet_session" in setup_src
    assert "Agent" in setup_src
    assert "teardown_network@1.0.2" in td_src and "teardown_usbnet_session" in td_src
    assert "Agent" in td_src


def test_teardown_usbnet_device_side_survives_async_usb_reenumeration_and_wifi_glitch(monkeypatch):
    """Defect #3 regression: svc usb setFunctions re-enumerates USB asynchronously; must settle to adb and retry wifi restore."""
    _patch_advancing_clock(monkeypatch)
    calls: list[list[str]] = []
    # Simulate real Android race:
    # 1st getprop sees old 'rndis,adb' before disconnect;
    # 2nd getprop fails mid-disconnect (rc=1);
    # 3rd getprop sees settled 'adb';
    # 1st svc wifi enable hits transient rc=1; 2nd succeeds (rc=0).
    state_replies = iter([
        (0, "rndis,adb", ""),
        (1, "", "error: device not found"),
        (0, "adb", ""),
    ])
    wifi_replies = iter([
        (1, "", "error: closed"),
        (0, "", ""),
    ])

    def fake_adb(_adb, _serial, args, **_kw):
        calls.append(list(args))
        if args == ["shell", "svc", "usb", "setFunctions"]:
            return 0, "", ""
        if args == ["shell", "getprop", "sys.usb.state"]:
            return next(state_replies)
        if args == ["shell", "svc", "wifi", "enable"]:
            return next(wifi_replies)
        return 0, "", ""

    wait_calls: list[int] = []
    monkeypatch.setattr(um, "_run_adb", fake_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda _a, _s, t: (wait_calls.append(t), True)[1])

    res = um.teardown_usbnet_device_side("adb", "SER-RACE", prior_wifi_on="1", timeout=8, settle_poll_interval=0.05)
    assert res["ok"] is True, res
    assert res["device_usb_state"] == "adb"
    assert res["wifi_restore_attempted"] is True
    assert res["wifi_restore_ok"] is True
    assert res["wifi_restore_error"] is None
    assert len(wait_calls) >= 3  # initial wait + disconnect wait + wifi retry wait
    # WiFi restore only starts AFTER sys.usb.state settled to adb
    first_wifi_idx = next(i for i, a in enumerate(calls) if a == ["shell", "svc", "wifi", "enable"])
    last_state_idx = max(i for i, a in enumerate(calls) if a == ["shell", "getprop", "sys.usb.state"])
    assert first_wifi_idx > last_state_idx


def test_teardown_usbnet_device_side_fails_closed_when_stuck_in_rndis_or_wifi_restore_exhausted(monkeypatch):
    """Negative test: stuck rndis,adb, unreachable device past budget, or persistent svc wifi enable failure MUST fail closed."""
    _patch_advancing_clock(monkeypatch, start=100.0)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a: True)

    # Case A: Stuck in rndis,adb past budget
    monkeypatch.setattr(
        um,
        "_run_adb",
        lambda _a, _s, args, **_kw: (0, "rndis,adb", "") if "sys.usb.state" in " ".join(args) else (0, "", ""),
    )
    res_stuck = um.teardown_usbnet_device_side("adb", "SER-STUCK", prior_wifi_on="0", timeout=2, settle_poll_interval=0.5)
    assert res_stuck["ok"] is False
    assert res_stuck["device_usb_state"] == "rndis,adb"

    # Case B: Settled to adb, but svc wifi enable fails all 3 attempts
    wifi_attempts = [0]

    def fake_adb_wifi_fail(_a, _s, args, **_kw):
        if args == ["shell", "getprop", "sys.usb.state"]:
            return 0, "adb", ""
        if args == ["shell", "svc", "wifi", "enable"]:
            wifi_attempts[0] += 1
            return 1, "", "wifi_service_dead"
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_wifi_fail)
    res_wf = um.teardown_usbnet_device_side("adb", "SER-WFAIL", prior_wifi_on="1", timeout=10, settle_poll_interval=0.1)
    assert res_wf["ok"] is False
    assert wifi_attempts[0] == 3
    assert res_wf["wifi_restore_ok"] is False
    assert "wifi_service_dead" in (res_wf["wifi_restore_error"] or "")

    # Case C: Device unreachable past budget (state=unknown) -> skips futile blocking svc wifi enable
    wifi_called_when_offline = [0]

    def fake_adb_offline(_a, _s, args, **_kw):
        if args == ["shell", "svc", "wifi", "enable"]:
            wifi_called_when_offline[0] += 1
        if args == ["shell", "getprop", "sys.usb.state"]:
            return 1, "", "error: device not found"
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_adb_offline)
    res_off = um.teardown_usbnet_device_side("adb", "SER-OFFLINE", prior_wifi_on="1", timeout=2, settle_poll_interval=0.5)
    assert res_off["ok"] is False
    assert res_off["device_usb_state"] == "unknown"
    assert wifi_called_when_offline[0] == 0
    assert res_off["wifi_restore_ok"] is False
    assert "unreachable" in (res_off["wifi_restore_error"] or "")
