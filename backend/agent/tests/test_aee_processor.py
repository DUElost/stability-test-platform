"""Tests for AEE db_history incremental processor (D1)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.agent.aee.db_history import (
    parse_db_history_line,
    parse_vendor_db_history_line,
    state_key,
)
from backend.agent.aee.folder_name import get_aee_log_folder_name
from backend.agent.aee.processor import (
    ProcessConfig,
    _iter_pending_tasks_newest_first,
    process_device_logs,
)
from backend.agent.aee.paths import resolve_device_output_dir
from backend.agent.aee.timestamp import format_timestamp_for_filename, parse_timestamp


@pytest.fixture(autouse=True)
def _aee_local_root_non_tmpfs(monkeypatch):
    """tmp_path 常在 tmpfs 上；显式 STP_AEE_LOCAL_ROOT 测试需绕过挂载类型探测。"""
    monkeypatch.setattr("backend.agent.aee.paths._mount_fstype_for_path", lambda _p: "ext4")


class _MemStore:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get_state(self, key: str, default: str = "") -> str:
        return self._data.get(key, default)

    def set_state(self, key: str, value: str) -> None:
        self._data[key] = value


class _FakeAdbPull:
    def __init__(self, serial: str, history_by_path: dict[str, str]) -> None:
        self.serial = serial
        self.history_by_path = history_by_path
        self.pulled: list[tuple[str, str]] = []

    def shell(self, serial: str, cmd: str, timeout: int = 30):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return type("R", (), {"stdout": val})()
        if cmd.startswith("cat "):
            remote = cmd[4:].replace("/db_history", "")
            body = self.history_by_path.get(remote, "")
            return type("R", (), {"stdout": body})()
        return type("R", (), {"stdout": ""})()


def test_aee_reconciler_imports_when_only_agent_package_is_deployed(tmp_path):
    """Hot-update 只部署 backend/agent 时,AEE reconciler 仍必须能独立 import。"""
    deployed_parent = Path(__file__).resolve().parents[2]
    code = "\n".join([
        "import importlib.abc",
        "import sys",
        "class _BlockBackendCoreAeeMetadata(importlib.abc.MetaPathFinder):",
        "    def find_spec(self, fullname, path=None, target=None):",
        "        if fullname == 'backend.core.aee_metadata':",
        "            raise ModuleNotFoundError('blocked backend.core.aee_metadata')",
        "        return None",
        "sys.meta_path.insert(0, _BlockBackendCoreAeeMetadata())",
        "import agent.aee.db_history",
        "import agent.aee.processor",
        "import agent.aee.reconciler",
        # ADR-0054：主机布局下 AEE 元数据必须走包内契约（相对导入解析为
        # agent.contracts.aee_metadata）；旧 core 壳已删，也不得再被需要。
        "assert 'agent.contracts.aee_metadata' in sys.modules",
        "assert 'backend.core.aee_metadata' not in sys.modules",
    ])
    env = os.environ.copy()
    env["PYTHONPATH"] = str(deployed_parent)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )

    assert proc.returncode == 0, proc.stderr


def test_parse_db_history_line():
    line = "/data/aee_exp/db.01,CRASH,pkg,_,_,_,_,_,com.example.app,2026-05-27 10:15:22.123"
    parsed = parse_db_history_line(line)
    assert parsed is not None
    assert parsed["db_path"] == "/data/aee_exp/db.01"
    assert parsed["pkg_name"] == "com.example.app"
    assert parsed["event_type"] == "CRASH"


@pytest.mark.parametrize(
    ("raw_event_type", "expected_event_type", "expected_subtype"),
    [
        ("Java (JE)", "CRASH", "JE"),
        ("Native (NE)", "CRASH", "NE"),
        ("SIGSEGV", "CRASH", "NE"),
        ("ANR", "ANR", "ANR"),
    ],
)
def test_parse_db_history_line_normalizes_real_device_event_types(
    raw_event_type,
    expected_event_type,
    expected_subtype,
):
    line = (
        f"/data/aee_exp/db.01,{raw_event_type},pkg,_,_,_,_,_,"
        "com.example.app,2026-05-27 10:15:22.123"
    )
    parsed = parse_db_history_line(line)
    assert parsed is not None
    assert parsed["raw_event_type"] == raw_event_type
    assert parsed["event_type"] == expected_event_type
    assert parsed["event_subtype"] == expected_subtype


def test_parse_vendor_db_history_line_filters_invalid():
    assert parse_vendor_db_history_line("androidboot.bootreason=xxx") is None
    line = "/data/vendor/aee_exp/db.02,CRASH,pkg,_,_,_,_,_,vendor.app,2026-05-27 11:00:00"
    parsed = parse_vendor_db_history_line(line)
    assert parsed is not None
    assert parsed["db_path"].startswith("/data/vendor/aee_exp/")


def test_parse_vendor_db_history_line_preserves_vendor_subtype():
    line = (
        "/data/vendor/aee_exp/db.03,System API Dump,pkg,_,_,_,_,_,"
        "vendor.app,2026-05-27 11:05:00"
    )
    parsed = parse_vendor_db_history_line(line)
    assert parsed is not None
    assert parsed["raw_event_type"] == "System API Dump"
    assert parsed["event_type"] == "CRASH"
    assert parsed["event_subtype"] == "System API Dump"


def test_get_aee_log_folder_name():
    def _getprop(name: str, timeout: int = 10) -> str:
        return {
            "ro.product.name": "X6851-OP",
            "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
            "ro.build.version.incremental": "0401",
            "ro.build.version.release": "16",
        }.get(name, "")

    name = get_aee_log_folder_name(getprop=_getprop, run_date_stamp="0527")
    assert name is not None
    assert "X6851-OP" in name
    assert name.endswith("_0527_MonkeyAEEinfo")


def test_process_device_logs_incremental(tmp_path, monkeypatch):
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.01,CRASH,pkg,_,_,_,_,_,com.app,2026-05-27 10:15:22.123"
    history = line + "\n"

    def shell_fn(cmd: str, timeout: int):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return history
        if "cat /data/vendor/aee_exp/db_history" in cmd:
            return ""
        return ""

    pulled: list[str] = []

    def pull_fn(remote: str, local: str, timeout: int) -> bool:
        pulled.append(remote)
        Path(local).mkdir(parents=True, exist_ok=True)
        # T0.5-1 strict verify 要求至少含一个 .dbg 关键文件
        (Path(local) / "main.dbg").write_text("ok", encoding="utf-8")
        return True

    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda serial, adb_path: lambda cmd, t: shell_fn(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda serial, adb_path: pull_fn)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", lambda **kw: {"matched": 0, "pulled": 0})
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", lambda **kw: True)

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r1 = process_device_logs(serial="dev1", job_id=42, state_store=store, config=cfg)
    assert r1.pulled == 1
    assert len(pulled) == 1

    r2 = process_device_logs(serial="dev1", job_id=42, state_store=store, config=cfg)
    assert r2.pulled == 0
    assert r2.skipped_known >= 0
    assert len(pulled) == 1

    key = state_key("dev1", "aee_exp")
    saved = json.loads(store.get_state(key))
    assert line in saved


def test_format_timestamp_for_filename():
    ts = "2026-05-27 10:15:22.456"
    assert format_timestamp_for_filename(ts).startswith("2026_0527_101522_456")
    assert parse_timestamp(ts) is not None


def test_process_logs_strict_verify_rejects_dir_without_dbg(tmp_path, monkeypatch):
    """T0.5-1 P0-#1: pull 后目录无 .dbg 文件 → strict verify 失败 → pull_verify_failed 错误。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.99,CRASH,pkg,_,_,_,_,_,com.bad,2026-05-27 10:15:22.123"

    def shell_fn(cmd: str, timeout: int):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return line + "\n"
        if "cat /data/vendor/aee_exp/db_history" in cmd:
            return ""
        return ""

    def pull_fn(remote: str, local: str, timeout: int) -> bool:
        # 只写非 .dbg 文件 → strict verify 缺少关键文件
        Path(local).mkdir(parents=True, exist_ok=True)
        (Path(local) / "noise.txt").write_text("garbage", encoding="utf-8")
        return True

    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda serial, adb_path: lambda cmd, t: shell_fn(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda serial, adb_path: pull_fn)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", lambda **kw: {"matched": 0, "pulled": 0})
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", lambda **kw: True)

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(serial="dev_strict", job_id=77, state_store=store, config=cfg)
    assert r.pulled == 0
    assert any(e.startswith("pull_verify_failed:") for e in r.errors), r.errors
    # 失败目录应清理掉
    local_root = tmp_path
    for db_dir in local_root.rglob("*db.99*"):
        assert not db_dir.exists() or not any(db_dir.iterdir()), "失败 pull 应清理目录"


