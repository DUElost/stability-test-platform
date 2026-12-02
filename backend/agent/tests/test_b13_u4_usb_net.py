"""Unit tests for B13-U4 (#4212 / ADR-0066): Agent USB-Net runtime, scripts & VBUS D3.11."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from backend.agent import api_client, device_return, usb_net_manager as um
from backend.agent.contracts.capabilities import (
    AGENT_CAPABILITIES,
    USB_NET,
    capabilities_with_usb_net,
)
from backend.agent.contracts.device_return import ONBOARDED, probe_result_policy
from backend.agent.settings import get_usb_net_settings, reset_agent_settings_caches
from backend.agent.usb_net_manager import (
    UsbNetLedger,
    UsbNetRuntimeCoordinator,
    collect_usbnet_heartbeat_fields,
    is_egress_in_cooldown,
    probe_usbnet_host_status,
    scan_usb_devpaths_by_serial,
    teardown_usbnet_session,
)

ROOT = Path(__file__).resolve().parents[3]
SETUP_SCRIPT_DIR = ROOT / "backend/agent/scripts/setup_network"
TEARDOWN_SCRIPT_DIR = ROOT / "backend/agent/scripts/teardown_network"
FLASH_SCRIPT_DIR = ROOT / "backend/agent/scripts/flash_firmware"


def _load_script(module_name: str, script_dir: Path, filename: str):
    sys.path.insert(0, str(script_dir))
    sys.path.insert(0, str(ROOT / "backend"))
    sys.path.insert(0, str(ROOT / "backend/agent"))
    # Avoid stale _adb module across setup_network and teardown_network in same process
    sys.modules.pop("_adb", None)
    spec = importlib.util.spec_from_file_location(module_name, script_dir / filename)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# ── 1. Settings & Dynamic Capability Gate ────────────────────────────────────


def test_usbnet_capability_disabled_by_default_and_when_wrapper_exits_2(monkeypatch):
    monkeypatch.delenv("STP_USB_NET_ENABLED", raising=False)
    reset_agent_settings_caches()
    assert get_usb_net_settings().stp_usb_net_enabled is False
    status_off = probe_usbnet_host_status()
    assert status_off["capability"] is False
    assert capabilities_with_usb_net(False) == AGENT_CAPABILITIES
    assert USB_NET not in AGENT_CAPABILITIES

    # Enabled in env, but wrapper returns exit 2 STP_USBNET_DISABLED -> fail-closed
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()
    res = probe_usbnet_host_status(
        runner=lambda *_a, **_k: subprocess.CompletedProcess(
            ["stp-agent-priv"], 2, "", "STP_USBNET_DISABLED: disabled"
        )
    )
    assert res["capability"] is False


def test_usbnet_capability_and_cooldown_reported_when_wrapper_succeeds(monkeypatch):
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()
    payload = {
        "usbnet_enabled": True,
        "host_id": "h1",
        "usbnet_max_devices": 4,
        "allowed_egresses": ["direct"],
        "allowed_usb_ports": ["1-3.2"],
        "managed_bridges": {"direct": {"bridge": "br-stpusb-dir", "exists": True}},
        "active_bindings": [],
        "revocation_state": {
            "min_allowed_iat_by_egress": {"direct": 1700000100},
            "min_allowed_generation_by_serial": {},
            "revoked_sessions_count": 0,
        },
    }
    hb = collect_usbnet_heartbeat_fields(
        runner=lambda *_a, **_k: subprocess.CompletedProcess(
            ["stp-agent-priv"], 0, json.dumps(payload), ""
        )
    )
    assert USB_NET in hb["capabilities"]
    assert hb["usbnet_max_devices"] == 4
    assert hb["usbnet_min_allowed_iat_by_egress"] == {"direct": 1700000100}

    in_cd, retry = is_egress_in_cooldown("direct", hb["status"], now_ts=1700000080)
    assert in_cd is True and retry == 21
    in_cd_after, retry_after = is_egress_in_cooldown("direct", hb["status"], now_ts=1700000101)
    assert in_cd_after is False and retry_after == 0


# ── 2. setup_network (MTK fail-closed, cooldown, real egress, ledger-before-mutate) ─


def test_setup_network_rejects_non_mtk_and_cooldown(monkeypatch, capsys):
    setup_mod = _load_script("setup_network_u4_test1", SETUP_SCRIPT_DIR, "setup_network.py")
    monkeypatch.setenv("STP_DEVICE_SERIAL", "UNI-01")
    monkeypatch.setenv(
        "STP_STEP_PARAMS",
        json.dumps({"resource_type": "usb_net", "egress": "direct", "network_pool_id": 9}),
    )
    monkeypatch.setenv("STP_NETWORK_SESSION", json.dumps({"session_id": 11, "generation": 1}))

    # Non-MTK (Unisoc) -> fail-closed prompting wifi pool (#4212 §2 Q3)
    monkeypatch.setattr(setup_mod, "_detect_mtk_platform", lambda *_a: (False, "unisoc ums9230"))
    setup_mod.main()
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is False
    assert "wifi" in out["error_message"].lower()

    # MTK in teardown cooldown -> fail-closed before touching device
    monkeypatch.setattr(setup_mod, "_detect_mtk_platform", lambda *_a: (True, "mt6835"))
    monkeypatch.setattr(
        setup_mod,
        "probe_usbnet_host_status",
        lambda: {"capability": True, "min_allowed_iat_by_egress": {"direct": 9999999999}},
    )
    monkeypatch.setattr(setup_mod, "is_egress_in_cooldown", lambda *_a, **_k: (True, 25))
    adb_calls: list[str] = []
    monkeypatch.setattr(setup_mod, "adb_shell_quiet", lambda cmd, **_k: adb_calls.append(cmd))
    setup_mod.main()
    out2 = json.loads(capsys.readouterr().out)
    assert out2["success"] is False
    assert "cooldown" in out2["error_message"].lower()
    assert adb_calls == []


def test_setup_network_egress_failure_rolls_back_and_never_reports_active(monkeypatch, tmp_path, capsys):
    setup_mod = _load_script("setup_network_u4_test2", SETUP_SCRIPT_DIR, "setup_network.py")
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    monkeypatch.setenv("STP_DEVICE_SERIAL", "MTK-01")
    monkeypatch.setenv(
        "STP_STEP_PARAMS",
        json.dumps({
            "resource_type": "usb_net",
            "egress": "direct",
            "network_pool_id": 12,
            "subnet_cidr": "10.200.0.0/22",
            "disable_wifi_on_usb_net": False,
        }),
    )
    monkeypatch.setenv(
        "STP_NETWORK_SESSION",
        json.dumps({
            "session_id": 44,
            "generation": 2,
            "resource_type": "usb_net",
            "egress": "direct",
            "usb_devpath": "1-3.2",
            "usbnet_grant": "signed-grant",
            "usbnet_grant_exp": 2000000000,
        }),
    )

    order: list[str] = []
    monkeypatch.setattr(setup_mod, "_detect_mtk_platform", lambda *_a: (True, "mt6835"))
    monkeypatch.setattr(
        setup_mod,
        "probe_usbnet_host_status",
        lambda: {"capability": True, "min_allowed_iat_by_egress": {"direct": 0}},
    )
    monkeypatch.setattr(setup_mod, "is_egress_in_cooldown", lambda *_a, **_k: (False, 0))

    def fake_adb_shell(cmd, **_k):
        order.append(cmd)
        if cmd == "id -u":
            return subprocess.CompletedProcess([], 0, "0\n", "")
        if cmd == "dumpsys ethernet":
            return subprocess.CompletedProcess([], 0, "Ethernet State: enabled\n", "")
        if cmd.startswith("settings get"):
            return subprocess.CompletedProcess([], 0, "1\n", "")
        if "rndis" in cmd:
            # Ledger MUST already contain PROVISIONING recovery_required=True BEFORE rndis!
            saved = UsbNetLedger(ledger_path).get_entry(44)
            assert saved is not None and saved["recovery_required"] is True
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(setup_mod, "adb_shell_quiet", fake_adb_shell)
    monkeypatch.setattr(setup_mod, "run_priv_usbnet", lambda args, **_k: (order.append(args[0]), {"ok": True, "rc": 0, "stdout": "", "stderr": ""})[1])
    monkeypatch.setattr(setup_mod, "_wait_for_adb_device", lambda *_a: True)
    monkeypatch.setattr(setup_mod, "find_usbnet_iface_for_devpath", lambda *_a: "usb9")
    monkeypatch.setattr(setup_mod, "_ensure_device_usb0_name", lambda *_a: True)
    monkeypatch.setattr(setup_mod, "_read_device_usb0_ip", lambda *_a: "10.200.0.55")
    # Simulate DNS failure even though gateway/IP succeeded -> must roll back & fail!
    monkeypatch.setattr(
        setup_mod,
        "_verify_usb0_real_egress",
        lambda *_a, **_k: (False, {"gateway_ping_rc": 0, "dns_probe_rc": 1}, "dns probe failed"),
    )
    rollback_calls: list[dict] = []
    monkeypatch.setattr(setup_mod, "teardown_usbnet_device_side", lambda *_a, **_k: rollback_calls.append({"dev": True}) or {"ok": True, "device_usb_state": "adb"})

    setup_mod.main()
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is False
    assert "dns probe failed" in out["error_message"]
    assert rollback_calls
    assert "usbnet-detach" in order
    # Ledger remains RELEASING (never deleted until control plane confirms closure)
    entry = UsbNetLedger(ledger_path).get_entry(44)
    assert entry is not None and entry["status"] == "RELEASING" and entry["auto_heal_enabled"] is False


# ── 3. teardown_network & probe_result_policy & ReturnDebtConsumer ──────────


def test_teardown_network_dual_side_output_matches_probe_result_policy(monkeypatch, tmp_path, capsys):
    td_mod = _load_script("teardown_network_u4_test", TEARDOWN_SCRIPT_DIR, "teardown_network.py")
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    ledger = UsbNetLedger(ledger_path)
    ledger.register_provisioning(
        session_id=77,
        generation=5,
        serial="MTK-77",
        usb_devpath="1-4.1",
        bridge_name="br-stpusb-dir",
        subnet_cidr="10.200.0.0/22",
        usbnet_grant="grant",
        usbnet_grant_exp=2000000000,
    )
    ledger.update_entry(77, status="ACTIVE")

    monkeypatch.setenv("STP_DEVICE_SERIAL", "MTK-77")
    monkeypatch.setenv("STP_STEP_PARAMS", json.dumps({"mode": "disarm"}))
    monkeypatch.setenv("STP_NETWORK_SESSION", json.dumps({"session_id": 77, "generation": 5, "resource_type": "usb_net", "usb_devpath": "1-4.1"}))

    monkeypatch.setattr(td_mod, "_read_device_usb_state", lambda: "rndis,adb")
    monkeypatch.setattr(td_mod, "_probe_host_bridge_detached", lambda *_a, **_k: (False, "bound"))

    def fake_teardown_session(**kwargs):
        # Ledger MUST already be marked RELEASING + auto_heal_enabled=False
        kwargs["ledger"].mark_releasing(session_id=77, serial="MTK-77")
        return {
            "success": True,
            "readback": "clear",
            "kind": "ok",
            "device_usb_state": "adb",
            "host_bridge_detached": True,
            "host_detail": None,
            "session_id": 77,
            "generation": 5,
        }

    monkeypatch.setattr(td_mod, "teardown_usbnet_session", fake_teardown_session)
    td_mod.main()
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is True
    assert out["disarm_result"] == "confirmed"
    policy = probe_result_policy(
        "usb_net",
        {"evidence": out["evidence"], "exit_code": 0},
        platform="MTK",
        model="MLD_NX2",
        script_name="teardown_network",
        script_version="1.0.0",
        package_sha256="0" * 64,
        token_valid=True,
    )
    assert policy["result"] == "confirmed"
    assert policy["trusted"] is True


def test_return_debt_consumer_clears_usbnet_with_n_plus_1_token(monkeypatch, tmp_path):
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    reset_agent_settings_caches()
    ledger = UsbNetLedger(ledger_path)
    ledger.register_provisioning(
        session_id=88,
        generation=3,
        serial="MTK-88",
        usb_devpath="1-2.1",
    )
    ledger.update_entry(88, status="ACTIVE")

    from backend.agent.operation_scheduler import OperationScheduler

    sched = OperationScheduler(max_concurrent=1)
    discharged: list[tuple] = []
    executed_steps: list[dict] = []

    def fake_execute(engine, family, mode, *, with_permit=True, extra_params=None):
        executed_steps.append({"family": family, "mode": mode, "extra_params": extra_params})
        assert ledger.get_entry(88)["auto_heal_enabled"] is False
        assert ledger.get_entry(88)["status"] == "RELEASING"
        return {
            "result": "confirmed",
            "step_id": "return_check.usb_net",
            "exit_code": 0,
            "evidence": {
                "mode": "disarm",
                "readback": "clear",
                "kind": "ok",
                "success": True,
                "device_usb_state": "adb",
                "host_bridge_detached": True,
            },
        }

    monkeypatch.setattr(device_return, "execute_registered", fake_execute)
    monkeypatch.setattr(
        device_return,
        "report_return_discharge",
        lambda url, did, tok, payload: discharged.append((url, did, tok, payload)),
    )

    consumer = device_return.ReturnDebtConsumer(
        api_url="http://control-plane.invalid",
        adb_path="adb",
        script_registry=SimpleNamespace(),
        local_db=SimpleNamespace(set_state=lambda *_a, **_k: None),
        get_scheduler=lambda: sched,
        is_active=lambda _did: False,
        engine_factory=lambda *a, **k: SimpleNamespace(),
        launch=lambda fn: fn(),
    )
    consumer.receive(
        {
            "return_init_check_available": True,
            "return_debts": [
                {
                    "device_id": 880,
                    "serial": "MTK-88",
                    "fencing_token": "tok-n-plus-1",
                    "families": ["usb_net"],
                    "usbnet_sessions": [
                        {"session_id": 88, "generation": 3, "egress": "direct", "usb_devpath": "1-2.1"}
                    ],
                }
            ],
        },
        [{"serial": "MTK-88", "adb_connected": True}],
    )
    assert len(executed_steps) == 1
    assert executed_steps[0]["extra_params"]["usbnet_sessions"][0]["session_id"] == 88
    assert len(discharged) == 1 and discharged[0][2] == "tok-n-plus-1"
    assert ledger.get_entry(88) is None


# ── 4. Self-heal + grant-renew + 409/410 + 503 cooldown + manual release ────


def test_self_heal_grant_renew_cooldown_and_409_stop(monkeypatch, tmp_path):
    ledger = UsbNetLedger(tmp_path / "usbnet-sessions.json")
    ledger.register_provisioning(
        session_id=91,
        generation=6,
        serial="MTK-91",
        usb_devpath="1-6.2",
        subnet_cidr="10.200.0.0/22",
        usbnet_grant="expired-grant",
        usbnet_grant_exp=100,
    )
    ledger.update_entry(91, status="ACTIVE")

    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    reset_agent_settings_caches()

    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h1",
        adb_path="adb",
        ledger=ledger,
        priv_runner=lambda args, **_k: {"ok": True, "rc": 0, "stdout": "", "stderr": "", "data": {"usbnet_enabled": True, "active_bindings": [], "revocation_state": {"min_allowed_iat_by_egress": {"direct": 0}}}},
        clock=lambda: 500.0,
        wall_clock=lambda: 500.0,
    )

    import backend.agent.usb_net_manager as um

    monkeypatch.setattr(um, "_read_device_usb0_ip", lambda *_a: None)
    # 503 cooldown -> deferred cleanly without incrementing failure counter
    monkeypatch.setattr(
        api_client,
        "renew_usbnet_grant",
        lambda *_a, **_k: (_ for _ in ()).throw(api_client.UsbnetCooldownError(15)),
    )
    res_cd = coord.heal_session(91, status={"capability": True, "active_bindings": [], "min_allowed_iat_by_egress": {"direct": 0}})
    assert res_cd["action"] == "deferred" and res_cd["retry_after"] == 15
    assert ledger.get_entry(91)["consecutive_heal_failures"] == 0

    # 409/410 -> immediately disable auto-heal and tear down
    monkeypatch.setattr(
        api_client,
        "renew_usbnet_grant",
        lambda *_a, **_k: (_ for _ in ()).throw(api_client.UsbnetSessionRejectedError(409)),
    )
    monkeypatch.setattr(um, "teardown_usbnet_device_side", lambda *_a, **_k: {"ok": True, "device_usb_state": "adb"})
    res_409 = coord.heal_session(91, status={"capability": True, "active_bindings": [], "min_allowed_iat_by_egress": {"direct": 0}})
    assert res_409["action"] == "revoked"
    entry = ledger.get_entry(91)
    assert entry["auto_heal_enabled"] is False and entry["status"] == "RELEASING"


def test_heartbeat_pending_revoke_and_manual_wifi_release(monkeypatch, tmp_path):
    ledger = UsbNetLedger(tmp_path / "usbnet-sessions.json")
    ledger.register_provisioning(session_id=95, generation=4, serial="MTK-95", usb_devpath="1-7.1")
    priv_calls: list[list[str]] = []
    acks: list[tuple] = []
    manual_reports: list[dict] = []

    import backend.agent.usb_net_manager as um

    monkeypatch.setattr(api_client, "ack_usbnet_revoke", lambda url, sid, **kw: acks.append((url, sid, kw)))
    monkeypatch.setattr(api_client, "report_manual_network_release", lambda url, sid, **kw: manual_reports.append({"sid": sid, **kw}))
    monkeypatch.setattr(um, "_rollback_manual_wifi", lambda *_a: {"confirmed": True, "wifi_on": "0"})

    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h1",
        adb_path="adb",
        ledger=ledger,
        priv_runner=lambda args, **_k: (priv_calls.append(args), {"ok": True, "rc": 0, "stdout": "", "stderr": "", "data": {}})[1],
    )
    coord.handle_heartbeat_response(
        {
            "pending_usbnet_revokes": [{"session_id": 95, "generation": 4, "device_serial": "MTK-95"}],
            "pending_manual_network_releases": [
                {
                    "session_id": 96,
                    "device_id": 10,
                    "serial": "WIFI-10",
                    "resource_type": "wifi",
                    "generation": 2,
                    "prior_network_snapshot": {"prior_wifi_on": "0"},
                }
            ],
        },
        [{"serial": "WIFI-10", "adb_connected": True}],
    )
    assert any("usbnet-revoke" in c for c in priv_calls)
    assert acks and acks[0][1] == 95
    assert ledger.get_entry(95) is None
    assert manual_reports == [
        {
            "sid": 96,
            "host_id": "h1",
            "generation": 2,
            "confirmed": True,
            "evidence": {"confirmed": True, "wifi_on": "0"},
            "error_message": None,
        }
    ]


# ── 5. flash_firmware@1.4.6 VBUS D3.11 pre-poweroff check ───────────────────


def test_flash_firmware_v145_vbus_usbnet_preflight(monkeypatch):
    ff = _load_script("flash_firmware_v145_test", FLASH_SCRIPT_DIR, "flash_firmware.py")
    assert ONBOARDED["usb_net"]["init_check_enabled"] is True

    # Case A: Normal online ADB (0e8d:201c, sys.usb.state == "adb") -> zero svc usb mutation
    monkeypatch.setattr(
        ff.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 2, "", "STP_USBNET_DISABLED"),
    )
    shell_calls: list[list[str]] = []
    monkeypatch.setattr(ff, "_adb_getprop", lambda *_a, **_k: "adb")
    monkeypatch.setattr(ff, "_adb_shell_rc", lambda _s, _a, cmd, **_k: (shell_calls.append(cmd), (0, ""))[1])
    ok_norm, info_norm, err_norm = ff._vbus_check_usbnet_clear(
        "SER-1", "1-5.1.3", "adb", needs_adb_poweroff=True, usbnet_unverified=False,
    )
    assert ok_norm is True and err_norm is None and shell_calls == []

    # Case B: Host bridge still has active binding -> refuse BEFORE power off!
    active_status = json.dumps({
        "usbnet_enabled": True,
        "active_bindings": [{"session_id": 5, "device_serial": "SER-1", "usb_devpath": "1-5.1.3"}],
    })
    monkeypatch.setattr(
        ff.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, active_status, ""),
    )
    ok_bind, _info_bind, err_bind = ff._vbus_check_usbnet_clear(
        "SER-1", "1-5.1.3", "adb", needs_adb_poweroff=True, usbnet_unverified=True,
    )
    assert ok_bind is False and "active usb_net binding" in err_bind

    # Case C: Device still in rndis,adb -> resets via svc usb setFunctions and verifies "adb"
    monkeypatch.setattr(
        ff.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, json.dumps({"usbnet_enabled": True, "active_bindings": []}), ""),
    )
    states = iter(["rndis,adb", "adb"])
    monkeypatch.setattr(ff, "_adb_getprop", lambda *_a, **_k: next(states))
    monkeypatch.setattr(ff, "_adb_device_state", lambda *_a, **_k: "device")
    shell_calls.clear()
    ok_reset, info_reset, err_reset = ff._vbus_check_usbnet_clear(
        "SER-1", "1-5.1.3", "adb", needs_adb_poweroff=True, usbnet_unverified=True,
    )
    assert ok_reset is True and err_reset is None
    assert shell_calls == [["svc", "usb", "setFunctions"]]
    assert info_reset["after_usb_state"] == "adb"


def test_scan_usb_devpaths_by_serial_skips_hubs_and_interfaces(tmp_path):
    usb_base = tmp_path / "bus_usb"
    # Root hub & intermediate hub (bDeviceClass=09) must be ignored
    for name, bclass, serial in (
        ("usb1", "09", "0000:00:14.0"),
        ("1-5.1", "09", "HUB-SERIAL"),
        ("1-5.1:1.0", "ff", "INTF-IGNORED"),
        ("1-5.1.1", "00", "AT7QNX6B05000018"),
        ("1-9", "00", "MSW000000J6AU00057"),
    ):
        d = usb_base / name
        d.mkdir(parents=True)
        (d / "bDeviceClass").write_text(bclass + "\n", encoding="utf-8")
        (d / "serial").write_text(serial + "\n", encoding="utf-8")

    found = scan_usb_devpaths_by_serial(sysfs_usb_base=str(usb_base))
    assert found == {
        "AT7QNX6B05000018": "1-5.1.1",
        "MSW000000J6AU00057": "1-9",
    }


def test_teardown_usbnet_session_evidence_passes_probe_result_policy(monkeypatch, tmp_path):
    """teardown_usbnet_session evidence must include mode='disarm' for probe_result_policy."""
    monkeypatch.setattr(
        um,
        "teardown_usbnet_device_side",
        lambda *_a, **_k: {"ok": True, "device_usb_state": "adb"},
    )
    ledger = UsbNetLedger(tmp_path / "usbnet.json")
    td_ev = teardown_usbnet_session(
        adb_path="adb",
        serial="SER42",
        session_id=42,
        generation=3,
        usb_devpath="1-5.1.1",
        ledger=ledger,
        priv_runner=lambda args, **_k: {"ok": True, "rc": 0, "stdout": "", "stderr": "", "data": {}},
    )
    assert td_ev["mode"] == "disarm"
    policy = probe_result_policy(
        "usb_net",
        {"exit_code": 0, "evidence": td_ev},
        platform="MTK",
        model="MLD_NX3",
        script_name="teardown_network",
        script_version="1.0.0",
        package_sha256=None,
        token_valid=True,
    )
    assert policy["trusted"] is True and policy["result"] == "confirmed"
