# -*- coding: utf-8 -*-
"""Monkey blacklist 保护与 monkey_check 自愈/持续死进程判死单元测试。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_AGENT_DIR = Path(__file__).resolve().parents[1]
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))


def _load(name: str, rel_path: str):
    path = _SCRIPTS / rel_path
    sys.path.insert(0, str(path.parent))
    try:
        sys.modules.pop("_adb", None)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.modules.pop("_adb", None)
        sys.path.remove(str(path.parent))


class _Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, float(seconds))


def _bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "AIMonkeyTest"
    bundle.mkdir()
    for name in ("aim", "aim.jar", "aimonkey.apk", "MonkeyTestAi.sh", "blacklist.txt"):
        (bundle / name).write_text("x", encoding="utf-8")
    (bundle / "aimwd").write_text("#!/bin/sh\nexec app_process MonkeyWatchdog\n", encoding="utf-8")
    return bundle


def test_resource_push_protects_blacklist_and_rewrites_watchdog(monkeypatch, tmp_path):
    mod = _load("mrp_protected", "monkey_resource_push/monkey_resource_push.py")
    bundle = _bundle(tmp_path)
    pushes: list[str] = []
    shells: list[str] = []
    captured: dict = {}

    monkeypatch.setattr(mod, "device_serial", lambda: "SER-1")
    monkeypatch.setattr(mod, "params", lambda: {"aimonkey_dir": str(bundle), "push_resources": False})
    monkeypatch.setattr(mod, "_resolve_aimonkey_dir", lambda cfg: Path(cfg["aimonkey_dir"]))
    monkeypatch.setattr(mod, "_push", lambda _s, _l, remote, timeout=60: pushes.append(remote) or True)
    monkeypatch.setattr(mod, "_shell", lambda _s, cmd, timeout=30: shells.append(cmd) or (0, ""))
    monkeypatch.setattr(mod, "_file_exists", lambda _s, _p: True)
    monkeypatch.setattr(mod, "_file_size", lambda _s, _p: 100)
    monkeypatch.setattr(mod, "output_result", lambda ok, **kw: captured.update({"success": ok, **kw}))

    mod.main()

    assert captured["success"] is True
    assert "/data/local/tmp/blacklist.txt" in pushes
    assert "/sdcard/blacklist.txt" in pushes
    assert any("chmod 644 /data/local/tmp/blacklist.txt" in cmd for cmd in shells)
    assert any(
        "sed -i 's|/sdcard/blacklist.txt|/data/local/tmp/blacklist.txt|g' /data/local/tmp/MonkeyTest.sh"
        in cmd
        for cmd in shells
    )


def test_monkey_test_protects_blacklist_and_rewrites_watchdog(monkeypatch, tmp_path):
    mod = _load("mt_protected", "monkey_test/monkey_test.py")
    bundle = _bundle(tmp_path)
    pushes: list[str] = []
    shells: list[str] = []
    captured: dict = {}

    monkeypatch.setattr(mod, "device_serial", lambda: "SER-2")
    monkeypatch.setattr(mod, "params", lambda: {"aimonkey_dir": str(bundle), "push_resources": False})
    monkeypatch.setattr(mod, "_resolve_aimonkey_dir", lambda cfg: Path(cfg["aimonkey_dir"]))
    monkeypatch.setattr(mod, "_push_file", lambda _s, _l, remote, timeout=60: pushes.append(remote) or True)

    def fake_shell(_s, cmd, timeout=30):
        shells.append(cmd)
        if "test -s /data/local/tmp/aimwd" in cmd:
            return (0, "OK")
        if "getprop ro.product.model" in cmd:
            return (0, "Infinix_X6728")
        return (0, "")

    monkeypatch.setattr(mod, "_shell", fake_shell)
    monkeypatch.setattr(mod, "_wait_ps_process", lambda *_a, **_kw: True)
    monkeypatch.setattr(mod, "output_result", lambda ok, **kw: captured.update({"success": ok, **kw}))

    mod.main()

    assert captured["success"] is True
    assert "/data/local/tmp/blacklist.txt" in pushes
    assert "/sdcard/blacklist.txt" in pushes
    assert any("chmod 644 /data/local/tmp/blacklist.txt" in cmd for cmd in shells)
    assert any(
        "sed -i 's|/sdcard/blacklist.txt|/data/local/tmp/blacklist.txt|g' /data/local/tmp/MonkeyTest.sh"
        in cmd
        for cmd in shells
    )


def _run_check(
    mod,
    monkeypatch,
    tmp_path: Path,
    *,
    clock: _Clock,
    monkey_alive: bool,
    watchdog_alive: bool = True,
    probe_out: str = "PROT_OK\nSD_OK",
    cfg: dict | None = None,
    job_id: str = "job-mc-1",
):
    captured: list[dict] = []
    shells: list[str] = []
    pushes: list[str] = []
    restarted: list[int] = []

    monkeypatch.setenv("STP_JOB_ID", job_id)
    monkeypatch.delenv("STP_MONKEY_MAX_DEAD_SECONDS", raising=False)
    monkeypatch.delenv("STP_MONKEY_MAX_OFFLINE_SECONDS", raising=False)
    monkeypatch.setattr(mod, "time", clock)
    monkeypatch.setattr(mod, "device_serial", lambda: "SER-MC-1")
    monkeypatch.setattr(mod, "_state_file", lambda serial: tmp_path / f"mc_{serial}.json")
    monkeypatch.setattr(mod, "params", lambda: dict(cfg or {}))
    monkeypatch.setattr(mod, "output_result", lambda ok, **kw: captured.append({"success": ok, **kw}))

    def fake_shell(_s, cmd, timeout=30):
        shells.append(cmd)
        if cmd == "echo ready":
            return (0, "ready")
        if "PROT_MISSING" in cmd and "SD_MISSING" in cmd:
            return (0, probe_out)
        return (0, "")

    def fake_ps(_s, pattern, timeout=10, exclude=""):
        if pattern == "MonkeyTest.sh":
            return [{"pid": "99", "line": "MonkeyTest.sh"}] if watchdog_alive else []
        return [{"pid": "88", "line": "com.android.commands.monkey.transsion"}] if monkey_alive else []

    monkeypatch.setattr(mod, "_shell", fake_shell)
    monkeypatch.setattr(mod, "_ps_grep", fake_ps)
    monkeypatch.setattr(mod, "_push", lambda _s, _l, remote, timeout=30: pushes.append(remote) or True)
    monkeypatch.setattr(mod, "_restart_watchdog", lambda _s: restarted.append(1) or True)

    exit_code = 0
    try:
        mod.main()
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else 1
    assert len(captured) == 1
    return exit_code, captured[0], shells, pushes, restarted


def test_monkey_check_heals_missing_sdcard_blacklist_from_protected_copy(monkeypatch, tmp_path):
    mod = _load("mc_heal_sd", "monkey_check/monkey_check.py")
    clock = _Clock(1_000_000.0)
    rc, out, shells, _pushes, restarted = _run_check(
        mod,
        monkeypatch,
        tmp_path,
        clock=clock,
        monkey_alive=False,
        watchdog_alive=True,
        probe_out="PROT_OK\nSD_MISSING",
    )

    assert rc == 0
    assert out["success"] is True
    assert out["metrics"]["blacklist_restored"] is True
    assert out["metrics"]["restarted"] is True
    assert restarted == [1]
    assert any("cp /data/local/tmp/blacklist.txt /sdcard/blacklist.txt" in cmd for cmd in shells)
    assert any("kill -9 99" in cmd for cmd in shells)


def test_monkey_check_heals_both_missing_from_host_bundle(monkeypatch, tmp_path):
    mod = _load("mc_heal_host", "monkey_check/monkey_check.py")
    bundle = _bundle(tmp_path)
    clock = _Clock(1_500_000.0)
    rc, out, shells, pushes, restarted = _run_check(
        mod,
        monkeypatch,
        tmp_path,
        clock=clock,
        monkey_alive=False,
        watchdog_alive=True,
        probe_out="PROT_MISSING\nSD_MISSING",
        cfg={"aimonkey_dir": str(bundle)},
    )

    assert rc == 0
    assert out["success"] is True
    assert out["metrics"]["blacklist_restored"] is True
    assert "/data/local/tmp/blacklist.txt" in pushes
    assert "/sdcard/blacklist.txt" in pushes
    assert restarted == [1]
    assert any("sed -i 's|/sdcard/blacklist.txt|/data/local/tmp/blacklist.txt|g'" in cmd for cmd in shells)


def test_monkey_check_prolonged_dead_while_watchdog_alive_emits_patrol_fail(monkeypatch, tmp_path):
    mod = _load("mc_dead_fail", "monkey_check/monkey_check.py")
    clock = _Clock(2_000_000.0)

    rc1, out1, *_ = _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=False)
    assert rc1 == 0
    assert out1["success"] is True
    assert out1["metrics"]["monkey_dead_elapsed_seconds"] == 0

    clock.t += 1799.0
    rc2, out2, *_ = _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=False)
    assert rc2 == 0
    assert out2["success"] is True
    assert out2["metrics"]["monkey_dead_elapsed_seconds"] == 1799

    clock.t += 1.0
    rc3, out3, *_ = _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=False)
    assert rc3 == 1
    assert out3["success"] is False
    assert out3["patrol_fail"] is True
    assert "exceeded 1800s" in out3["error_message"]


def test_monkey_check_dead_timer_resets_on_recovery_and_zero_disables(monkeypatch, tmp_path):
    mod = _load("mc_dead_reset", "monkey_check/monkey_check.py")
    clock = _Clock(3_000_000.0)

    _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=False)
    clock.t += 1500.0

    # 恢复存活 → 清零
    rc_ok, out_ok, *_ = _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=True)
    assert rc_ok == 0
    assert out_ok["success"] is True
    assert out_ok["metrics"]["monkey_dead_elapsed_seconds"] == 0

    # 再次死亡 600s → 重新计时，不判死
    _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=False)
    clock.t += 600.0
    rc_mid, out_mid, *_ = _run_check(mod, monkeypatch, tmp_path, clock=clock, monkey_alive=False)
    assert rc_mid == 0
    assert out_mid["metrics"]["monkey_dead_elapsed_seconds"] == 600

    # max_monkey_dead_seconds=0 → 禁用判死
    clock.t += 7200.0
    rc_dis, out_dis, *_ = _run_check(
        mod,
        monkeypatch,
        tmp_path,
        clock=clock,
        monkey_alive=False,
        cfg={"max_monkey_dead_seconds": 0},
    )
    assert rc_dis == 0
    assert out_dis["success"] is True
    assert out_dis.get("patrol_fail") is not True