def test_process_logs_on_pull_failed_called_once_keeps_pending(tmp_path, monkeypatch):
    """#1044: pull 失败触发 on_pull_failed 一次，不 mark processed，pending 保留。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.44,NE,pkg,_,_,_,_,_,com.fail,2026-05-27 11:00:00.001"
    failed: list[dict] = []

    def shell_fn(cmd: str, timeout: int):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return line + "\n"
        if "cat /data/vendor/aee_exp/db_history" in cmd:
            return ""
        return ""

    def pull_fn(remote: str, local: str, timeout: int) -> bool:
        return False

    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda serial, adb_path: lambda cmd, t: shell_fn(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda serial, adb_path: pull_fn)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", lambda **kw: {"matched": 0, "pulled": 0})
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", lambda **kw: True)

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r1 = process_device_logs(
        serial="dev_fail",
        job_id=1044,
        state_store=store,
        config=cfg,
        on_pull_failed=failed.append,
    )
    assert r1.pulled == 0
    assert r1.pending_remaining == 1
    assert len(failed) == 1
    assert failed[0]["error"] == "adb_pull_failed"
    assert failed[0]["exhausted"] is False

    r2 = process_device_logs(
        serial="dev_fail",
        job_id=1044,
        state_store=store,
        config=cfg,
        on_pull_failed=failed.append,
    )
    assert r2.pending_remaining == 1
    assert len(failed) == 1, "failure_reported 应只回调一次"
    pending_raw = store.get_state("watcher:aee:dev_fail:aee_exp:pending_pull", "{}")
    assert "db.44" in pending_raw
    processed_raw = store.get_state("watcher:aee:dev_fail:aee_exp:processed_entries", "[]")
    assert "db.44" not in processed_raw


def test_process_logs_pull_retry_exhausted_marks_processed_no_cross_tick_revival(
    tmp_path, monkeypatch,
):
    """#829: pull_retry_limit 耗尽后记入 processed，下一轮不把同一行以 retry_count=0 复活。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    stale_line = (
        "/data/aee_exp/db.44,NE,pkg,_,_,_,_,_,com.stale,2026-05-27 11:00:00.001"
    )
    new_line = (
        "/data/aee_exp/db.55,NE,pkg,_,_,_,_,_,com.new,2026-05-27 12:00:00.001"
    )
    history = stale_line + "\n"
    pull_calls: list[str] = []
    failed: list[dict] = []

    def shell_fn(cmd: str, timeout: int):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return history
        if "cat /data/vendor/aee_exp/db_history" in cmd:
            return ""
        return ""

    def pull_fn(remote: str, local: str, timeout: int) -> bool:
        pull_calls.append(remote)
        return False

    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda serial, adb_path: lambda cmd, t: shell_fn(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda serial, adb_path: pull_fn)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", lambda **kw: {"matched": 0, "pulled": 0})
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", lambda **kw: True)

    cfg = ProcessConfig(
        export_mobilelog=False,
        export_bugreport=False,
        pull_retry_limit=2,
    )
    # retry_count 按 tick 递增（每 tick 每行最多 pull 一次），limit=2 → 两失败后第三 tick 耗尽
    for _ in range(2):
        process_device_logs(
            serial="dev_exhaust",
            job_id=829,
            state_store=store,
            config=cfg,
            on_pull_failed=failed.append,
        )
    assert len(pull_calls) == 2

    r_exhaust = process_device_logs(
        serial="dev_exhaust",
        job_id=829,
        state_store=store,
        config=cfg,
        on_pull_failed=failed.append,
    )
    assert r_exhaust.pulled == 0
    assert r_exhaust.pending_remaining == 0
    assert any(e.startswith("pull_retry_exceeded:") for e in r_exhaust.errors)
    assert failed[-1]["exhausted"] is True
    pulls_after_exhaust = len(pull_calls)

    processed_key = state_key("dev_exhaust", "aee_exp")
    processed_raw = json.loads(store.get_state(processed_key))
    assert stale_line in processed_raw

    process_device_logs(
        serial="dev_exhaust",
        job_id=829,
        state_store=store,
        config=cfg,
        on_pull_failed=failed.append,
    )
    assert len(pull_calls) == pulls_after_exhaust, "exhausted 行不得跨 tick 复活重拉"

    history = stale_line + "\n" + new_line + "\n"
    process_device_logs(
        serial="dev_exhaust",
        job_id=829,
        state_store=store,
        config=cfg,
        on_pull_failed=failed.append,
    )
    assert len(pull_calls) == pulls_after_exhaust + 1, "仅新行应进入 pending 并 pull 一次"
    pending_raw = store.get_state("watcher:aee:dev_exhaust:aee_exp:pending_pull", "{}")
    assert "db.44" not in pending_raw
    assert "db.55" in pending_raw


