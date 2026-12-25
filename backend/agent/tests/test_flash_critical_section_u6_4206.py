# -*- coding: utf-8 -*-
"""B12 U6 / #4206 C11：刷机脚本临界区握手、旧 Agent 降级、enter 落位与混合 Plan 联动。"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.agent.critical_section import (
    CriticalSectionGate,
    script_client_request_enter,
)
from backend.agent.pipeline_engine import StepResult
from backend.agent.tests.test_b12_u5_critical_section_4206 import _FakeHttp, _engine
from backend.agent.tests.test_flash_firmware_unisoc import _patch_advancing_clock

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "backend" / "agent" / "scripts"

def _load(name: str, filename: str | None = None):
    filename = filename or f"{name}.py"
    path = SCRIPTS / name / filename
    # Intentionally do NOT put the package dir on sys.path — scripts must load
    # under bare spec_from_file_location (stock flash inventory test posture).
    spec = importlib.util.spec_from_file_location(f"u6_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(params=["flash_firmware_unisoc_bsl", "flash_firmware_unisoc", "flash_firmware"])
def family(request):
    return request.param


def test_c11_capabilities_declare_critical_section_without_atomic_require(family: str):
    caps = json.loads((SCRIPTS / family / "capabilities.json").read_text(encoding="utf-8"))
    assert "critical_section_guard" in caps.get("capabilities", [])
    assert int(caps["min_critical_section_seconds"]) > 0
    assert int(caps["default_max_critical_section_seconds"]) >= int(
        caps["min_critical_section_seconds"]
    )
    requires = caps.get("requires_agent_capabilities") or []
    assert "atomic_commit" not in requires
    assert "firmware_cache_v1" in requires


def test_c11_client_legacy_agent_noop_without_required(family: str, monkeypatch):
    mod = _load(family)
    monkeypatch.delenv("STP_CRITICAL_SECTION_REQUIRED", raising=False)
    monkeypatch.delenv("STP_CRITICAL_SECTION_SOCK", raising=False)
    assert mod._cs_request_enter(min_critical_section_seconds=1) is None
    mod._cs_request_exit("any-rid")  # must not raise


def _serve_one_shot(path: str, response: dict[str, Any], *, half_frame: bool = False):
    """Accept one connection, read enter, write response (optionally without newline)."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.exists(path):
        os.unlink(path)
    server.bind(path)
    server.listen(1)
    server.settimeout(5.0)
    state = {"enter": None, "exit": None}

    def _loop():
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            if b"\n" in buf:
                line, rest = buf.split(b"\n", 1)
                try:
                    state["enter"] = json.loads(line.decode("utf-8"))
                except Exception:
                    state["enter"] = {"raw": line}
                payload = (json.dumps(response) + ("" if half_frame else "\n")).encode("utf-8")
                try:
                    conn.sendall(payload)
                except OSError:
                    return
                del rest

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return server, state, t


def test_c11_enter_deny_fail_closed(family: str, tmp_path: Path, monkeypatch):
    mod = _load(family)
    sock = str(tmp_path / "cs-deny.sock")
    server, state, thread = _serve_one_shot(
        sock, {"op": "deny", "request_id": "r-deny", "reason": "abort_already_pending"},
    )
    monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
    monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", sock)
    with pytest.raises(mod.CriticalSectionDenied) as ei:
        mod._cs_request_enter(
            min_critical_section_seconds=1, request_id="r-deny", step_key=family,
        )
    assert "abort_already_pending" in str(ei.value.reason) or ei.value.reason == "abort_already_pending"
    thread.join(timeout=2)
    server.close()
    if os.path.exists(sock):
        os.unlink(sock)


def test_c11_enter_socket_gone_fail_closed(family: str, tmp_path: Path, monkeypatch):
    mod = _load(family)
    monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
    monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", str(tmp_path / "missing.sock"))
    with pytest.raises(mod.CriticalSectionDenied) as ei:
        mod._cs_request_enter(min_critical_section_seconds=1, request_id="r-gone")
    assert "connect_failed" in ei.value.reason or "missing" in ei.value.reason


def test_c11_enter_eof_half_frame_fail_closed(family: str, tmp_path: Path, monkeypatch):
    mod = _load(family)
    sock = str(tmp_path / "cs-half.sock")
    # Half-frame: grant JSON without trailing newline, then close.
    server, _state, thread = _serve_one_shot(
        sock,
        {"op": "grant", "request_id": "r-half", "D_atomic": time.time() + 60},
        half_frame=True,
    )
    monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
    monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", sock)
    with pytest.raises(mod.CriticalSectionDenied) as ei:
        mod._cs_request_enter(
            min_critical_section_seconds=1, request_id="r-half", timeout_seconds=3,
        )
    assert ei.value.reason in ("incomplete_frame",) or "incomplete" in ei.value.reason
    thread.join(timeout=2)
    server.close()
    if os.path.exists(sock):
        os.unlink(sock)


def test_c11_enter_request_id_mismatch_fail_closed(family: str, tmp_path: Path, monkeypatch):
    mod = _load(family)
    sock = str(tmp_path / "cs-mismatch.sock")
    server, _state, thread = _serve_one_shot(
        sock, {"op": "grant", "request_id": "other-id", "D_atomic": time.time() + 60},
    )
    monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
    monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", sock)
    with pytest.raises(mod.CriticalSectionDenied) as ei:
        mod._cs_request_enter(
            min_critical_section_seconds=1, request_id="r-expected",
        )
    assert ei.value.reason == "request_id_mismatch"
    thread.join(timeout=2)
    server.close()
    if os.path.exists(sock):
        os.unlink(sock)


