"""Unit tests for backend/agent/scripts/flash_firmware_unisoc_bsl_vbus/."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "flash_firmware_unisoc_bsl_vbus"
    / "flash_firmware_unisoc_bsl_vbus.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "flash_firmware_unisoc_bsl_vbus_under_test", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def mod(monkeypatch, tmp_path_factory):
    from backend.agent.tests.firmware_cache_testkit import install_identity_firmware_cache

    loaded = _load_module()
    install_identity_firmware_cache(monkeypatch, loaded, arity=3)
    monkeypatch.setenv("STP_AGENT_INSTALL_DIR", str(tmp_path_factory.mktemp("agent-install")))
    return loaded


def _write_firmware(root: Path, version: str = "P532AA_TEST_V1") -> tuple[Path, Path]:
    version_dir = root / "P532AA" / version
    images = version_dir / "images"
    (images / "raw").mkdir(parents=True, exist_ok=True)
    (images / "bsl").mkdir(parents=True, exist_ok=True)
    plan = {
        "fdl": {
            "fdl1": {"file": "fdl1-sign.bin", "base": "0x65008000"},
            "fdl2": {"file": "edk2-fdl2-sign.bin", "base": "0xBDFFFE00"},
        },
        "erases": ["splloader", "uboot_log", "sd_klog", "misc", "sysdumpdb", "metadata"],
        "entries": [
            {"id": "FDL", "file": "fdl1-sign.bin", "sparse": False, "partitions": [], "flush_type": "FDL"},
            {"id": "FDL2", "file": "edk2-fdl2-sign.bin", "sparse": False, "partitions": [], "flush_type": "NAND_FDL"},
            {"id": "SPLLoaderUFS", "file": "u-boot-spl-ufs.bin", "sparse": False,
             "partitions": ["splloader"], "flush_type": "UBOOT_LOADER2"},
            {"id": "BOOT", "file": "boot.img", "sparse": False, "partitions": ["boot_a"], "flush_type": "CODE2"},
            {"id": "UBOOT", "file": "edk2.bin", "sparse": False, "partitions": ["uboot_a"], "flush_type": "CODE2"},
            {"id": "Modem_NR_DELTANV", "file": "deltanv.bin", "sparse": False,
             "partitions": ["nr_deltanv_a"], "flush_type": "CODE2", "preserve": True},
            {"id": "ProdNV", "file": "prodnv.img", "sparse": False, "partitions": ["prodnv"],
             "flush_type": "CODE2", "preserve": True},
            {"id": "Persist", "file": "persist.img", "sparse": False, "partitions": ["persist"],
             "flush_type": "YAFFS_IMG2", "preserve": True},
            {"id": "UserData", "file": "userdata.img", "sparse": False,
             "partitions": ["userdata"], "flush_type": "YAFFS_IMG2", "preserve": True},
            {"id": "Super", "file": "super.img", "raw": "raw/super.img", "sparse": True,
             "partitions": ["super"], "flush_type": "YAFFS_IMG2"},
            {"id": "Cache", "file": "cache.img", "raw": "raw/cache.img", "sparse": True,
             "partitions": ["cache"], "flush_type": "YAFFS_IMG2"},
            {"id": "BlackBox", "file": "blackbox.img", "raw": "raw/blackbox.img", "sparse": True,
             "partitions": ["blackbox"], "flush_type": "YAFFS_IMG2"},
        ],
    }
    (images / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    for name in (
        "fdl1-sign.bin", "edk2-fdl2-sign.bin", "u-boot-spl-ufs.bin", "boot.img",
        "edk2.bin", "deltanv.bin", "prodnv.img", "persist.img", "userdata.img",
        "raw/super.img", "raw/cache.img", "raw/blackbox.img",
    ):
        (images / name).write_bytes(b"x")
    (images / "bsl" / "super_trimmed.img").write_bytes(b"T" * 4096)
    manifest = {
        "platform": "unisoc",
        "family": "P532AA",
        "version": version,
        "version_prop": "ro.custom.build.version",
        "models": ["P532AA", "p532a_64only"],
        "images_dir": "images",
        "plan": "images/plan.json",
    }
    (version_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return version_dir, images


def _slot():
    return {"hub_location": "1-10.1", "port": 4, "gate_port": "1-10.1.4"}


def _power_result(action: str, slot: dict, serial: str = "JS123") -> dict:
    echo = {"serial": serial, "hub_location": slot["hub_location"],
            "port": slot["port"], "action": action}
    return {
        "action": action, "ok": True, "rc": 0,
        "tail": f"STP_USB_POWER_OK serial={serial} location={slot['hub_location']} "
                f"port={slot['port']} action={action}",
        "echo": echo, "slot_refused": False, "seconds": 0.01,
    }


def _patch_run_env(monkeypatch, mod, *, slot=None, tool_side_effect=None, calls=None):
    slot = slot or _slot()
    calls = calls if calls is not None else []
    monkeypatch.setattr(mod, "resolve_spd_dump", lambda route=None: "/tools/spd_dump_vbus")
    monkeypatch.setattr(mod, "_load_vbus_slot", lambda serial, path=None: (slot, None))
    monkeypatch.setattr(mod, "_priv_has_usb_power", lambda: True)
    monkeypatch.setattr(mod, "_adb_device_state", lambda *a, **k: "no-device")
    monkeypatch.setattr(mod, "_slot_port_occupant", lambda *a, **k: None)
    monkeypatch.setattr(mod, "check_no_unisoc_download_port", lambda **kw: [])
    monkeypatch.setattr(mod, "acquire_host_lock", lambda *a, **k: 99)
    monkeypatch.setattr(mod, "_release_host_lock", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_cs_request_enter", lambda **kw: None)
    monkeypatch.setattr(mod, "_cs_request_exit", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_sleep_with_progress", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_wait_download_port_clear", lambda *a, **k: None)
    monkeypatch.setattr(mod, "wait_boot_completed", lambda *a, **k: 8.0)
    monkeypatch.setattr(mod, "_wait_boot_stabilize", lambda *a, **k: 0.5)

    def fake_usb_power(serial, action, s):
        calls.append(action)
        return _power_result(action, s, serial)

    monkeypatch.setattr(mod, "_usb_power", fake_usb_power)

    def fake_run_tool(cmd, serial, s, progress, log, **kw):
        flash_state = kw.get("flash_state")
        if flash_state is not None:
            flash_state["power_on_issued"] = True
        on = fake_usb_power(serial, "on", s)
        if flash_state is not None and on.get("ok"):
            flash_state["power_on_ok"] = True
        if kw.get("vbus_report") is not None:
            kw["vbus_report"]["power_actions"].append(dict(on, phase="on"))
        calls.append(("cmd", list(cmd)))
        if tool_side_effect:
            tool_side_effect(cmd)
        return 12.5

    monkeypatch.setattr(mod, "run_spd_dump_vbus", fake_run_tool)

    def fake_run_adb(adb, serial, args, timeout=30):
        if args == ["root"]:
            return (0, "", "")
        if args == ["shell", "id"]:
            return (0, "uid=0(root) gid=0(root)", "")
        return (0, "", "")

    monkeypatch.setattr(mod, "run_adb", fake_run_adb)
    props = {
        "ro.custom.build.version": "P532AA_TEST_V1",
        "ro.build.type": "userdebug",
        "ro.build.version.incremental": "231",
    }
    monkeypatch.setattr(mod, "getprop", lambda adb, serial, prop: props.get(prop, ""))
    return calls


def test_vbus_params_require_trigger_mode_and_bounds(mod):
    with pytest.raises(mod.FlashRejectedError):
        mod._vbus_params({})
    with pytest.raises(mod.FlashRejectedError):
        mod._vbus_params({"trigger_mode": "adb_reboot"})
    cfg = mod._vbus_params({"trigger_mode": "vbus_cycle"})
    assert cfg == {"off_settle_seconds": 5, "entry_wait_seconds": 60}
    with pytest.raises(mod.FlashRejectedError):
        mod._vbus_params({"trigger_mode": "vbus_cycle", "vbus_off_settle_seconds": 0})
    with pytest.raises(mod.FlashRejectedError):
        mod._vbus_params({"trigger_mode": "vbus_cycle", "entry_wait_seconds": 999})


def test_resolve_firmware_target_offline_explicit_and_latest(tmp_path, mod):
    version_dir, _images = _write_firmware(tmp_path)
    _vd, _img, manifest, route = mod.resolve_firmware_target(
        {"firmware_dir": str(version_dir), "model": "P532AA"}
    )
    assert manifest["version"] == "P532AA_TEST_V1"
    assert route["version"] == "P532AA_TEST_V1"

    root = tmp_path / "fwroot"
    latest = root / "P532AA" / "latest.json"
    latest.parent.mkdir(parents=True)
    latest.write_text(json.dumps({"version": "P532AA_TEST_V1",
                                  "versions": {"P532AA": "P532AA_TEST_V1"}}), encoding="utf-8")
    # Point at generated tree through the root family dir
    import shutil
    shutil.copytree(version_dir.parent / "P532AA_TEST_V1", root / "P532AA" / "P532AA_TEST_V1")
    _vd, _img, manifest, route = mod.resolve_firmware_target(
        {"family": "P532AA", "model": "P532AA", "firmware_root": str(root)}
    )
    assert route["version"] == "P532AA_TEST_V1"
    assert manifest["platform"] == "unisoc"
    with pytest.raises(mod.FlashRejectedError):
        mod.resolve_firmware_target({"firmware_dir": str(version_dir), "model": "WRONG"})


def test_load_vbus_slot_validation(tmp_path, mod):
    slot, err = mod._load_vbus_slot("S1", str(tmp_path / "missing.json"))
    assert slot is None and "not found" in err
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"schema": 1, "slots": [
        {"serial": "S1", "hub_location": "1-10.1", "port": 4}
    ]}), encoding="utf-8")
    slot, err = mod._load_vbus_slot("S1", str(good))
    assert err is None and slot == {"hub_location": "1-10.1", "port": 4, "gate_port": "1-10.1.4"}
    dup = tmp_path / "dup.json"
    dup.write_text(json.dumps({"schema": 1, "slots": [
        {"serial": "S1", "hub_location": "1-10.1", "port": 4},
        {"serial": "S1", "hub_location": "1-10.2", "port": 4},
    ]}), encoding="utf-8")
    slot, err = mod._load_vbus_slot("S1", str(dup))
    assert slot is None and "duplicate" in err


def test_slot_port_occupant_accepts_absent_or_unisoc_gadget(tmp_path, mod):
    base = tmp_path / "usb"
    port = base / "1-10.1.4"
    assert mod._slot_port_occupant("1-10.1.4", str(base)) is None
    port.mkdir(parents=True)
    (port / "idVendor").write_text("1782\n")
    (port / "idProduct").write_text("4d00\n")
    assert mod._slot_port_occupant("1-10.1.4", str(base)) is None
    (port / "idVendor").write_text("18d1\n")
    (port / "idProduct").write_text("4ee8\n")
    assert mod._slot_port_occupant("1-10.1.4", str(base)) == "18d1:4ee8"


def test_build_spd_dump_args_vbus_entry_and_protected_filter(tmp_path, mod):
    _vd, images = _write_firmware(tmp_path)
    spec = mod._load_flash_spec(
        str(images), storage_type="ufs", include_spl=True, include_deltanv=True
    )
    cmd = mod.build_spd_dump_args(
        "/tools/spd_dump_vbus", str(images),
        str(images / "bsl" / "super_trimmed.img"),
        spec=spec, usb_port="1-10.1.4", entry_wait_seconds=42,
    )
    assert cmd[:4] == ["/tools/spd_dump_vbus", "--vbus-entry", "--usb-port", "1-10.1.4"]
    assert "--wait" in cmd and cmd[cmd.index("--wait") + 1] == "42"
    writes = [cmd[i + 1] for i in range(len(cmd)) if cmd[i] == "write_part"]
    assert "userdata" in writes and "super" in writes
    assert "prodnv" not in writes and "persist" not in writes
    assert "nr_deltanv_a" in writes  # flash_deltanv default true
    assert cmd[-1] == "reset"


def test_run_happy_path_records_vbus_and_verifies(tmp_path, monkeypatch, mod):
    version_dir, _images = _write_firmware(tmp_path)
    calls = _patch_run_env(monkeypatch, mod)
    result = mod.run(
        {
            "trigger_mode": "vbus_cycle",
            "firmware_dir": str(version_dir),
            "verify_build_type": "userdebug",
            "verify_wait_seconds": 10,
            "lock_timeout_seconds": 60,
            "spd_dump_timeout_seconds": 60,
        },
        "JS123",
        mod.Progress(),
        [],
    )
    metrics = result["metrics"]
    assert metrics["trigger_mode"] == "vbus_cycle"
    assert metrics["post_version"] == "P532AA_TEST_V1"
    assert metrics["post_build_type"] == "userdebug"
    assert metrics["vbus"]["slot"]["gate_port"] == "1-10.1.4"
    assert [a["action"] for a in metrics["vbus"]["power_actions"]] == ["off", "on"]
    assert "off" in calls and "on" in calls
    cmd = next(c for c in calls if isinstance(c, tuple))[1]
    assert "--vbus-entry" in cmd


def test_run_failure_after_power_on_isolates_slot(tmp_path, monkeypatch, mod):
    version_dir, _images = _write_firmware(tmp_path)
    calls = _patch_run_env(
        monkeypatch, mod,
        tool_side_effect=lambda cmd: (_ for _ in ()).throw(RuntimeError("tool failed")),
    )
    with pytest.raises(RuntimeError, match="tool failed"):
        mod.run(
            {
                "trigger_mode": "vbus_cycle",
                "firmware_dir": str(version_dir),
                "verify_wait_seconds": 10,
                "lock_timeout_seconds": 60,
                "spd_dump_timeout_seconds": 60,
            },
            "JS123",
            mod.Progress(),
            [],
        )
    assert calls.count("off") >= 2  # pre-off + isolate
    assert calls.count("on") == 1


def test_run_dry_run_does_not_touch_power(tmp_path, monkeypatch, mod):
    version_dir, _images = _write_firmware(tmp_path)
    calls = _patch_run_env(monkeypatch, mod)
    res = mod.run(
        {"trigger_mode": "vbus_cycle", "firmware_dir": str(version_dir), "dry_run": True},
        "JS123", mod.Progress(), [],
    )
    assert res["metrics"]["dry_run"] is True
    assert calls == []
    assert res["metrics"]["vbus"]["slot"]["gate_port"] == "1-10.1.4"


def test_run_rejects_adb_visible_device(tmp_path, monkeypatch, mod):
    version_dir, _images = _write_firmware(tmp_path)
    _patch_run_env(monkeypatch, mod)
    monkeypatch.setattr(mod, "_adb_device_state", lambda *a, **k: "device")
    with pytest.raises(mod.FlashRejectedError, match="visible to adb"):
        mod.run(
            {"trigger_mode": "vbus_cycle", "firmware_dir": str(version_dir)},
            "JS123", mod.Progress(), [],
        )


def test_run_spd_dump_vbus_verifies_port_binding_and_powers_on(monkeypatch, mod):
    slot = _slot()
    calls = []
    monkeypatch.setattr(
        mod, "_usb_power",
        lambda serial, action, s: (calls.append(action) or _power_result(action, s, serial)),
    )
    script = (
        "import sys, time\n"
        "print('vbus entry: ready hotplug=1 port=1-10.1.4', flush=True)\n"
        "print('Opened 1782:4d00 on usb-port 1-10.1.4', flush=True)\n"
        "print('vbus entry: step1 ack (0x00d4)', flush=True)\n"
        "print('load_partition: boot_a, target: 0x0, written: 0x10', flush=True)\n"
        "time.sleep(0.7)\n"
    )
    report = {"power_actions": []}
    elapsed = mod.run_spd_dump_vbus(
        [sys.executable, "-u", "-c", script], "JS123", slot, mod.Progress(), [],
        timeout_seconds=10, expected_usb_port="1-10.1.4", vbus_report=report,
    )
    assert elapsed >= 0
    assert calls == ["on"]
    assert report["power_actions"][0]["action"] == "on"


def test_run_spd_dump_vbus_wrong_port_fails(mod, monkeypatch):
    slot = _slot()
    monkeypatch.setattr(mod, "_usb_power", lambda serial, action, s: _power_result(action, s, serial))
    script = ("import time\n"
              "print('vbus entry: ready hotplug=1 port=1-10.2.4', flush=True)\n"
              "print('Opened 1782:4d00 on usb-port 1-10.2.4', flush=True)\n"
              "time.sleep(0.7)\n")
    with pytest.raises(RuntimeError, match="unexpected USB port"):
        mod.run_spd_dump_vbus(
            [sys.executable, "-u", "-c", script], "JS123", slot, mod.Progress(), [],
            timeout_seconds=10, expected_usb_port="1-10.1.4",
        )


def test_run_spd_dump_vbus_early_exit_does_not_power_on(mod, monkeypatch):
    slot = _slot()
    called = []
    monkeypatch.setattr(
        mod, "_usb_power",
        lambda serial, action, s: (called.append(action) or _power_result(action, s, serial)),
    )
    with pytest.raises(RuntimeError, match="exited prematurely"):
        mod.run_spd_dump_vbus(
            [sys.executable, "-c", "import sys; sys.exit(3)"], "JS123", slot,
            mod.Progress(), [], timeout_seconds=10, expected_usb_port="1-10.1.4",
        )
    assert called == []


def _marker_path() -> Path:
    return Path(os.environ["STP_AGENT_INSTALL_DIR"]) / "usb-power-isolated" / "JS123.json"


def _read_marker() -> dict:
    return json.loads(_marker_path().read_text(encoding="utf-8"))


def _run_args(version_dir: Path) -> dict:
    return {
        "trigger_mode": "vbus_cycle",
        "firmware_dir": str(version_dir),
        "verify_build_type": "userdebug",
        "verify_wait_seconds": 10,
        "lock_timeout_seconds": 60,
        "spd_dump_timeout_seconds": 60,
    }


def test_sigterm_during_critical_flash_reaps_child_then_isolates_and_marks(
    tmp_path, monkeypatch, mod,
):
    version_dir, _images = _write_firmware(tmp_path)
    calls: list = []
    monkeypatch.setenv("STP_JOB_ID", "4242")
    real_run_spd_dump_vbus = mod.run_spd_dump_vbus

    pid_file = tmp_path / "child.pid"
    child_script = (
        "import os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "print('vbus entry: ready hotplug=1 port=1-10.1.4', flush=True)\n"
        "print('Opened 1782:4d00 on usb-port 1-10.1.4', flush=True)\n"
        "time.sleep(60)\n"
    )
    _patch_run_env(monkeypatch, mod, calls=calls)
    monkeypatch.setattr(
        mod,
        "build_spd_dump_args",
        lambda *a, **k: [sys.executable, "-u", "-c", child_script, str(pid_file)],
    )
    monkeypatch.setattr(mod, "run_spd_dump_vbus", real_run_spd_dump_vbus)

    released: list = []
    cs_exits: list = []
    monkeypatch.setattr(mod, "acquire_host_lock", lambda *a, **k: 99)
    monkeypatch.setattr(mod, "_release_host_lock", lambda *a, **k: released.append(True))
    monkeypatch.setattr(mod, "_cs_request_enter", lambda **kw: "rid-critical")
    monkeypatch.setattr(
        mod, "_cs_request_exit",
        lambda rid, timeout_seconds=10.0: cs_exits.append((rid, timeout_seconds)),
    )

    on_called = threading.Event()
    child_alive_at_isolate: list = []
    base_power = mod._usb_power

    def tracking_power(serial, action, slot):
        if action == "off" and on_called.is_set() and pid_file.exists():
            pid = int(pid_file.read_text(encoding="utf-8"))
            try:
                os.kill(pid, 0)
                child_alive_at_isolate.append(True)
            except ProcessLookupError:
                child_alive_at_isolate.append(False)
        result = base_power(serial, action, slot)
        if action == "on":
            on_called.set()
        return result

    monkeypatch.setattr(mod, "_usb_power", tracking_power)

    def fire_signal():
        assert on_called.wait(timeout=5.0)
        time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=fire_signal, daemon=True)
    sender.start()
    try:
        with pytest.raises(mod._TerminationSignal) as exc_info:
            mod.run(_run_args(version_dir), "JS123", mod.Progress(), [])
    finally:
        sender.join(timeout=2.0)

    assert exc_info.value.signal_name == "SIGTERM"
    assert child_alive_at_isolate == [False]
    assert calls.count("on") == 1
    assert calls.count("off") >= 2
    assert released
    assert cs_exits and cs_exits[0][0] == "rid-critical"
    marker = _read_marker()
    assert marker["serial"] == "JS123"
    assert marker["slot"] == "1-10.1:4"
    assert marker["job_id"] == "4242"
    assert marker["reason"] == "signal:SIGTERM"
    assert marker["power_off_ok"] is True
    assert marker["time"]


def test_sigterm_before_critical_section_does_not_touch_power_or_marker(
    tmp_path, monkeypatch, mod,
):
    version_dir, _images = _write_firmware(tmp_path)
    calls: list = []
    released: list = []
    cs_exits: list = []
    _patch_run_env(monkeypatch, mod, calls=calls)
    monkeypatch.setattr(mod, "acquire_host_lock", lambda *a, **k: 99)
    monkeypatch.setattr(mod, "_release_host_lock", lambda *a, **k: released.append(True))
    monkeypatch.setattr(
        mod, "_cs_request_exit",
        lambda rid, timeout_seconds=10.0: cs_exits.append((rid, timeout_seconds)),
    )

    def signal_before_cs(**kw):
        os.kill(os.getpid(), signal.SIGTERM)
        return "rid-never"

    monkeypatch.setattr(mod, "_cs_request_enter", signal_before_cs)
    with pytest.raises(mod._TerminationSignal):
        mod.run(_run_args(version_dir), "JS123", mod.Progress(), [])

    assert calls == []
    assert released
    assert cs_exits == []
    assert not _marker_path().exists()


def test_sigterm_after_successful_verification_does_not_isolate_and_clears_marker(
    tmp_path, monkeypatch, mod,
):
    version_dir, _images = _write_firmware(tmp_path)
    calls: list = []
    released: list = []
    cs_exits: list = []
    _patch_run_env(monkeypatch, mod, calls=calls)
    monkeypatch.setattr(mod, "acquire_host_lock", lambda *a, **k: 99)
    monkeypatch.setattr(mod, "_release_host_lock", lambda *a, **k: released.append(True))
    monkeypatch.setattr(mod, "_cs_request_enter", lambda **kw: "rid-success")

    marker_api = mod._usb_power_isolation_api()
    marker_api.write_marker(marker_api.build_marker(
        serial="JS123", slot="1-10.1:4", job_id="1", reason="failure:RuntimeError",
    ))
    assert _marker_path().exists()

    def signal_after_success(rid, timeout_seconds=10.0):
        cs_exits.append((rid, timeout_seconds))
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(mod, "_cs_request_exit", signal_after_success)
    with pytest.raises(mod._TerminationSignal):
        mod.run(_run_args(version_dir), "JS123", mod.Progress(), [])

    assert calls.count("on") == 1
    assert calls.count("off") == 1, "成功核验后不得再执行 usb-power off 隔离"
    assert released
    assert len(cs_exits) == 1
    assert not _marker_path().exists()


def test_failure_after_power_on_writes_marker_and_success_clears_it(
    tmp_path, monkeypatch, mod,
):
    version_dir, _images = _write_firmware(tmp_path)
    monkeypatch.setenv("STP_JOB_ID", "5151")
    calls: list = []
    _patch_run_env(
        monkeypatch, mod, calls=calls,
        tool_side_effect=lambda cmd: (_ for _ in ()).throw(RuntimeError("tool failed")),
    )
    with pytest.raises(RuntimeError, match="tool failed"):
        mod.run(_run_args(version_dir), "JS123", mod.Progress(), [])
    marker = _read_marker()
    assert marker["reason"] == "failure:RuntimeError"
    assert marker["job_id"] == "5151"
    assert marker["power_off_ok"] is True

    calls2: list = []
    _patch_run_env(monkeypatch, mod, calls=calls2)
    result = mod.run(_run_args(version_dir), "JS123", mod.Progress(), [])
    assert result["metrics"]["post_version"] == "P532AA_TEST_V1"
    assert not _marker_path().exists()


def test_sigterm_in_pre_on_window_reaps_child_without_power_or_marker(
    tmp_path, monkeypatch, mod,
):
    version_dir, _images = _write_firmware(tmp_path)
    calls: list = []
    real_run_spd_dump_vbus = mod.run_spd_dump_vbus
    pid_file = tmp_path / "pre_on_child.pid"
    child_script = (
        "import os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    _patch_run_env(monkeypatch, mod, calls=calls)
    monkeypatch.setattr(
        mod,
        "build_spd_dump_args",
        lambda *a, **k: [sys.executable, "-u", "-c", child_script, str(pid_file)],
    )
    monkeypatch.setattr(mod, "run_spd_dump_vbus", real_run_spd_dump_vbus)
    released: list = []
    cs_exits: list = []
    monkeypatch.setattr(mod, "acquire_host_lock", lambda *a, **k: 99)
    monkeypatch.setattr(mod, "_release_host_lock", lambda *a, **k: released.append(True))
    monkeypatch.setattr(mod, "_cs_request_enter", lambda **kw: "rid-pre-on")
    monkeypatch.setattr(
        mod, "_cs_request_exit",
        lambda rid, timeout_seconds=10.0: cs_exits.append((rid, timeout_seconds)),
    )

    def fire_signal():
        for _ in range(250):
            if pid_file.exists():
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(0.01)

    sender = threading.Thread(target=fire_signal, daemon=True)
    sender.start()
    try:
        with pytest.raises(mod._TerminationSignal) as exc_info:
            mod.run(_run_args(version_dir), "JS123", mod.Progress(), [])
    finally:
        sender.join(timeout=2.0)

    assert exc_info.value.signal_name == "SIGTERM"
    assert exc_info.value.isolation_result == {"isolated": False, "skipped": True}
    assert calls == ["off"], "临界区前/上电前 SIGTERM 不得执行 usb-power on 或隔离 off"
    assert released
    assert cs_exits and cs_exits[0][0] == "rid-pre-on"
    assert not _marker_path().exists()
    pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_main_reports_accurate_signal_isolation_message(monkeypatch, capsys, mod):
    exc = mod._TerminationSignal(signal.SIGTERM)
    exc.isolation_result = {
        "isolated": True,
        "power_off_ok": True,
        "marker": {"serial": "JS123", "slot": "1-10.1:4", "job_id": "1",
                   "time": "2026-12-24T00:00:00+00:00", "reason": "signal:SIGTERM",
                   "power_off_ok": True},
    }
    monkeypatch.setattr(mod, "_params", lambda: {})
    monkeypatch.setattr(mod, "run", lambda *a, **k: (_ for _ in ()).throw(exc))
    monkeypatch.setenv("STP_DEVICE_SERIAL", "JS123")
    monkeypatch.setattr(sys, "argv", ["flash_firmware_unisoc_bsl_vbus.py"])

    mod.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert "slot isolated by usb-power off" in payload["error_message"]
    assert payload["metrics"]["isolated"] is True
    assert payload["metrics"]["isolation_marker"]["slot"] == "1-10.1:4"

    exc2 = mod._TerminationSignal(signal.SIGTERM)
    exc2.isolation_result = {"isolated": False, "power_off_ok": False, "marker": None}
    monkeypatch.setattr(mod, "run", lambda *a, **k: (_ for _ in ()).throw(exc2))
    mod.main()
    payload2 = json.loads(capsys.readouterr().out)
    assert "slot isolation FAILED" in payload2["error_message"]
    assert payload2["metrics"]["isolated"] is False


def test_run_spd_dump_vbus_requires_ready_before_power_on(monkeypatch, mod):
    slot = _slot()
    called = []
    monkeypatch.setattr(
        mod, "_usb_power",
        lambda serial, action, s: (called.append(action) or _power_result(action, s, serial)),
    )
    monkeypatch.setattr(mod, "_VBUS_READY_TIMEOUT_SECONDS", 0.2)
    log: list = []
    script = (
        "import sys, time\n"
        "print('DIAG_BEFORE_READY', file=sys.stderr, flush=True)\n"
        "time.sleep(5)\n"
    )
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="did not report vbus entry ready") as exc_info:
        mod.run_spd_dump_vbus(
            [sys.executable, "-u", "-c", script],
            "JS123", slot, mod.Progress(), log,
            timeout_seconds=5, expected_usb_port="1-10.1.4",
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"ready timeout should not block on live reader join: {elapsed:.2f}s"
    assert "DIAG_BEFORE_READY" in str(exc_info.value)
    assert any("DIAG_BEFORE_READY" in line for line in log)
    assert called == []


def test_run_spd_dump_vbus_deadline_timeout_keeps_tail(monkeypatch, mod):
    slot = _slot()
    called = []
    monkeypatch.setattr(
        mod, "_usb_power",
        lambda serial, action, s: (called.append(action) or _power_result(action, s, serial)),
    )
    monkeypatch.setattr(mod, "_VBUS_READY_TIMEOUT_SECONDS", 10.0)
    log: list = []
    script = (
        "import sys, time\n"
        "print('DIAG_BEFORE_DEADLINE', file=sys.stderr, flush=True)\n"
        "time.sleep(5)\n"
    )
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out.*before power-on") as exc_info:
        mod.run_spd_dump_vbus(
            [sys.executable, "-u", "-c", script],
            "JS123", slot, mod.Progress(), log,
            timeout_seconds=0.2, expected_usb_port="1-10.1.4",
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"deadline timeout should stop child promptly: {elapsed:.2f}s"
    assert "DIAG_BEFORE_DEADLINE" in str(exc_info.value)
    assert any("DIAG_BEFORE_DEADLINE" in line for line in log)
    assert called == []


def test_run_spd_dump_vbus_ready_after_delay_powers_on_in_order(monkeypatch, mod):
    slot = _slot()
    on_times: list = []
    monkeypatch.setattr(
        mod, "_usb_power",
        lambda serial, action, s: (on_times.append(time.monotonic()) or _power_result(action, s, serial)),
    )
    script = (
        "import time\n"
        "time.sleep(0.2)\n"
        "print('vbus entry: ready hotplug=1 port=1-10.1.4', flush=True)\n"
        "print('Opened 1782:4d00 on usb-port 1-10.1.4', flush=True)\n"
        "time.sleep(0.05)\n"
    )
    t0 = time.monotonic()
    elapsed = mod.run_spd_dump_vbus(
        [sys.executable, "-u", "-c", script], "JS123", slot, mod.Progress(), [],
        timeout_seconds=5, expected_usb_port="1-10.1.4",
    )
    assert elapsed >= 0.2
    assert len(on_times) == 1
    assert on_times[0] - t0 >= 0.15


def test_run_spd_dump_vbus_tolerates_non_utf8_before_ready(monkeypatch, mod):
    slot = _slot()
    called = []
    monkeypatch.setattr(
        mod, "_usb_power",
        lambda serial, action, s: (called.append(action) or _power_result(action, s, serial)),
    )
    script = (
        "import sys, time\n"
        "sys.stderr.buffer.write(b'\\xff\\xfe bad\\n'); sys.stderr.buffer.flush()\n"
        "sys.stderr.write('vbus entry: ready hotplug=1 port=1-10.1.4\\n'); sys.stderr.flush()\n"
        "print('Opened 1782:4d00 on usb-port 1-10.1.4', flush=True)\n"
        "time.sleep(0.05)\n"
    )
    elapsed = mod.run_spd_dump_vbus(
        [sys.executable, "-u", "-c", script], "JS123", slot, mod.Progress(), [],
        timeout_seconds=5, expected_usb_port="1-10.1.4",
    )
    assert elapsed >= 0
    assert called == ["on"]
