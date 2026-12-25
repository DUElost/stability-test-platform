"""#4604 regression tests: multi-session teardown disarm & session_id=None detach coverage.

Counterexample from the issue: ledger holds an old ``RELEASING`` session (100) and
a newer ``ACTIVE`` session (101, ``auto_heal_enabled=True``).  Without
``STP_NETWORK_SESSION`` the old script picked the first sorted row as primary,
detached 101 only through the wrapper without marking it ``RELEASING`` /
disabling auto-heal, skipped ``adb unroot``, and heartbeats resurrected RNDIS.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from backend.agent import usb_net_manager as um
from backend.agent.settings import reset_agent_settings_caches
from backend.agent.usb_net_manager import UsbNetLedger, UsbNetRuntimeCoordinator

REPO = Path(__file__).resolve().parents[3]
TEARDOWN_SCRIPT_DIR = REPO / "backend" / "agent" / "scripts" / "teardown_network"


@pytest.fixture(autouse=True)
def _reset_settings_caches():
    reset_agent_settings_caches()
    yield
    reset_agent_settings_caches()


def _load_teardown_module(name: str = "teardown_network_4604"):
    sys.path.insert(0, str(TEARDOWN_SCRIPT_DIR))
    sys.path.insert(0, str(REPO / "backend"))
    sys.path.insert(0, str(REPO / "backend/agent"))
    sys.modules.pop("_adb", None)
    spec = importlib.util.spec_from_file_location(name, TEARDOWN_SCRIPT_DIR / "teardown_network.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _detach_sid_from_args(args: list[str]) -> int | None:
    if "usbnet-detach" not in args or "--session-id" not in args:
        return None
    try:
        return int(args[args.index("--session-id") + 1])
    except (TypeError, ValueError, IndexError):
        return None


def _priv_runner(calls: list[list[str]], *, fail_detach_sids: set[int] | None = None):
    failing = fail_detach_sids or set()

    def runner(args, **_kwargs):
        calls.append(list(args))
        sid = _detach_sid_from_args(list(args))
        if sid in failing:
            return {"ok": False, "rc": 1, "stdout": "", "stderr": "detach failed", "data": None}
        return {"ok": True, "rc": 0, "stdout": "", "stderr": "", "data": {}}

    return runner


def _detach_session_ids(priv_calls: list[list[str]]) -> set[int]:
    ids: set[int] = set()
    for args in priv_calls:
        sid = _detach_sid_from_args(args)
        if sid is not None:
            ids.add(sid)
    return ids


def _patch_teardown_env(monkeypatch, tmp_path, *, serial: str) -> UsbNetLedger:
    ledger_path = tmp_path / "usbnet-sessions.json"
    monkeypatch.setenv("STP_USB_NET_LEDGER_PATH", str(ledger_path))
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    monkeypatch.setenv("STP_DEVICE_SERIAL", serial)
    monkeypatch.setenv("STP_STEP_PARAMS", json.dumps({"mode": "disarm"}))
    monkeypatch.delenv("STP_NETWORK_SESSION", raising=False)
    reset_agent_settings_caches()
    return UsbNetLedger(ledger_path)


def _seed_old_releasing(ledger: UsbNetLedger, *, serial: str) -> None:
    ledger.register_provisioning(
        session_id=100,
        generation=1,
        serial=serial,
        usb_devpath="1-1.1",
        prior_wifi_on="1",
        prior_root_uid="2000",
        root_elevated_by_session=True,
    )
    ledger.update_entry(
        100,
        status="RELEASING",
        auto_heal_enabled=False,
        local_teardown_confirmed=True,
        local_teardown_evidence={
            "mode": "disarm",
            "readback": "clear",
            "kind": "ok",
            "success": True,
            "device_usb_state": "adb",
            "host_bridge_detached": True,
        },
    )


def _seed_new_active(ledger: UsbNetLedger, *, serial: str, root_elevated: bool = False) -> None:
    ledger.register_provisioning(
        session_id=101,
        generation=2,
        serial=serial,
        usb_devpath="1-1.1",
        prior_root_uid="2000" if root_elevated else None,
        root_elevated_by_session=root_elevated,
    )
    ledger.update_entry(101, status="ACTIVE", auto_heal_enabled=True)


def _install_adb_fakes(
    monkeypatch,
    *,
    adb_calls: list[list[str]],
    priv_calls: list[list[str]],
    patch_run_priv: bool = True,
):
    def fake_run_adb(_adb, _serial, args, **_k):
        adb_calls.append(list(args))
        if args == ["shell", "id", "-u"]:
            return 0, "2000", ""
        if args == ["get-state"]:
            return 0, "device", ""
        return 0, "", ""

    monkeypatch.setattr(um, "_run_adb", fake_run_adb)
    monkeypatch.setattr(um, "_wait_for_adb_device", lambda *_a, **_k: True)
    monkeypatch.setattr(
        um,
        "teardown_usbnet_device_side",
        lambda *_a, **_k: {
            "ok": True,
            "device_usb_state": "adb",
            "wifi_restore_attempted": True,
            "wifi_restore_ok": True,
            "wifi_restore_error": None,
            "error": None,
        },
    )
    runner = _priv_runner(priv_calls)
    if patch_run_priv:
        monkeypatch.setattr(um, "run_priv_usbnet", runner)
    return runner


def test_run_disarm_clears_old_releasing_and_new_active_session_then_unroots(
    monkeypatch, tmp_path, capsys,
):
    td_mod = _load_teardown_module()
    ledger = _patch_teardown_env(monkeypatch, tmp_path, serial="DEV1")
    _seed_old_releasing(ledger, serial="DEV1")
    # Active row inherits an already-rooted device (root elevated by old session 100)
    _seed_new_active(ledger, serial="DEV1", root_elevated=False)

    adb_calls: list[list[str]] = []
    priv_calls: list[list[str]] = []
    runner = _install_adb_fakes(monkeypatch, adb_calls=adb_calls, priv_calls=priv_calls)
    monkeypatch.setattr(td_mod, "run_priv_usbnet", runner)
    monkeypatch.setattr(td_mod, "_read_device_usb_state", lambda: "rndis,adb")
    monkeypatch.setattr(td_mod, "_probe_host_bridge_detached", lambda *_a, **_k: (False, "bound"))

    td_mod._run_disarm("DEV1", {}, {})
    out = json.loads(capsys.readouterr().out)

    assert out["success"] is True
    assert out["disarm_result"] == "confirmed"
    assert _detach_session_ids(priv_calls) == {100, 101}
    assert adb_calls.count(["unroot"]) == 1

    after_101 = ledger.get_entry(101)
    assert after_101 is not None
    assert after_101["status"] == "RELEASING"
    assert after_101["auto_heal_enabled"] is False
    assert after_101["local_teardown_confirmed"] is True
    assert after_101["local_teardown_evidence"]["mode"] == "disarm"

    after_100 = ledger.get_entry(100)
    assert after_100 is not None
    assert after_100["status"] == "RELEASING"
    assert after_100["auto_heal_enabled"] is False
    assert after_100["local_teardown_confirmed"] is True

    # Heartbeat self-heal must have no ACTIVE/auto-heal candidate left to resurrect RNDIS.
    coord = UsbNetRuntimeCoordinator(
        api_url="http://cp.invalid",
        host_id="h-4604",
        adb_path="adb",
        ledger=ledger,
        priv_runner=runner,
    )
    calls_before = len(priv_calls)
    coord._run_bounded_self_heal(online_serials={"DEV1"}, target_serial="DEV1")
    assert len(priv_calls) == calls_before
    assert not any("setFunctions" in " ".join(args) for args in adb_calls)


def test_teardown_usbnet_session_none_detaches_and_records_every_tracked_binding(
    monkeypatch, tmp_path,
):
    ledger = UsbNetLedger(tmp_path / "usbnet-4604.json")
    ledger.register_provisioning(
        session_id=200,
        generation=1,
        serial="DEV2",
        usb_devpath="1-2.1",
    )
    ledger.update_entry(
        200,
        status="RELEASING",
        auto_heal_enabled=False,
        local_teardown_confirmed=True,
    )
    ledger.register_provisioning(
        session_id=201,
        generation=2,
        serial="DEV2",
        usb_devpath="1-2.1",
        prior_root_uid="2000",
        root_elevated_by_session=True,
    )
    ledger.update_entry(201, status="ACTIVE", auto_heal_enabled=True)

    adb_calls: list[list[str]] = []
    priv_calls: list[list[str]] = []
    runner = _install_adb_fakes(monkeypatch, adb_calls=adb_calls, priv_calls=priv_calls)

    res = um.teardown_usbnet_session(
        adb_path="adb",
        serial="DEV2",
        ledger=ledger,
        priv_runner=runner,
    )

    assert res["success"] is True
    assert res["host_bridge_detached"] is True
    assert _detach_session_ids(priv_calls) == {200, 201}
    assert adb_calls.count(["unroot"]) == 1
    for sid in (200, 201):
        entry = ledger.get_entry(sid)
        assert entry is not None
        assert entry["status"] == "RELEASING"
        assert entry["auto_heal_enabled"] is False
        assert entry["local_teardown_confirmed"] is True
        assert entry["local_teardown_evidence"]["mode"] == "disarm"
        assert entry["local_teardown_evidence"]["success"] is True
        assert entry["local_teardown_evidence"]["host_bridge_detached"] is True


def test_teardown_usbnet_session_none_fails_when_any_extra_detach_fails(monkeypatch, tmp_path):
    ledger = UsbNetLedger(tmp_path / "usbnet-4604-fail.json")
    ledger.register_provisioning(
        session_id=300,
        generation=1,
        serial="DEV3",
        usb_devpath="1-3.1",
    )
    ledger.update_entry(300, status="RELEASING", auto_heal_enabled=False)
    ledger.register_provisioning(
        session_id=301,
        generation=2,
        serial="DEV3",
        usb_devpath="1-3.1",
    )
    ledger.update_entry(301, status="ACTIVE", auto_heal_enabled=True)

    adb_calls: list[list[str]] = []
    priv_calls: list[list[str]] = []
    _install_adb_fakes(
        monkeypatch, adb_calls=adb_calls, priv_calls=priv_calls, patch_run_priv=False,
    )
    failing_runner = _priv_runner(priv_calls, fail_detach_sids={300})

    res = um.teardown_usbnet_session(
        adb_path="adb",
        serial="DEV3",
        ledger=ledger,
        priv_runner=failing_runner,
    )

    assert res["success"] is False
    assert res["host_bridge_detached"] is False
    assert res["readback"] == "footprint"
    assert res["evidence"]["success"] is False
    assert _detach_session_ids(priv_calls) == {300, 301}
    for sid in (300, 301):
        entry = ledger.get_entry(sid)
        assert entry is not None
        assert entry["status"] == "RELEASING"
        assert entry["auto_heal_enabled"] is False
        assert entry["local_teardown_confirmed"] is False