# ---------------------------------------------------------------------------
# C11 流级顺序守卫（B2）：真实驱动 run()/main()，事件由 UDS 服务端与硬件写桩记录。
# enter 由脚本真实 _cs_request_enter 发出（未打桩），故把 enter 挪到写入之后必红。
# ---------------------------------------------------------------------------

class _FlowCsServer:
    """Sequential UDS server recording enter/exit in the shared event list."""

    def __init__(self, tmp_path: Path, events: list, *, grant: bool = True):
        self.events = events
        self.frames: list[dict] = []
        self.grant = grant
        self.path = str(tmp_path / "flow-cs.sock")
        self._stop = False
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(self.path)
        self._srv.listen(5)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5.0)
                buf = b""
                try:
                    while b"\n" not in buf:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                except OSError:
                    continue
                if b"\n" not in buf:
                    continue
                try:
                    msg = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                except Exception:
                    continue
                rid = str(msg.get("request_id") or "")
                if msg.get("op") == "enter":
                    self.events.append("enter")
                    self.frames.append(msg)
                    resp = (
                        {"op": "grant", "request_id": rid}
                        if self.grant
                        else {"op": "deny", "request_id": rid, "reason": "abort_already_pending"}
                    )
                elif msg.get("op") == "exit":
                    self.events.append("exit")
                    resp = {"op": "ack", "request_id": rid}
                else:
                    resp = {"op": "deny", "request_id": rid, "reason": "unknown_op"}
                try:
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                except OSError:
                    pass

    def close(self):
        self._stop = True
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


def _flow_env(monkeypatch, server: _FlowCsServer):
    monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
    monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", server.path)


def _open_lock(tmp_path: Path, events: list):
    fd = os.open(str(tmp_path / "flow-host.lock"), os.O_CREAT | os.O_RDWR, 0o666)
    events.append("lock")
    return fd


def _close_fd(fd):
    try:
        os.close(fd)
    except OSError:
        pass


class _FakeCacheError(Exception):
    pass


def _fake_ensure_cm(local_dir: str):
    @contextmanager
    def _ensure(*_a, **_kw):
        yield SimpleNamespace(local_dir=local_dir)
    return _ensure


def _drive_bsl(
    mod,
    monkeypatch,
    tmp_path: Path,
    events: list,
    *,
    dry_run: bool = False,
    mock_run_adb: bool = True,
):
    monkeypatch.setattr(mod, "_load_firmware_cache_api",
                        lambda: (_fake_ensure_cm(str(tmp_path / "cache")), _FakeCacheError, None))
    monkeypatch.setattr(mod, "resolve_adb", lambda: "adb")
    if mock_run_adb:
        monkeypatch.setattr(mod, "run_adb", lambda *a, **kw: (0, "", ""))
    monkeypatch.setattr(mod, "resolve_firmware_target",
                        lambda args, adb, serial: (str(tmp_path / "ver"), str(tmp_path / "fw"),
                                                   {"version_prop": "ro.build.sw_internal_version", "version": "v36"},
                                                   {"version": "v36"}))
    monkeypatch.setattr(mod, "resolve_spd_dump", lambda route=None: "/bin/spd_dump")
    monkeypatch.setattr(mod, "_load_flash_spec",
                        lambda fw_dir, route=None, **_kw: {
                            "fdl1": ("f1", "0x1"), "fdl2": ("f2", "0x2"),
                            "userdata_rel": "userdata.img", "rel_parts": [],
                            "has_super": False, "erases": [], "skipped_erases": [],
                        })
    monkeypatch.setattr(mod, "resolve_device_usb_port",
                        lambda serial, require_port_binding=True, route=None: "1-1")
    monkeypatch.setattr(mod, "getprop",
                        lambda adb, serial, prop: "v36" if prop == "ro.build.sw_internal_version"
                        else "userdebug" if prop == "ro.build.type" else "100")
    monkeypatch.setattr(mod, "_capture_pre_reboot_evidence", lambda *a: {})
    monkeypatch.setattr(mod, "check_no_unisoc_download_port", lambda **kw: [])
    monkeypatch.setattr(mod, "acquire_host_lock",
                        lambda progress, timeout_seconds=7200, lock_path=None: _open_lock(tmp_path, events))
    monkeypatch.setattr(mod, "_release_host_lock", lambda fd, locked=True: _close_fd(fd))
    monkeypatch.setattr(mod, "build_spd_dump_args", lambda *a, **kw: ["spd_dump"])
    def _write(*_a, **_kw):
        events.append("write")
        return 1.0
    monkeypatch.setattr(mod, "run_spd_dump", _write)
    monkeypatch.setattr(mod, "_wait_download_port_clear", lambda *a: None)
    monkeypatch.setattr(mod, "wait_boot_completed", lambda *a: 1.0)
    monkeypatch.setattr(mod, "_wait_boot_stabilize", lambda *a: 0.0)
    monkeypatch.setattr(mod, "_verify_post_reboot_evidence", lambda *a, **kw: {})
    monkeypatch.setattr(mod, "_firmware_cache_metrics", lambda *a: {})
    return mod.run({"dry_run": dry_run, "skip_battery": True, "verify_root": False},
                   "SN1", mod.Progress(), [])


