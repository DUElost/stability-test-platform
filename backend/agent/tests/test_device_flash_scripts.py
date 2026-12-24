"""#1591：刷机流程时序加固（flash_firmware v1.3.14+ / oobe_skip v1.1.2）。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def test_flash_v1314_model_ready_wait():
    """fingerprint 前等设备就绪（model 轮询）。"""
    d = Path(__file__).resolve().parents[2] / "agent/scripts/flash_firmware"
    src = (d / "flash_firmware.py").read_text(encoding="utf-8")
    assert "def _wait_model_ready" in src
    assert "model_ready_wait_seconds" in src
    assert "_wait_model_ready(serial, adb_path, ready_wait)" in src


def test_flash_v1314_failure_recovery():
    """flash 失败后尝试 adb reboot 恢复（避免 USB 死态）。"""
    d = Path(__file__).resolve().parents[2] / "agent/scripts/flash_firmware"
    src = (d / "flash_firmware.py").read_text(encoding="utf-8")
    assert "def _attempt_device_recovery" in src
    assert "recovery = _attempt_device_recovery(serial, adb_path)" in src
    assert '"recovery": recovery' in src
    # 不得引用未定义别名（初版误用 subprocess_run）
    assert "subprocess_run(" not in src
    assert "subprocess.run(" in src


def test_oobe_v112_verify_retry():
    """验证失败重试（settings 未落盘场景收敛）。"""
    d = Path(__file__).resolve().parents[2] / "agent/scripts/oobe_skip"
    src = (d / "oobe_skip.py").read_text(encoding="utf-8")
    assert "verify_retries" in src
    assert "verify-retry" in src
    assert 'verify_report["retry_attempts"]' in src




def _load_flash_v1315():
    d = Path(__file__).resolve().parents[2] / "agent/scripts/flash_firmware"
    spec = importlib.util.spec_from_file_location(
        "flash_firmware_v1315", d / "flash_firmware.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_flash_v1315_orphan_gate_restore(tmp_path, monkeypatch):
    """#1591：启动前恢复上次 SIGKILL 留下的门控口。"""
    mod = _load_flash_v1315()
    state = tmp_path / "gated.json"
    sysfs = tmp_path / "sys"
    port = "1-1"
    auth = sysfs / port / "authorized"
    auth.parent.mkdir(parents=True)
    auth.write_text("0")
    state.write_text(json.dumps({"hidden": [port], "pid": 1}), encoding="utf-8")

    monkeypatch.setattr(mod, "_GATE_STATE_PATH", str(state))
    report = mod._restore_orphaned_gates(base=str(sysfs), path=str(state))
    assert port in report["restored"]
    assert auth.read_text().strip() == "1"
    assert not state.exists()


def test_flash_v1315_persist_and_clear(tmp_path, monkeypatch):
    mod = _load_flash_v1315()
    state = tmp_path / "gated.json"
    monkeypatch.setattr(mod, "_GATE_STATE_PATH", str(state))
    mod._persist_gated_ports(["2-1", "2-2"], path=str(state))
    data = json.loads(state.read_text(encoding="utf-8"))
    assert data["hidden"] == ["2-1", "2-2"]
    mod._clear_gated_state(path=str(state))
    assert not state.exists()


def test_pipeline_flash_terminate_grace():
    """#1591：flash_firmware 取消宽限加长，给 settle 留时间。

    ADR-0051 D4：判据按脚本**名**——路径子串曾被当契约，包路径形态下不再可靠。
    """
    from backend.agent.pipeline_engine import _script_terminate_grace_seconds

    assert _script_terminate_grace_seconds("flash_firmware") == 8.0
    assert _script_terminate_grace_seconds("flash_firmware_unisoc_bsl_vbus") == 8.0
    assert _script_terminate_grace_seconds("oobe_skip") == 2.0
    assert _script_terminate_grace_seconds("/opt/agent/scripts/flash_firmware/flash_firmware.py") == 2.0
    assert _script_terminate_grace_seconds(None) == 2.0

def test_pipeline_cancel_uses_script_name_grace_for_unisoc_vbus(monkeypatch):
    """复核 #4661：cancel()/`_set_active_process()` 必须按脚本名给 8s 宽限。"""
    import threading

    import backend.agent.pipeline_engine as pe

    class _Proc:
        pid = 12345

        def poll(self):
            return None

    engine = object.__new__(pe.PipelineEngine)
    engine._process_lock = threading.Lock()
    engine._active_process = _Proc()
    engine._active_phase = "init"
    engine._active_script_path = "/tools/flash_firmware_unisoc_bsl_vbus/1.0.2/flash_firmware_unisoc_bsl_vbus.py"
    engine._active_script_name = "flash_firmware_unisoc_bsl_vbus"
    engine._critical_section = None
    engine._canceled = False
    calls = []
    monkeypatch.setattr(
        pe, "_terminate_process_tree",
        lambda proc, *, grace_seconds=2.0: calls.append(grace_seconds),
    )
    engine.cancel(force=False)
    assert calls == [8.0]
    engine._active_process = None
    engine._set_active_process(
        _Proc(),
        script_path=engine._active_script_path,
        script_name="flash_firmware_unisoc_bsl_vbus",
        phase="init",
    )
    assert calls == [8.0, 8.0]