def test_process_logs_mobilelog_uses_stp_subdir_default(tmp_path, monkeypatch):
    """ADR-0025 D3: mobilelog 落在事件目录(local_target_dir)内的 mobilelog/ 子目录。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.delenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", raising=False)
    store = _MemStore()
    line = "/data/aee_exp/db.01,CRASH,pkg,_,_,_,_,_,com.app,2026-05-27 10:15:22.123"

    def shell_fn(cmd: str, timeout: int):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return line + "\n"
        if "cat /data/vendor/aee_exp/db_history" in cmd:
            return ""
        return ""

    def pull_fn(remote: str, local: str, timeout: int) -> bool:
        Path(local).mkdir(parents=True, exist_ok=True)
        (Path(local) / "main.dbg").write_text("data", encoding="utf-8")
        return True

    captured: dict[str, Path] = {}

    def fake_mobilelog(**kw):
        captured["output_dir"] = kw["output_dir"]
        # 模拟 mobilelog.py 默认行为:写到 resolve_mobilelog_subdir() 子目录
        from backend.agent.aee.mobilelog import _resolve_mobilelog_subdir

        target = kw["output_dir"] / _resolve_mobilelog_subdir()
        target.mkdir(parents=True, exist_ok=True)
        (target / "main_log_dummy").write_text("x", encoding="utf-8")
        return {"matched": 1, "pulled": 1}

    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda serial, adb_path: lambda cmd, t: shell_fn(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda serial, adb_path: pull_fn)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", fake_mobilelog)
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", lambda **kw: True)

    cfg = ProcessConfig(export_mobilelog=True, export_bugreport=False)
    r = process_device_logs(serial="dev_sd", job_id=88, state_store=store, config=cfg)
    assert r.pulled == 1
    assert "output_dir" in captured
    # ADR-0025 方案 C: output_dir 应为事件目录(local_target_dir),非设备级 base_output_dir
    # 事件目录名格式: {ts}_{db_path_basename},如 2026_0527_101522_123_db.01
    assert captured["output_dir"].name.startswith("2026_"), \
        f"output_dir 应为事件目录,实际: {captured['output_dir']}"
    assert "db.01" in captured["output_dir"].name, \
        f"事件目录应含 db_path basename,实际: {captured['output_dir'].name}"
    from backend.agent.aee.mobilelog import _resolve_mobilelog_subdir

    subdir = _resolve_mobilelog_subdir()
    landed = captured["output_dir"] / subdir
    assert landed.is_dir(), f"应写入事件目录内 {subdir}/,实际: {list(captured['output_dir'].iterdir())}"


def test_process_logs_mobilelog_subdir_stp_fallback(tmp_path, monkeypatch):
    """T0.5-2 D3: default (stp) 时 mobilelog/ 布局；correlated 逃生口回退旧布局。"""
    monkeypatch.delenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", raising=False)
    from backend.agent.aee.mobilelog import _resolve_mobilelog_subdir

    assert _resolve_mobilelog_subdir() == "mobilelog"

    monkeypatch.setenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", "correlated")
    assert _resolve_mobilelog_subdir() == "correlated_mobilelogs"


# ----------------------------------------------------------------------
# M0/PR #2 — on_new_entry 回调
# ----------------------------------------------------------------------


def _setup_pdl_stubs(monkeypatch, history_line: str):
    """共享桩:伪造 shell/pull/mobilelog/bugreport,使 process_device_logs 走通成功 pull 分支。"""

    def shell_fn(cmd: str, timeout: int):
        if "getprop" in cmd:
            props = {
                "ro.product.name": "X6851-OP",
                "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "16",
            }
            for key, val in props.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return history_line + "\n"
        if "cat /data/vendor/aee_exp/db_history" in cmd:
            return ""
        return ""

    def pull_fn(remote: str, local: str, timeout: int) -> bool:
        Path(local).mkdir(parents=True, exist_ok=True)
        (Path(local) / "main.dbg").write_text("ok", encoding="utf-8")
        return True

    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda serial, adb_path: lambda cmd, t: shell_fn(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda serial, adb_path: pull_fn)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", lambda **kw: {"matched": 0, "pulled": 0})
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", lambda **kw: True)


def test_process_device_logs_on_new_entry_called(tmp_path, monkeypatch):
    """on_new_entry 回调:pull 成功时被调用一次,payload 字段完整;第二次同 line 不再触发。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.42,Java (JE),pkg,_,_,_,_,_,com.example.app,2026-05-28 10:15:22.123"
    _setup_pdl_stubs(monkeypatch, line)

    captured: list[dict] = []

    def on_new(payload: dict) -> None:
        captured.append(payload)

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r1 = process_device_logs(
        serial="dev_cb", job_id=42,
        state_store=store, config=cfg, on_new_entry=on_new,
    )
    assert r1.pulled == 1
    assert len(captured) == 1
    payload = captured[0]
    assert payload["line"] == line
    assert payload["aee_type"] == "aee_exp"
    assert payload["parsed"]["db_path"] == "/data/aee_exp/db.42"
    assert payload["parsed"]["pkg_name"] == "com.example.app"
    assert payload["parsed"]["timestamp"] == "2026-05-28 10:15:22.123"
    assert payload["parsed"]["event_type"] == "CRASH"
    assert payload["parsed"]["raw_event_type"] == "Java (JE)"
    assert payload["parsed"]["event_subtype"] == "JE"
    assert isinstance(payload["output_subdir"], Path)
    assert payload["output_subdir"].is_dir()
    # output_subdir 应位于 aee_type 子目录下
    assert payload["output_subdir"].parent.name == "aee_exp"

    # 第二次:line 已 processed → on_new_entry 不再触发
    r2 = process_device_logs(
        serial="dev_cb", job_id=42,
        state_store=store, config=cfg, on_new_entry=on_new,
    )
    assert r2.pulled == 0
    assert len(captured) == 1, "已处理的 line 不应再次触发回调"