def _drive_unisoc(mod, monkeypatch, tmp_path: Path, events: list, *, dry_run: bool = False):
    class _Dev:
        def run(self, argv, timeout=60, check=False):
            import subprocess as _sp
            return _sp.CompletedProcess(args=argv, returncode=0, stdout="1", stderr="")
    monkeypatch.setattr(mod, "_load_firmware_cache_api",
                        lambda: (_fake_ensure_cm(str(tmp_path / "cache")), _FakeCacheError, None, None))
    monkeypatch.setattr(mod, "resolve_fastboot", lambda: "fastboot")
    monkeypatch.setattr(mod, "probe_device", lambda serial, args, progress, log: ("fastboot", _Dev(), object()))
    monkeypatch.setattr(mod, "resolve_firmware",
                        lambda args, serial, progress, log: (str(tmp_path / "fw"),
                                                             {"version": "v1", "version_prop": "ro.build.sw_internal_version"}))
    monkeypatch.setattr(mod, "load_plan", lambda fw, manifest: [])
    monkeypatch.setattr(mod, "getprop",
                        lambda dev, prop: "v1" if prop == "ro.build.sw_internal_version"
                        else "green" if prop == "ro.boot.verifiedbootstate" else "1")
    monkeypatch.setattr(mod, "_firmware_cache_metrics", lambda *a: {})
    monkeypatch.setattr(mod, "acquire_host_lock", lambda progress: _open_lock(tmp_path, events))
    monkeypatch.setattr(mod, "boot_slot", lambda serial, progress, log: "a")
    def _write(*_a, **_kw):
        events.append("write")
        return {}
    monkeypatch.setattr(mod, "flash_partitions", _write)
    monkeypatch.setattr(mod, "reboot_out_of_fastboot", lambda fb, progress, log: None)
    monkeypatch.setattr(mod, "wait_boot", lambda serial, progress, log, timeout: {})
    monkeypatch.setattr(mod, "adb", lambda serial, progress, log: _Dev())
    return mod.run({"dry_run": dry_run, "force": True, "wipe": False, "verify_version": True},
                   "SN1", mod.Progress(), [])


