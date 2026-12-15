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
from pathlib import Path
import sys
from unittest.mock import MagicMock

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