def test_process_device_logs_on_new_entry_exception_swallowed(tmp_path, monkeypatch):
    """on_new_entry 抛异常时:主流程不崩,pulled 依旧 +1,line 被标记 processed。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.77,CRASH,pkg,_,_,_,_,_,com.boom.app,2026-05-28 10:15:22.123"
    _setup_pdl_stubs(monkeypatch, line)

    call_count = {"n": 0}

    def on_new_explode(payload: dict) -> None:
        call_count["n"] += 1
        raise RuntimeError("intentional callback failure")

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(
        serial="dev_boom", job_id=77,
        state_store=store, config=cfg, on_new_entry=on_new_explode,
    )
    # 回调抛错被吞 → 主流程继续:pulled 仍 +1、line 入 processed
    assert r.pulled == 1
    assert call_count["n"] == 1
    assert line in r.new_timestamps or len(r.new_timestamps) == 1
    key = state_key("dev_boom", "aee_exp")
    saved = json.loads(store.get_state(key))
    assert line in saved, "回调失败不应阻止 line 被标记为 processed"


def test_process_device_logs_prioritizes_newer_entries_when_backlog_exists(tmp_path, monkeypatch):
    """backlog 存在时应优先处理更新的 db_history 条目,避免 fresh AEE 排到最后。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    lines = [
        "/data/aee_exp/db.01,CRASH,pkg,_,_,_,_,_,com.old,2026-05-28 10:00:00.000",
        "/data/aee_exp/db.02,CRASH,pkg,_,_,_,_,_,com.mid,2026-05-28 10:05:00.000",
        "/data/aee_exp/db.03,CRASH,pkg,_,_,_,_,_,com.new,2026-05-28 10:10:00.000",
    ]
    _setup_pdl_stubs(monkeypatch, "\n".join(lines))

    seen_paths: list[str] = []

    def on_new(payload: dict) -> None:
        seen_paths.append(payload["parsed"]["db_path"])

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(
        serial="dev_fresh_first",
        job_id=89,
        state_store=store,
        config=cfg,
        on_new_entry=on_new,
    )

    assert r.pulled == 3
    assert seen_paths == [
        "/data/aee_exp/db.03",
        "/data/aee_exp/db.02",
        "/data/aee_exp/db.01",
    ]