def _drive_mtk(mod, monkeypatch, tmp_path: Path, events: list):
    fw_dir = tmp_path / "fw"; fw_dir.mkdir(exist_ok=True)
    tool_dir = tmp_path / "tool"; tool_dir.mkdir(exist_ok=True)
    exe = tool_dir / "flash_tool"; exe.write_bytes(b"x")
    da = fw_dir / "da.bin"; da.write_bytes(b"x")
    scatter = fw_dir / "scatter.txt"; scatter.write_bytes(b"x")
    route = {"da_file": str(da), "scatter_file": str(scatter), "flash_xml_file": None,
             "firmware_dir": str(fw_dir), "tool_generation": "v5", "version": "v1"}
    outputs: list = []
    monkeypatch.setenv("STP_DEVICE_SERIAL", "SN1")
    monkeypatch.setenv("STP_ADB_PATH", "adb")
    monkeypatch.setattr(mod, "_load_firmware_cache_api",
                        lambda: (_fake_ensure_cm(str(tmp_path / "cache")), _FakeCacheError, None))
    monkeypatch.setattr(mod, "_step_params", lambda: {"timeout_seconds": 1200, "verify_wait_seconds": 1,
                                                      "max_attempts": 1, "gate_other_mtk": False})
    monkeypatch.setattr(mod, "_resolve_trigger_mode", lambda args: (mod.TRIGGER_ADB_REBOOT, None))
    monkeypatch.setattr(mod, "_resolve_route", lambda args: (route, None))
    monkeypatch.setattr(mod, "_precheck_version", lambda route_, serial, adb: {"skip": False})
    monkeypatch.setattr(mod, "_locate_flash_tool_dir", lambda _x: str(tool_dir))
    monkeypatch.setattr(mod, "_pick_flash_tool_exe", lambda d, g: str(exe))
    monkeypatch.setattr(mod, "_build_subprocess_env", lambda d: {})
    monkeypatch.setattr(mod, "_precheck_environment", lambda *a, **kw: (True, {"warnings": [], "items": []}))
    monkeypatch.setattr(mod, "_restore_orphaned_gates", lambda: {})
    monkeypatch.setattr(mod, "_remap_under_cache", lambda path, src, local: path)
    monkeypatch.setattr(mod, "_firmware_cache_metrics", lambda *a: {})
    monkeypatch.setattr(mod, "_acquire_host_lock", lambda on_wait_tick=None: _open_lock(tmp_path, events))
    monkeypatch.setattr(mod, "_release_host_lock", lambda fd: _close_fd(fd))
    monkeypatch.setattr(mod, "_port_for_serial", lambda serial, base: "1-1")
    monkeypatch.setattr(mod, "_build_flash_argv", lambda *a, **kw: ["flash_tool"])
    monkeypatch.setattr(mod, "_install_termination_cleanup", lambda fn: None)
    monkeypatch.setattr(mod, "_restore_gated", lambda *a, **kw: {})
    monkeypatch.setattr(mod, "_clear_gated_state", lambda: None)
    def _write(*_a, **_kw):
        events.append("write")
        return ("All command exec done", 0)
    monkeypatch.setattr(mod, "_run_flash_tool_with_progress", _write)
    monkeypatch.setattr(mod, "_wait_device_back", lambda **kw: True)
    monkeypatch.setattr(mod, "_verify_after_flash", lambda route_, serial, adb, wait, on_tick=None: (True, {}))
    monkeypatch.setattr(mod, "_wait_boot_stable", lambda **kw: {})
    monkeypatch.setattr(mod, "_vbus_skip_oobe", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(mod, "_emit_progress", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_output", lambda success, **kw: outputs.append(success))
    mod.main()
    return outputs


_DRIVERS = {
    "flash_firmware_unisoc_bsl": _drive_bsl,
    "flash_firmware_unisoc": _drive_unisoc,
    "flash_firmware": _drive_mtk,
}


@pytest.mark.parametrize("family", ["flash_firmware_unisoc_bsl", "flash_firmware_unisoc", "flash_firmware"])
def test_c11_flow_lock_enter_write_exit_and_enter_frame_omits_step_timeout(
    family: str, tmp_path: Path, monkeypatch
):
    """流级顺序：lock → enter → 首次硬件写入 → exit；enter 帧不得上报 step_timeout_seconds。"""
    mod = _load(family)
    events: list[str] = []
    server = _FlowCsServer(tmp_path, events, grant=True).start()
    _flow_env(monkeypatch, server)
    try:
        _DRIVERS[family](mod, monkeypatch, tmp_path, events)
    finally:
        server.close()
    assert events == ["lock", "enter", "write", "exit"]
    assert len(server.frames) == 1
    assert server.frames[0].get("step_timeout_seconds") is None


@pytest.mark.parametrize("family", ["flash_firmware_unisoc_bsl", "flash_firmware_unisoc", "flash_firmware"])
def test_c11_flow_enter_denied_zero_hardware_write(family: str, tmp_path: Path, monkeypatch):
    """enter 被拒 ⇒ 零硬件写入、零 exit（MTK 以 _output(False) 收场，其余抛错）。"""
    mod = _load(family)
    events: list[str] = []
    server = _FlowCsServer(tmp_path, events, grant=False).start()
    _flow_env(monkeypatch, server)
    try:
        if family == "flash_firmware":
            outputs = _drive_mtk(mod, monkeypatch, tmp_path, events)
            assert outputs == [False]
        elif family == "flash_firmware_unisoc_bsl":
            with pytest.raises(Exception, match="critical_section_enter_denied"):
                _drive_bsl(mod, monkeypatch, tmp_path, events)
        else:
            with pytest.raises(Exception, match="critical_section_enter_denied"):
                _drive_unisoc(mod, monkeypatch, tmp_path, events)
    finally:
        server.close()
    assert events == ["lock", "enter"]
    assert "write" not in events
    assert "exit" not in events
    assert server.frames[0].get("step_timeout_seconds") is None


@pytest.mark.parametrize("family", ["flash_firmware_unisoc_bsl", "flash_firmware_unisoc"])
def test_c11_flow_dry_run_never_enters(family: str, tmp_path: Path, monkeypatch):
    """dry_run=true ⇒ 不触发 enter、不取主机锁、零硬件写入。"""
    mod = _load(family)
    events: list[str] = []
    server = _FlowCsServer(tmp_path, events, grant=True).start()
    _flow_env(monkeypatch, server)
    try:
        result = _DRIVERS[family](mod, monkeypatch, tmp_path, events, dry_run=True)
    finally:
        server.close()
    assert result["metrics"]["dry_run"] is True
    assert events == []
    assert server.frames == []


def test_c11_mixed_plan_abort_skips_patrol_runs_teardown():
    """C11.3: atomic_group + patrol + teardown_disarm under ordinary abort."""
    engine = _engine()
    gate = engine._critical_section
    gate.granted = True
    gate.abort_requested = True
    gate.request_id = "r-mixed"
    calls: list[str] = []

    init = [
        {
            "step_id": "flash",
            "action": "script:flash_firmware_unisoc_bsl",
            "atomic_group": "flash_delivery",
            "timeout_seconds": 5,
            "version": "1.0.11",
        },
        {
            "step_id": "oobe_skip",
            "action": "script:oobe_skip",
            "atomic_group": "flash_delivery",
            "timeout_seconds": 5,
            "version": "1.1.4",
        },
    ]
    patrol = {"interval_seconds": 1, "steps": [
        {"step_id": "patrol", "action": "script:noop_probe", "timeout_seconds": 1},
    ]}
    teardown = [
        {
            "step_id": "disarm",
            "action": "script:powercycle_disarm",
            "timeout_seconds": 5,
            "params": {"role": "teardown_disarm"},
        },
    ]

    def check():
        return StepResult(success=True)

    def steps(phase, defs):
        for step in defs:
            calls.append(f"{phase}:{step['step_id']}")
            engine._init_steps_started = getattr(engine, "_init_steps_started", 0) + 1
            if step.get("atomic_group"):
                gate.record_member_result(
                    step_key=step["step_id"], success=True, script_version=str(step.get("version") or ""),
                )
        return StepResult(success=True)

    def teardown_fn(defs, **kw):
        calls.append("teardown:disarm")
        return StepResult(success=True, metadata={"teardown_status": "SUCCESS"})

    engine._check_init_returns = check
    engine._run_lifecycle_steps = steps
    engine._execute_teardown_best_effort = teardown_fn
    engine._footprint_families.add("power-cycle")
    # Make return_checks_passed true so teardown runs.
    engine._arrive_phase_barrier = lambda *a, **k: None

    pipeline = {
        "lifecycle": {
            "timeout_seconds": 30,
            "init": init,
            "patrol": patrol,
            "teardown": teardown,
        }
    }
    result = engine.execute(pipeline)
    assert "init:flash" in calls
    assert "init:oobe_skip" in calls
    assert not any(c.startswith("patrol:") for c in calls)
    assert "teardown:disarm" in calls
    assert gate.atomic_group_completed is True
    assert gate.completed_during_abort_drain is True
    assert result.success is False
    fields = gate.terminal_fields()
    assert fields.get("atomic_group_completed") is True


def test_c11_templates_pin_new_versions_and_atomic_group():
    bsl = json.loads(
        (REPO / "backend/schemas/pipeline_templates/flash_unisoc_bsl.json").read_text(
            encoding="utf-8"
        )
    )
    uni = json.loads(
        (REPO / "backend/schemas/pipeline_templates/flash_unisoc.json").read_text(
            encoding="utf-8"
        )
    )
    bsl_steps = {s["step_id"]: s for s in bsl["lifecycle"]["init"]}
    assert bsl_steps["flash_firmware_unisoc_bsl"]["version"] == "1.0.11"
    assert bsl_steps["flash_firmware_unisoc_bsl"]["atomic_group"] == "flash_delivery"
    assert bsl_steps["oobe_skip"]["atomic_group"] == "flash_delivery"
    assert "atomic_group" not in bsl_steps["check_device"]
    assert bsl_steps["oobe_skip"].get("skip_satisfies_delivery") is not True

    uni_steps = {s["step_id"]: s for s in uni["lifecycle"]["init"]}
    # #4597 / #4611 T1-2：1.0.9 退役且未发布，模板 pin 回退到已激活的 1.0.8
    # （滞后豁免登记在 tests/test_pipeline_template_script_pins_2865.py）。
    assert uni_steps["flash_firmware_unisoc"]["version"] == "1.0.8"
    assert uni_steps["flash_firmware_unisoc"]["atomic_group"] == "flash_delivery"
    assert uni_steps["oobe_skip"]["atomic_group"] == "flash_delivery"
    assert "atomic_group" not in uni_steps["check_device"]
    assert "atomic_group" not in uni_steps["flash_preflight_unisoc"]
    assert uni_steps["oobe_skip"].get("skip_satisfies_delivery") is not True


def test_c11_uds_exit_op_matches_u5_implementation(tmp_path: Path, monkeypatch):
    """偏离说明钉子：exit 走 UDS op=exit + ack，而非未落地的 stdout 协议。"""
    http = _FakeHttp()
    gate = CriticalSectionGate(job_id=9, http=http, safety_margin_seconds=10)
    gate.set_frozen_members([{"step_key": "flash", "timeout_seconds": 60}])
    sock = gate.start_ipc_server(sock_dir=str(tmp_path))
    try:
        resp = script_client_request_enter(sock, request_id="r-exit", min_critical_section_seconds=1)
        assert resp.get("op") == "grant"
        mod = _load("flash_firmware")
        monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
        monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", sock)
        mod._cs_request_exit("r-exit")
        assert gate.hardware_exited is True
    finally:
        gate.close()


def test_c11_no_sibling_client_and_bare_spec_load():
    """No sibling client file; bare spec_from_file_location must still load helpers."""
    for family in ("flash_firmware", "flash_firmware_unisoc", "flash_firmware_unisoc_bsl"):
        assert not (SCRIPTS / family / "_critical_section_client.py").exists()
        mod = _load(family)
        assert callable(mod._cs_request_enter)
        assert callable(mod._cs_request_exit)
        assert issubclass(mod.CriticalSectionDenied, RuntimeError)


def _setup_fake_mtk_sysfs(tmp_path: Path) -> tuple[Path, Path, Path]:
    sysfs = tmp_path / "sysfs_usb"
    sysfs.mkdir(exist_ok=True)
    # Target port 1-1: MTK PID 2000, serial SN1
    p1 = sysfs / "1-1"
    p1.mkdir(exist_ok=True)
    (p1 / "idVendor").write_text("0e8d\n", encoding="utf-8")
    (p1 / "idProduct").write_text("2000\n", encoding="utf-8")
    (p1 / "serial").write_text("SN1\n", encoding="utf-8")
    (p1 / "authorized").write_text("1\n", encoding="utf-8")
    # Neighbor port 1-2: MTK PID 2001 (should be gated after enter, untouched before enter)
    p2 = sysfs / "1-2"
    p2.mkdir(exist_ok=True)
    (p2 / "idVendor").write_text("0e8d\n", encoding="utf-8")
    (p2 / "idProduct").write_text("2001\n", encoding="utf-8")
    (p2 / "serial").write_text("SN2\n", encoding="utf-8")
    (p2 / "authorized").write_text("1\n", encoding="utf-8")
    gate_state = tmp_path / "gated.json"
    return sysfs, p2 / "authorized", gate_state


def _prepare_mtk_real_gating(
    mod, monkeypatch, tmp_path: Path, events: list[str], *, gate_other_mtk: bool = True
) -> tuple[Path, Path, list[bool]]:
    sysfs, neighbor_auth, gate_state = _setup_fake_mtk_sysfs(tmp_path)
    fw_dir = tmp_path / "fw"; fw_dir.mkdir(exist_ok=True)
    tool_dir = tmp_path / "tool"; tool_dir.mkdir(exist_ok=True)
    exe = tool_dir / "flash_tool"; exe.write_bytes(b"x")
    da = fw_dir / "da.bin"; da.write_bytes(b"x")
    scatter = fw_dir / "scatter.txt"; scatter.write_bytes(b"x")
    route = {"da_file": str(da), "scatter_file": str(scatter), "flash_xml_file": None,
             "firmware_dir": str(fw_dir), "tool_generation": "v5", "version": "v1"}
    outputs: list[bool] = []
    orig_set_auth = mod._set_authorized

    def _tracked_set_auth(port_name: str, val: str, base: str = str(sysfs)):
        events.append(f"gate:{port_name}={val}")
        return orig_set_auth(port_name, val, base)

    monkeypatch.setenv("STP_DEVICE_SERIAL", "SN1")
    monkeypatch.setenv("STP_ADB_PATH", "adb")
    monkeypatch.setattr(mod, "_SYSFS_USB_BASE", str(sysfs))
    monkeypatch.setattr(mod, "_GATE_STATE_PATH", str(gate_state))
    monkeypatch.setattr(mod, "_is_linux", lambda: True)
    monkeypatch.setattr(mod, "_set_authorized", _tracked_set_auth)
    monkeypatch.setattr(mod, "_load_firmware_cache_api",
                        lambda: (_fake_ensure_cm(str(tmp_path / "cache")), _FakeCacheError, None))
    monkeypatch.setattr(mod, "_step_params", lambda: {
        "timeout_seconds": 1200, "verify_wait_seconds": 1,
        "max_attempts": 1, "gate_other_mtk": gate_other_mtk,
    })
    monkeypatch.setattr(mod, "_resolve_trigger_mode", lambda args: (mod.TRIGGER_ADB_REBOOT, None))
    monkeypatch.setattr(mod, "_resolve_route", lambda args: (route, None))
    monkeypatch.setattr(mod, "_precheck_version", lambda route_, serial, adb: {"skip": False})
    monkeypatch.setattr(mod, "_locate_flash_tool_dir", lambda _x: str(tool_dir))
    monkeypatch.setattr(mod, "_pick_flash_tool_exe", lambda d, g: str(exe))
    monkeypatch.setattr(mod, "_build_subprocess_env", lambda d: {})
    monkeypatch.setattr(mod, "_precheck_environment", lambda *a, **kw: (True, {"warnings": [], "items": []}))
    monkeypatch.setattr(mod, "_restore_orphaned_gates", lambda: {})
    monkeypatch.setattr(mod, "_remap_under_cache", lambda path, src, local: path)
    monkeypatch.setattr(mod, "_firmware_cache_metrics", lambda *a: {})
    monkeypatch.setattr(mod, "_acquire_host_lock", lambda on_wait_tick=None: _open_lock(tmp_path, events))
    monkeypatch.setattr(mod, "_release_host_lock", lambda fd: _close_fd(fd))
    monkeypatch.setattr(mod, "_build_flash_argv", lambda *a, **kw: ["flash_tool"])
    monkeypatch.setattr(mod, "_install_termination_cleanup", lambda fn: None)
    def _write(*_a, **_kw):
        events.append("write")
        return ("All command exec done", 0)
    monkeypatch.setattr(mod, "_run_flash_tool_with_progress", _write)
    monkeypatch.setattr(mod, "_wait_device_back", lambda **kw: True)
    monkeypatch.setattr(mod, "_verify_after_flash", lambda route_, serial, adb, wait, on_tick=None: (True, {}))
    monkeypatch.setattr(mod, "_wait_boot_stable", lambda **kw: {})
    monkeypatch.setattr(mod, "_vbus_skip_oobe", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(mod, "_emit_progress", lambda *a, **kw: None)
    monkeypatch.setattr(mod, "_output", lambda success, **kw: outputs.append(success))
    return neighbor_auth, gate_state, outputs


@pytest.mark.parametrize("mode", ["deny", "disconnect", "grant"])
def test_c11_mtk_gating_only_after_enter_and_zero_sysfs_on_deny_or_disconnect(
    mode: str, tmp_path: Path, monkeypatch
):
    """B3: MTK neighbor USB gating (authorized=0/1 & state file) must run AFTER enter grant."""
    mod = _load("flash_firmware")
    events: list[str] = []
    neighbor_auth, gate_state, outputs = _prepare_mtk_real_gating(
        mod, monkeypatch, tmp_path, events, gate_other_mtk=True
    )
    if mode == "disconnect":
        monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
        monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", str(tmp_path / "missing.sock"))
        mod.main()
        assert outputs == [False]
        assert events == ["lock"]
        assert neighbor_auth.read_text(encoding="utf-8").strip() == "1"
        assert not gate_state.exists()
        return

    server = _FlowCsServer(tmp_path, events, grant=(mode == "grant")).start()
    _flow_env(monkeypatch, server)
    try:
        mod.main()
    finally:
        server.close()

    if mode == "deny":
        assert outputs == [False]
        assert events == ["lock", "enter"]
        assert neighbor_auth.read_text(encoding="utf-8").strip() == "1"
        assert not gate_state.exists()
    else:
        assert outputs == [True]
        assert events == ["lock", "enter", "gate:1-2=0", "write", "exit", "gate:1-2=1"]
        assert neighbor_auth.read_text(encoding="utf-8").strip() == "1"
        assert not gate_state.exists()


@pytest.mark.parametrize("mode", ["deny", "disconnect", "grant"])
def test_c11_unisoc_adb_root_only_after_enter_and_zero_root_on_deny_or_disconnect(
    mode: str, tmp_path: Path, monkeypatch
):
    """B3: Unisoc fastboot mode='adb' must NOT run `adb root` before critical-section enter."""
    mod = _load("flash_firmware_unisoc")
    events: list[str] = []
    adb_calls: list[list[str]] = []

    class _FakeAdbDev:
        def run(self, argv, timeout=60, check=False):
            adb_calls.append(list(argv))
            if argv[:1] == ["root"]:
                events.append("adb:root")
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")
            if argv[:1] == ["get-state"]:
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout="device\n", stderr="")
            if argv[:2] == ["shell", "id"]:
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout="0\n", stderr="")
            if argv[:2] == ["shell", "getprop"]:
                prop = argv[2]
                if prop == "ro.build.sw_internal_version":
                    val = "v1"
                elif prop == "ro.boot.verifiedbootstate":
                    val = "green"
                else:
                    val = "100"
                return subprocess.CompletedProcess(args=argv, returncode=0, stdout=f"{val}\n", stderr="")
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout="1\n", stderr="")

    dev = _FakeAdbDev()
    _patch_advancing_clock(monkeypatch, mod)
    monkeypatch.setattr(mod, "_load_firmware_cache_api",
                        lambda: (_fake_ensure_cm(str(tmp_path / "cache")), _FakeCacheError, None, None))
    monkeypatch.setattr(mod, "resolve_fastboot", lambda: "fastboot")
    monkeypatch.setattr(mod, "probe_device", lambda serial, args, progress, log: ("adb", dev, None))
    monkeypatch.setattr(mod, "resolve_firmware",
                        lambda args, serial, progress, log: (str(tmp_path / "fw"),
                                                             {"version": "v1", "version_prop": "ro.build.sw_internal_version"}))
    monkeypatch.setattr(mod, "load_plan", lambda fw, manifest: [])
    monkeypatch.setattr(mod, "_firmware_cache_metrics", lambda *a: {})
    monkeypatch.setattr(mod, "acquire_host_lock", lambda progress: _open_lock(tmp_path, events))
    monkeypatch.setattr(mod, "spl_decision", lambda *a, **kw: {"mode": "auto", "action": "skipped"})
    monkeypatch.setattr(mod, "wait_fastboot", lambda serial, progress, log, timeout: dev)
    monkeypatch.setattr(mod, "boot_slot", lambda serial, progress, log: "a")
    def _write(*_a, **_kw):
        events.append("write")
        return {}
    monkeypatch.setattr(mod, "flash_partitions", _write)
    monkeypatch.setattr(mod, "reboot_out_of_fastboot", lambda fb, progress, log: None)
    monkeypatch.setattr(mod, "wait_boot", lambda serial, progress, log, timeout: {})
    monkeypatch.setattr(mod, "adb", lambda serial, progress, log: dev)

    if mode == "disconnect":
        monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
        monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", str(tmp_path / "missing.sock"))
        with pytest.raises(RuntimeError, match="critical_section_enter_denied"):
            mod.run({"dry_run": False, "force": True, "wipe": False, "verify_version": True},
                    "SN1", mod.Progress(), [])
        assert not any(c[:1] == ["root"] for c in adb_calls)
        assert not any(c[:1] == ["reboot"] for c in adb_calls)
        assert events == ["lock"]
        return

    server = _FlowCsServer(tmp_path, events, grant=(mode == "grant")).start()
    _flow_env(monkeypatch, server)
    try:
        if mode == "deny":
            with pytest.raises(RuntimeError, match="critical_section_enter_denied"):
                mod.run({"dry_run": False, "force": True, "wipe": False, "verify_version": True},
                        "SN1", mod.Progress(), [])
            assert not any(c[:1] == ["root"] for c in adb_calls)
            assert not any(c[:1] == ["reboot"] for c in adb_calls)
            assert events == ["lock", "enter"]
        else:
            res = mod.run({"dry_run": False, "force": True, "wipe": False, "verify_version": True},
                          "SN1", mod.Progress(), [])
            assert res["metrics"]["root_uid"] == "0"
            assert events == ["lock", "enter", "adb:root", "write", "exit"]
    finally:
        server.close()


