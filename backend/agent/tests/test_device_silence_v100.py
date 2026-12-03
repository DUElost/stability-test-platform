"""device_silence 1.0.0 — mute/unmute volume recipe unit tests."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT_DIR = (
    Path(__file__).resolve().parents[1] / "scripts" / "device_silence"
)

spec = importlib.util.spec_from_file_location(
    "device_silence_v100", _SCRIPT_DIR / "device_silence.py"
)
mod = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(mod)


def _proc(rc: int = 0, stdout: str = "", stderr: str = ""):
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _patch_advancing_clock(monkeypatch, mod, *, start: float = 1_000_000.0):
    """Replace mod.time.sleep/time so sleep advances a fake clock (no wall wait).

    同构自 `test_powercycle_scripts.py`（#3202 守卫：sleep 换 no-op 却不推进时钟
    = 等待环靠真墙钟判 deadline 的忙等形态）。
    """
    state = {"now": start}

    def fake_time() -> float:
        return state["now"]

    def fake_sleep(seconds: float) -> None:
        state["now"] += float(seconds)

    monkeypatch.setattr(mod.time, "time", fake_time)
    monkeypatch.setattr(mod.time, "sleep", fake_sleep)
    return state


@pytest.fixture
def env_serial(monkeypatch):
    monkeypatch.setenv("STP_DEVICE_SERIAL", "SERIAL1")
    monkeypatch.setenv("STP_ADB_PATH", "adb")
    monkeypatch.setenv(
        "STP_STEP_PARAMS",
        json.dumps({"enabled": True}, ensure_ascii=False),
    )


def test_requires_serial(monkeypatch, capsys):
    monkeypatch.delenv("STP_DEVICE_SERIAL", raising=False)
    monkeypatch.setenv("STP_STEP_PARAMS", json.dumps({"enabled": True}))
    assert mod.main() == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["success"] is False
    assert "STP_DEVICE_SERIAL" in out["error_message"]


def test_requires_enabled_bool(monkeypatch, capsys):
    monkeypatch.setenv("STP_DEVICE_SERIAL", "SERIAL1")
    monkeypatch.setenv("STP_STEP_PARAMS", "{}")
    assert mod.main() == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["success"] is False
    assert "enabled" in out["error_message"]


def test_mute_success_sets_streams_and_skips_missing_clock(monkeypatch, env_serial, capsys):
    calls: list[tuple] = []

    def fake_run(cmd, **kwargs):
        calls.append(tuple(cmd))
        joined = " ".join(cmd)
        if "media_session volume" in joined and "--get" in joined:
            if "--stream 4" in joined:
                return _proc(0, "volume is 1\n")
            return _proc(0, "volume is 0\n")
        if "pm path" in joined:
            return _proc(0, "")
        if "settings get global zen_mode" in joined:
            return _proc(0, "0\n")
        return _proc(0, "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod.main() == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["success"] is True
    assert out["enabled"] is True
    assert any("KEYCODE_VOLUME_MUTE" in " ".join(c) for c in calls)
    assert any("set_dnd none" in " ".join(c) for c in calls)


def test_unmute_does_not_send_mute_keyevent(monkeypatch, capsys):
    monkeypatch.setenv("STP_DEVICE_SERIAL", "SERIAL1")
    monkeypatch.setenv("STP_ADB_PATH", "adb")
    monkeypatch.setenv(
        "STP_STEP_PARAMS",
        json.dumps({"enabled": False}, ensure_ascii=False),
    )
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        joined = " ".join(cmd)
        calls.append(joined)
        if "media_session volume" in joined and "--get" in joined:
            return _proc(0, "volume is 8\n")
        if "pm path" in joined:
            return _proc(0, "")
        if "settings get global zen_mode" in joined:
            return _proc(0, "0\n")
        return _proc(0, "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod.main() == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["success"] is True
    assert out["enabled"] is False
    assert not any("KEYCODE_VOLUME_MUTE" in c for c in calls)


def test_volume_verify_failure(monkeypatch, env_serial, capsys):
    def fake_run(cmd, **kwargs):
        joined = " ".join(cmd)
        if "media_session volume" in joined and "--get" in joined:
            return _proc(0, "volume is 9\n")
        if "pm path" in joined:
            return _proc(0, "")
        if "settings get global zen_mode" in joined:
            return _proc(0, "0\n")
        return _proc(0, "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    _patch_advancing_clock(monkeypatch, mod)
    assert mod.main() == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["success"] is False
    assert "volume_verify_fail" in out["error_message"]