def test_process_device_logs_emits_when_local_aee_dir_already_exists(tmp_path, monkeypatch):
    """目录已落盘但当前 run 未 processed 时,仍应回调并纳入当前 run。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.55,CRASH,pkg,_,_,_,_,_,com.reuse.app,2026-06-01 19:20:00.123"
    _setup_pdl_stubs(monkeypatch, line)

    folder_name = get_aee_log_folder_name(
        getprop=lambda name, timeout=10: {
            "ro.product.name": "X6851-OP",
            "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
            "ro.build.version.incremental": "0401",
            "ro.build.version.release": "16",
        }.get(name, ""),
        run_date_stamp="0601",
    )
    assert folder_name is not None
    existing_dir = resolve_device_output_dir(
        local_root=tmp_path,
        folder_name=folder_name,
        serial="dev_existing_dir",
    ) / "aee_exp" / f"{format_timestamp_for_filename('2026-06-01 19:20:00.123')}_db.55"
    existing_dir.mkdir(parents=True, exist_ok=True)
    (existing_dir / "main.dbg").write_text("ok", encoding="utf-8")

    captured: list[dict] = []
    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(
        serial="dev_existing_dir",
        job_id=90,
        state_store=store,
        config=cfg,
        run_date_stamp="0601",
        on_new_entry=captured.append,
    )

    assert r.pulled == 1
    assert captured and captured[0]["parsed"]["db_path"] == "/data/aee_exp/db.55"
    saved = json.loads(store.get_state(state_key("dev_existing_dir", "aee_exp"), "[]"))
    assert line in saved


def test_process_device_logs_enriches_from_local_exp_main(tmp_path, monkeypatch):
    """本地 AEE 目录已有 __exp_main.txt 时,应回填 subtype 和 package。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.66,CRASH,pkg,_,_,_,_,_,unknown,2026-06-01 20:20:00.123"
    _setup_pdl_stubs(monkeypatch, line)

    folder_name = get_aee_log_folder_name(
        getprop=lambda name, timeout=10: {
            "ro.product.name": "X6851-OP",
            "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
            "ro.build.version.incremental": "0401",
            "ro.build.version.release": "16",
        }.get(name, ""),
        run_date_stamp="0601",
    )
    assert folder_name is not None
    existing_dir = resolve_device_output_dir(
        local_root=tmp_path,
        folder_name=folder_name,
        serial="dev_existing_meta",
    ) / "aee_exp" / f"{format_timestamp_for_filename('2026-06-01 20:20:00.123')}_db.66"
    existing_dir.mkdir(parents=True, exist_ok=True)
    (existing_dir / "main.dbg").write_text("ok", encoding="utf-8")
    (existing_dir / "__exp_main.txt").write_text(
        "\n".join([
            "Build Info: 'foo'",
            "Exception Class: Java (JE)",
            "Current Executing Process:",
            "com.android.systemui",
            "Package: com.android.settings",
        ]),
        encoding="utf-8",
    )

    captured: list[dict] = []
    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(
        serial="dev_existing_meta",
        job_id=91,
        state_store=store,
        config=cfg,
        run_date_stamp="0601",
        on_new_entry=captured.append,
    )

    assert r.pulled == 1
    assert captured
    assert captured[0]["parsed"]["event_subtype"] == "JE"
    assert captured[0]["parsed"]["pkg_name"] == "com.android.settings"


def test_process_device_logs_persists_processed_before_on_new_entry(tmp_path, monkeypatch):
    """#803: on_new_entry 回调前 processed/pending 应已落盘，避免 emit 后崩溃重发。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.89,CRASH,pkg,_,_,_,_,_,com.emit.app,2026-05-28 10:15:22.123"
    _setup_pdl_stubs(monkeypatch, line)

    observed: dict[str, object] = {}

    def on_new(payload: dict) -> None:
        observed["saved"] = json.loads(
            store.get_state(state_key("dev_emit", "aee_exp"), "[]")
        )
        observed["pending"] = json.loads(
            store.get_state("watcher:aee:dev_emit:aee_exp:pending_pull", "{}")
        )

    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(
        serial="dev_emit",
        job_id=89,
        state_store=store,
        config=cfg,
        on_new_entry=on_new,
    )
    assert r.pulled == 1
    assert line in observed["saved"]
    assert observed["pending"] == {}


def test_process_device_logs_persists_processed_before_side_effects(tmp_path, monkeypatch):
    """执行 mobilelog 副作用前,processed/pending 状态应已落盘。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.88,CRASH,pkg,_,_,_,_,_,com.persist.app,2026-05-28 10:15:22.123"
    _setup_pdl_stubs(monkeypatch, line)

    from backend.agent.aee import processor as proc_mod

    observed: dict[str, object] = {}

    def fake_mobilelog(**kw):
        observed["saved"] = json.loads(
            store.get_state(state_key("dev_persist", "aee_exp"), "[]")
        )
        observed["pending"] = json.loads(
            store.get_state("watcher:aee:dev_persist:aee_exp:pending_pull", "{}")
        )
        return {"matched": 0, "pulled": 0}

    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", fake_mobilelog)

    cfg = ProcessConfig(export_mobilelog=True, export_bugreport=False)
    r = process_device_logs(
        serial="dev_persist",
        job_id=88,
        state_store=store,
        config=cfg,
    )
    assert r.pulled == 1
    assert line in observed["saved"]
    assert observed["pending"] == {}