@pytest.mark.parametrize("mode", ["deny", "disconnect"])
def test_c11_bsl_zero_device_mutation_on_deny_or_disconnect(
    mode: str, tmp_path: Path, monkeypatch
):
    """B3: Unisoc BSL pre-enter path must issue zero adb reboot/root or spd_dump on deny/disconnect."""
    mod = _load("flash_firmware_unisoc_bsl")
    events: list[str] = []
    adb_calls: list[list[str]] = []

    def _fake_run_adb(adb, serial, args, **kw):
        adb_calls.append(list(args))
        return 0, "", ""

    monkeypatch.setattr(mod, "run_adb", _fake_run_adb)
    if mode == "disconnect":
        monkeypatch.setenv("STP_CRITICAL_SECTION_REQUIRED", "1")
        monkeypatch.setenv("STP_CRITICAL_SECTION_SOCK", str(tmp_path / "missing.sock"))
        with pytest.raises(Exception, match="critical_section_enter_denied"):
            _drive_bsl(mod, monkeypatch, tmp_path, events, mock_run_adb=False)
        assert events == ["lock"]
    else:
        server = _FlowCsServer(tmp_path, events, grant=False).start()
        _flow_env(monkeypatch, server)
        try:
            with pytest.raises(Exception, match="critical_section_enter_denied"):
                _drive_bsl(mod, monkeypatch, tmp_path, events, mock_run_adb=False)
        finally:
            server.close()
        assert events == ["lock", "enter"]

    assert not any(c[:1] in (["root"], ["reboot"]) for c in adb_calls)
    assert "write" not in events