def test_process_device_logs_exports_on_existing_dir_when_side_exports_missing(
    tmp_path, monkeypatch,
):
    """AEE 目录已落盘但缺 mobilelog/bugreport 时,仍应触发首次关联导出。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.77,Native (NE),pkg,_,_,_,_,_,com.app,2026-06-30 10:08:55.000"
    _setup_pdl_stubs(monkeypatch, line)

    folder_name = get_aee_log_folder_name(
        getprop=lambda name, timeout=10: {
            "ro.product.name": "X6851-OP",
            "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
            "ro.build.version.incremental": "0401",
            "ro.build.version.release": "16",
        }.get(name, ""),
        run_date_stamp="0630",
    )
    assert folder_name is not None
    existing_dir = resolve_device_output_dir(
        local_root=tmp_path,
        folder_name=folder_name,
        serial="dev_missing_exports",
    ) / "aee_exp" / f"{format_timestamp_for_filename('2026-06-30 10:08:55.000')}_db.77.NE"
    existing_dir.mkdir(parents=True, exist_ok=True)
    (existing_dir / "main.dbg").write_text("ok", encoding="utf-8")

    export_calls = {"mobilelog": 0, "bugreport": 0}
    from backend.agent.aee import processor as proc_mod

    def fake_mobilelog(**kw):
        export_calls["mobilelog"] += 1
        return {"matched": 1, "pulled": 1}

    def fake_bugreport(**kw):
        export_calls["bugreport"] += 1
        return True

    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", fake_mobilelog)
    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", fake_bugreport)

    cfg = ProcessConfig(export_mobilelog=True, export_bugreport=True)
    r = process_device_logs(
        serial="dev_missing_exports",
        job_id=101,
        state_store=store,
        config=cfg,
        run_date_stamp="0630",
    )

    assert r.pulled == 1
    assert export_calls == {"mobilelog": 1, "bugreport": 1}


def test_side_exports_run_bugreport_before_mobilelog_and_outside_extraction_slot(
    tmp_path, monkeypatch,
):
    """#4521: 必须先抓 bugreport 后拉 mobilelog，且 bugreport 期间不占 host_extraction_slot。"""
    from backend.agent.aee import processor as proc_mod
    from backend.agent.aee.extraction_slot import (
        host_extraction_slot,
        reset_extraction_slot_for_tests,
    )

    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_PULLS", "1")
    monkeypatch.setenv("STP_BUGREPORT_MAX_EVENT_AGE_SECONDS", "600")
    reset_extraction_slot_for_tests()

    store = _MemStore()
    line = "/data/aee_exp/db.91.JE,Java (JE),pkg,_,_,_,_,_,com.google.android.apps.adm,2026-06-30 12:00:00.000"
    _setup_pdl_stubs(monkeypatch, line)

    order: list[str] = []
    captured_br_kwargs: dict = {}
    slot_free_during_bugreport = {"ok": False}

    def fake_bugreport(**kw):
        order.append("bugreport")
        captured_br_kwargs.update(kw)
        # 若 host_extraction_slot 仍被当前调用占住，在 limit=1 下再次进入会死锁；
        # 能成功进入并立即退出证明 bugreport 已与 HDD pull 槽完全解耦。
        with host_extraction_slot(purpose="probe-other-device"):
            slot_free_during_bugreport["ok"] = True
        return True

    def fake_mobilelog(**kw):
        order.append("mobilelog")
        return {"matched": 1, "pulled": 1}

    monkeypatch.setattr(proc_mod, "export_bugreport_for_timestamp", fake_bugreport)
    monkeypatch.setattr(proc_mod, "export_correlated_mobilelogs", fake_mobilelog)

    try:
        cfg = ProcessConfig(export_mobilelog=True, export_bugreport=True)
        r = process_device_logs(
            serial="dev_order",
            job_id=109,
            state_store=store,
            config=cfg,
            run_date_stamp="0630",
        )
    finally:
        reset_extraction_slot_for_tests()

    assert r.pulled == 1
    assert order == ["bugreport", "mobilelog"]
    assert slot_free_during_bugreport["ok"] is True
    assert captured_br_kwargs["event_type"] == "CRASH"
    assert captured_br_kwargs["event_subtype"] == "JE"
    assert captured_br_kwargs["pkg_name"] == "com.google.android.apps.adm"
    assert captured_br_kwargs["max_event_age_seconds"] == 600


def test_process_device_logs_skips_side_exports_when_already_present(
    tmp_path, monkeypatch,
):
    """mobilelog/bugreport 已存在时不重复导出。"""
    monkeypatch.setenv("STP_AEE_LOCAL_ROOT", str(tmp_path))
    store = _MemStore()
    line = "/data/aee_exp/db.88,CRASH,pkg,_,_,_,_,_,com.app,2026-06-30 11:00:00.000"
    _setup_pdl_stubs(monkeypatch, line)

    folder_name = get_aee_log_folder_name(
        getprop=lambda name, timeout=10: {
            "ro.product.name": "X6851-OP",
            "ro.build.display.id": "X6851-OP-16.3.0.022(SU_0401)",
            "ro.build.version.incremental": "0401",
            "ro.build.version.release": "16",
        }.get(name, ""),
        run_date_stamp="0630",
    )
    assert folder_name is not None
    ts_label = format_timestamp_for_filename("2026-06-30 11:00:00.000")
    existing_dir = resolve_device_output_dir(
        local_root=tmp_path,
        folder_name=folder_name,
        serial="dev_has_exports",
    ) / "aee_exp" / f"{ts_label}_db.88"
    existing_dir.mkdir(parents=True, exist_ok=True)
    (existing_dir / "main.dbg").write_text("ok", encoding="utf-8")
    from backend.agent.aee.mobilelog import _resolve_mobilelog_subdir
    from backend.agent.aee.paths import resolve_bugreport_subdir

    ml_dir = existing_dir / _resolve_mobilelog_subdir()
    ml_dir.mkdir(parents=True, exist_ok=True)
    (ml_dir / "main_log_test").write_text("x", encoding="utf-8")
    br_dir = existing_dir / resolve_bugreport_subdir()
    br_dir.mkdir(parents=True, exist_ok=True)
    (br_dir / f"{ts_label}_bugreport.zip").write_bytes(b"PK")

    export_calls = {"mobilelog": 0, "bugreport": 0}
    from backend.agent.aee import processor as proc_mod

    monkeypatch.setattr(
        proc_mod,
        "export_correlated_mobilelogs",
        lambda **kw: export_calls.__setitem__("mobilelog", export_calls["mobilelog"] + 1),
    )
    monkeypatch.setattr(
        proc_mod,
        "export_bugreport_for_timestamp",
        lambda **kw: export_calls.__setitem__("bugreport", export_calls["bugreport"] + 1) or True,
    )

    cfg = ProcessConfig(export_mobilelog=True, export_bugreport=True)
    r = process_device_logs(
        serial="dev_has_exports",
        job_id=102,
        state_store=store,
        config=cfg,
        run_date_stamp="0630",
    )

    assert r.pulled == 1
    assert export_calls == {"mobilelog": 0, "bugreport": 0}


def test_get_aee_local_root_default_is_hdd(monkeypatch):
    """方案 C: get_aee_local_root() 默认回退 Agent 本地 HDD 路径。"""
    from backend.agent.aee.paths import get_aee_local_root

    monkeypatch.delenv("STP_AEE_LOCAL_ROOT", raising=False)
    monkeypatch.delenv("STP_AEE_SSD_FALLBACK_ROOT", raising=False)
    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    monkeypatch.delenv("STP_WATCHER_NFS_BASE_DIR", raising=False)
    monkeypatch.delenv("STP_NFS_ROOT", raising=False)
    monkeypatch.setattr(
        "backend.agent.aee.paths._default_ssd_fallback_root",
        lambda: Path("/unwritable/ssd-fallback"),
    )
    monkeypatch.setattr(
        "backend.agent.aee.paths._is_writable_hdd_root",
        lambda p: str(p) == "/mnt/hdd/aee_events",
    )
    assert get_aee_local_root() == Path("/mnt/hdd/aee_events")


def test_get_aee_local_root_ssd_fallback_when_hdd_unusable(monkeypatch, tmp_path):
    from backend.agent.aee.paths import get_aee_local_root

    monkeypatch.delenv("STP_AEE_LOCAL_ROOT", raising=False)
    ssd = tmp_path / "ssd-aee"
    ssd.mkdir()
    monkeypatch.setenv("STP_AEE_SSD_FALLBACK_ROOT", str(ssd))
    monkeypatch.setattr("backend.agent.aee.paths._is_writable_hdd_root", lambda _p: False)
    assert get_aee_local_root() == ssd


def test_get_aee_local_root_ignores_central_storage_keys(monkeypatch):
    """HDD 第一落点不得回落到中心存储键。"""
    from backend.agent.aee.paths import get_aee_local_root

    monkeypatch.delenv("STP_AEE_LOCAL_ROOT", raising=False)
    monkeypatch.delenv("STP_AEE_SSD_FALLBACK_ROOT", raising=False)
    monkeypatch.setenv("STP_AEE_NFS_ROOT", "/mnt/stp-aee")
    monkeypatch.setenv("STP_WATCHER_NFS_BASE_DIR", "/mnt/watcher")
    monkeypatch.setenv("STP_AEE_CIFS_ROOT", "/mnt/cifs")
    monkeypatch.setenv("STP_NFS_ROOT", "/mnt/storage")
    monkeypatch.setattr(
        "backend.agent.aee.paths._default_ssd_fallback_root",
        lambda: Path("/unwritable/ssd-fallback"),
    )
    monkeypatch.setattr(
        "backend.agent.aee.paths._is_writable_hdd_root",
        lambda p: str(p) == "/mnt/hdd/aee_events",
    )
    assert get_aee_local_root() == Path("/mnt/hdd/aee_events")