@pytest.mark.parametrize("family", ["flash_firmware_unisoc_bsl", "flash_firmware_unisoc", "flash_firmware"])
def test_c11_exit_socket_oserror_does_not_abort_cleanup_or_invert_success(
    family: str, tmp_path: Path, monkeypatch, capsys
):
    """B6: EMFILE/OSError during _cs_request_exit logs warning, never raises, and keeps cleanup/verdict."""
    mod = _load(family)
    events: list[str] = []
    server = _FlowCsServer(tmp_path, events, grant=True).start()
    _flow_env(monkeypatch, server)

    real_socket_cls = socket.socket
    fail_on_client_socket = {"flag": False}

    def _flaky_socket(family_arg=socket.AF_INET, type_arg=socket.SOCK_STREAM, proto=0, fileno=None):
        if family_arg == socket.AF_UNIX and fileno is None and fail_on_client_socket["flag"]:
            raise OSError(errno.EMFILE, "Too many open files")
        return real_socket_cls(family_arg, type_arg, proto, fileno=fileno)

    monkeypatch.setattr(mod.socket, "socket", _flaky_socket)
    try:
        if family == "flash_firmware":
            neighbor_auth, gate_state, outputs = _prepare_mtk_real_gating(
                mod, monkeypatch, tmp_path, events, gate_other_mtk=True
            )
            orig_write = mod._run_flash_tool_with_progress

            def _mtk_write_then_fail_exit(*a, **kw):
                fail_on_client_socket["flag"] = True
                return orig_write(*a, **kw)

            monkeypatch.setattr(mod, "_run_flash_tool_with_progress", _mtk_write_then_fail_exit)
            mod.main()
            assert outputs == [True]
            assert neighbor_auth.read_text(encoding="utf-8").strip() == "1"
            assert not gate_state.exists()
            assert events == ["lock", "enter", "gate:1-2=0", "write", "gate:1-2=1"]
        else:
            enter_done = {"flag": False}

            def _flaky_after_enter(family_arg=socket.AF_INET, type_arg=socket.SOCK_STREAM, proto=0, fileno=None):
                if family_arg == socket.AF_UNIX and fileno is None:
                    if not enter_done["flag"]:
                        enter_done["flag"] = True
                        return real_socket_cls(family_arg, type_arg, proto, fileno=fileno)
                    raise OSError(errno.EMFILE, "Too many open files")
                return real_socket_cls(family_arg, type_arg, proto, fileno=fileno)

            monkeypatch.setattr(mod.socket, "socket", _flaky_after_enter)
            res = _DRIVERS[family](mod, monkeypatch, tmp_path, events)
            assert isinstance(res, dict) and "metrics" in res
            assert events == ["lock", "enter", "write"]
    finally:
        server.close()

    captured = capsys.readouterr()
    assert "WARNING: critical_section exit failed" in captured.err
    assert "Too many open files" in captured.err


def test_c11_3_real_execute_step_reproduces_u5_oobe_skip_abort_contract():
    """C11.3 / C14: mixed Plan ordinary abort with real _run_lifecycle_steps (U10 flip)."""
    from backend.agent.operation_scheduler import OperationScheduler

    engine = _engine()
    engine._scheduler = OperationScheduler()
    gate = engine._critical_section
    gate.granted = True
    gate.request_id = "r-real-c11-3"
    calls: list[tuple[str, str]] = []

    def _fake_run_script_action(ctx, step):
        action = str(step.get("action") or "")
        script_name = action.split(":", 1)[-1] if action.startswith("script:") else action
        step_key = str(step.get("step_id") or step.get("step_key") or script_name)
        phase = "teardown" if script_name == "powercycle_disarm" else "init"
        calls.append((phase, step_key))
        if step_key == "flash":
            engine.cancel(force=False)
            gate.abort_requested = True
            gate.hardware_exited = True
        return StepResult(success=True, metadata={})

    engine._run_script_action = _fake_run_script_action
    engine._check_init_returns = lambda: StepResult(success=True)
    engine._arrive_phase_barrier = lambda *a, **k: None
    engine._footprint_families.add("power-cycle")

    pipeline = {
        "lifecycle": {
            "timeout_seconds": 30,
            "init": [
                {
                    "step_id": "flash",
                    "action": "script:flash_firmware_unisoc_bsl",
                    "atomic_group": "flash_delivery",
                    "timeout_seconds": 5,
                    "version": "1.0.11",
                },
                {
                    "step_id": "oobe_skip",
                    "action": "script:oobe_skip",
                    "atomic_group": "flash_delivery",
                    "timeout_seconds": 5,
                    "version": "1.1.4",
                },
            ],
            "patrol": {
                "interval_seconds": 1,
                "steps": [
                    {"step_id": "patrol", "action": "script:noop_probe", "timeout_seconds": 1},
                ],
            },
            "teardown": [
                {
                    "step_id": "disarm",
                    "action": "script:powercycle_disarm",
                    "timeout_seconds": 5,
                    "params": {"role": "teardown_disarm"},
                },
            ],
        }
    }

    result = engine.execute(pipeline)
    assert calls == [("init", "flash"), ("init", "oobe_skip"), ("teardown", "disarm")]
    assert gate.atomic_group_completed is True
    assert gate.completed_during_abort_drain is True
    assert result.success is False
    assert gate.terminal_fields().get("atomic_group_completed") is True