# ----------------------------------------------------------------------
# #78 子任务 3 / #72 现场修复:
#   process_device_logs 在 local_root 不可写时把 PermissionError 转为
#   result.errors 项并 return,而非上抛 — 让 reconciler._run() 的连续
#   tick 错误上限接管自关闭,避免 11M 行 ERROR 日志死循环。
# ----------------------------------------------------------------------

def test_process_device_logs_local_root_not_writable_returns_error(monkeypatch):
    """STP_AEE_LOCAL_ROOT 不可写 → result.errors 含 local_root_not_writable 项。"""
    store = _MemStore()
    # adb shell 桩:让 getprop 拿到合法 folder_name、cat 拿到 db_history 行
    fake_history = (
        "/data/aee_exp/db.00.NE,Native (NE),pid,pid,99,/data/vendor/core/,1,"
        "SIGSEGV,com.example.app,2026-07-25 10:00:00"
    )

    def _shell(cmd: str, timeout: int = 30):
        if "getprop" in cmd:
            for key, val in {
                "ro.product.name": "ELA-LX2",
                "ro.build.display.id": "ELA-LX2-15-260701V104",
                "ro.build.version.incremental": "0401",
                "ro.build.version.release": "15",
            }.items():
                if key in cmd:
                    return val
        if "cat /data/aee_exp/db_history" in cmd:
            return fake_history
        return ""

    def _pull(remote: str, local: str, timeout: int) -> bool:
        return False

    from backend.agent.aee import processor as proc_mod
    monkeypatch.setattr(proc_mod, "make_adb_shell_fn", lambda s, a: lambda cmd, t: _shell(cmd, t))
    monkeypatch.setattr(proc_mod, "make_adb_pull_fn", lambda s, a: _pull)

    # /proc 下 root 用户也不可 mkdir → 触发 PermissionError → 转 result.errors
    forbidden_root = Path("/proc/stp_forbidden_local_root_test")
    cfg = ProcessConfig(export_mobilelog=False, export_bugreport=False)
    r = process_device_logs(
        serial="dev_ro",
        job_id=42,
        state_store=store,
        config=cfg,
        local_root=forbidden_root,
    )

    assert r.pulled == 0
    assert any(
        err.startswith("local_root_not_writable:") for err in r.errors
    ), f"expected local_root_not_writable in errors, got {r.errors!r}"
    # 错误项应记录 root 路径 + 异常类型(可接受 PermissionError / OSError / FileNotFoundError)
    err_str = next(err for err in r.errors if err.startswith("local_root_not_writable:"))
    assert str(forbidden_root) in err_str
    # IOError 子类之一(PermissionError / FileNotFoundError / OSError 等)
    assert any(
        name in err_str for name in ("PermissionError", "OSError", "FileNotFoundError")
    )


# ---------------------------------------------------------------------------
# #88: pending 队列排序必须容忍混合时区(aware/naive)
# ---------------------------------------------------------------------------


def _pending(**ts_by_key):
    return {k: {"timestamp": v} for k, v in ts_by_key.items()}


def test_pending_sort_tolerates_mixed_aware_and_naive():
    """#88 回归:同一 db_history 里 CST 行(aware)与未知时区行(naive)混排。

    直接拿 parse_timestamp 返回值排序会抛
    `TypeError: can't compare offset-naive and offset-aware datetimes`,
    冒出 process_device_logs 中断整轮 → runtime AEE 不 emit;叠加 reconciler
    的连续 tick 错误上限,还会让 reconciler 自我关闭。
    """
    pending = _pending(
        cst="Fri Jul 17 13:41:47 CST 2026",       # aware (+8)
        unknown_tz="Fri Jul 17 13:45:00 XYZ 2026",  # naive(时区不认识)
    )
    ordered = _iter_pending_tasks_newest_first(pending)
    assert {k for k, _ in ordered} == {"cst", "unknown_tz"}


def test_pending_sort_all_timestamp_flavours():
    """CST / 无时区 / 未知时区 / ISO / 非法 / 空 六种混在一起都不能炸。"""
    pending = _pending(
        cst="Fri Jul 17 13:41:47 CST 2026",
        unknown_tz="Fri Jul 17 13:45:00 XYZ 2026",
        no_tz="Fri Jul 17 13:50:00 2026",
        iso="2026-07-17 13:55:00.000",
        garbage="not-a-timestamp",
        empty="",
    )
    ordered = _iter_pending_tasks_newest_first(pending)
    assert len(ordered) == 6

    keys = [k for k, _ in ordered]
    # 可解析的排在不可解析的前面(newest-first,不可解析垫底)
    assert set(keys[:4]) == {"cst", "unknown_tz", "no_tz", "iso"}
    assert set(keys[4:]) == {"garbage", "empty"}


def test_pending_sort_orders_by_device_wall_clock():
    """排序依据是设备墙钟先后 —— aware 的 CST 不应因换算而错位。"""
    pending = _pending(
        older="Fri Jul 17 10:00:00 CST 2026",
        newer="Fri Jul 17 20:00:00 2026",
    )
    assert [k for k, _ in _iter_pending_tasks_newest_first(pending)] == ["newer", "older"]


def test_pending_sort_all_unparseable_does_not_raise():
    """全部不可解析时(key 均为 (False, datetime.min))也不能抛。"""
    pending = _pending(a="garbage", b="", c="also-garbage")
    assert len(_iter_pending_tasks_newest_first(pending)) == 3
