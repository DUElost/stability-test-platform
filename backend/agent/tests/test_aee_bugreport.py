"""export_bugreport_for_timestamp 落盘子目录测试 (C-2 / D3)。

覆盖：
    - 默认布局（stp）→ bugreport 落盘到 `bugreport/`（ADR-0025 D3）
    - 逃生口 STP_WATCHER_AEE_SUBDIR_LAYOUT=correlated → 回退 `correlated_bugreports/`（对齐 monolith）
    - 与 mobilelog 共用同一 paths.resolve_*_subdir 逃生口
"""

from __future__ import annotations

import subprocess
from pathlib import Path


from backend.agent.aee import bugreport as br


def _fake_run_writes_zip(argv, **kwargs):
    """伪造 adb bugreport：把内容写到 argv[-1](.partial 临时文件),返回 rc=0。"""
    temp_path = argv[-1]
    Path(temp_path).parent.mkdir(parents=True, exist_ok=True)
    Path(temp_path).write_bytes(b"PK\x03\x04 fake-bugreport-zip")
    return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")


def _export(tmp_path) -> bool:
    return br.export_bugreport_for_timestamp(
        serial="SERIAL1",
        timestamp_str="2026-05-28 10:00:00.000",
        output_dir=tmp_path,
        event_type="CRASH",
        cooldown_seconds=0,   # 绕过冷却,纯测落盘目录名
    )


def test_bugreport_default_subdir_is_bugreport(tmp_path, monkeypatch):
    monkeypatch.delenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", raising=False)
    monkeypatch.setattr(br.subprocess, "run", _fake_run_writes_zip)

    assert _export(tmp_path) is True

    subdirs = [p.name for p in tmp_path.iterdir() if p.is_dir()]
    assert subdirs == ["bugreport"], f"默认应落盘 bugreport/,实际 {subdirs}"
    files = list((tmp_path / "bugreport").iterdir())
    assert len(files) == 1
    assert files[0].name.endswith("_bugreport.zip")


def test_bugreport_correlated_layout_uses_correlated_bugreports(tmp_path, monkeypatch):
    monkeypatch.setenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", "correlated")
    monkeypatch.setattr(br.subprocess, "run", _fake_run_writes_zip)

    assert _export(tmp_path) is True

    subdirs = [p.name for p in tmp_path.iterdir() if p.is_dir()]
    assert subdirs == ["correlated_bugreports"], f"correlated 逃生口应落盘 correlated_bugreports/,实际 {subdirs}"


def test_bugreport_subdir_shares_escape_hatch_with_mobilelog(monkeypatch):
    """C-2: bugreport 与 mobilelog 共用 paths.resolve_*_subdir 逃生口语义。"""
    from backend.agent.aee.paths import resolve_bugreport_subdir, resolve_mobilelog_subdir

    monkeypatch.delenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", raising=False)
    assert resolve_bugreport_subdir() == "bugreport"
    assert resolve_mobilelog_subdir() == "mobilelog"

    monkeypatch.setenv("STP_WATCHER_AEE_SUBDIR_LAYOUT", "correlated")
    assert resolve_bugreport_subdir() == "correlated_bugreports"
    assert resolve_mobilelog_subdir() == "correlated_mobilelogs"


def test_bugreport_failed_attempt_does_not_poison_cooldown(tmp_path, monkeypatch):
    """失败的 bugreport 导出不应写入 cooldown,下一次应允许立即重试。"""
    calls = {"n": 0}

    def _fake_run_fail_then_succeed(argv, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(
                args=argv, returncode=1, stdout="", stderr="boom",
            )
        temp_path = Path(argv[-1])
        temp_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.write_bytes(b"PK\x03\x04 fake-bugreport-zip")
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout="", stderr="",
        )

    monkeypatch.setattr(br.subprocess, "run", _fake_run_fail_then_succeed)
    br._last_export_ts.clear()

    first = br.export_bugreport_for_timestamp(
        serial="SERIAL1",
        timestamp_str="2026-05-28 10:00:00.000",
        output_dir=tmp_path,
        event_type="CRASH",
        cooldown_seconds=300,
    )
    second = br.export_bugreport_for_timestamp(
        serial="SERIAL1",
        timestamp_str="2026-05-28 10:00:00.000",
        output_dir=tmp_path,
        event_type="CRASH",
        cooldown_seconds=300,
    )

    assert first is False
    assert second is True, "失败导出不应占用 cooldown,第二次应允许立即重试"
    assert calls["n"] == 2, "第二次必须真正再次执行 adb bugreport"


def test_bugreport_accepts_adb_appended_zip_suffix(tmp_path, monkeypatch):
    """adb bugreport 可能在给定路径后追加 .zip,应能正确 rename 到最终文件。"""

    def _fake_run_appends_zip(argv, **kwargs):
        temp_path = Path(argv[-1])
        temp_path.parent.mkdir(parents=True, exist_ok=True)
        Path(f"{temp_path}.zip").write_bytes(b"PK\x03\x04 fake-bugreport-zip")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(br.subprocess, "run", _fake_run_appends_zip)

    assert _export(tmp_path) is True
    final = tmp_path / "bugreport" / "2026_0528_100000_000_bugreport.zip"
    assert final.is_file()
    assert final.read_bytes().startswith(b"PK")


def test_bugreport_skips_stale_event_without_creating_dir(tmp_path, monkeypatch):
    """#4521: 超出新鲜度阈值的历史事件直接跳过，不调 adb、不建空 bugreport/ 目录。"""
    called = {"n": 0}

    def _should_not_run(argv, **kwargs):
        called["n"] += 1
        return _fake_run_writes_zip(argv, **kwargs)

    monkeypatch.setattr(br.subprocess, "run", _should_not_run)
    br._last_export_ts.clear()

    ok = br.export_bugreport_for_timestamp(
        serial="SERIAL_STALE",
        timestamp_str="2026-05-28 10:00:00.000",
        output_dir=tmp_path,
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.google.android.apps.adm",
        cooldown_seconds=300,
        max_event_age_seconds=900,
    )

    assert ok is False
    assert called["n"] == 0
    assert not (tmp_path / "bugreport").exists()


def test_bugreport_captures_fresh_event_within_max_age(tmp_path, monkeypatch):
    """#4521: 新鲜度窗口内的实时事件正常落盘。"""
    from datetime import datetime, timedelta

    monkeypatch.setattr(br.subprocess, "run", _fake_run_writes_zip)
    br._last_export_ts.clear()
    fresh_ts = (datetime.now() - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S.000")

    ok = br.export_bugreport_for_timestamp(
        serial="SERIAL_FRESH",
        timestamp_str=fresh_ts,
        output_dir=tmp_path,
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.google.android.apps.adm",
        cooldown_seconds=300,
        max_event_age_seconds=900,
    )

    assert ok is True
    assert len(list((tmp_path / "bugreport").glob("*_bugreport.zip"))) == 1


def test_bugreport_fine_grained_cooldown_prevents_starvation_with_device_debounce(
    tmp_path, monkeypatch,
):
    """#4521: 高频单包冷却只节流同 (serial, subtype, pkg)，不同包度过短物理防抖即可抓取。"""
    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(br.time, "time", lambda: fake_clock["t"])
    monkeypatch.setattr(br.subprocess, "run", _fake_run_writes_zip)
    br._last_export_ts.clear()

    # t=1000: camera JE 首次抓取成功
    assert br.export_bugreport_for_timestamp(
        serial="DEV1",
        timestamp_str="2026-05-28 10:00:00.000",
        output_dir=tmp_path / "e1",
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.myos.camera",
        cooldown_seconds=300,
        device_debounce_seconds=30,
    ) is True

    # t=1010: camera JE 再次发生 → 命中 300s 细粒度冷却
    fake_clock["t"] = 1010.0
    assert br.export_bugreport_for_timestamp(
        serial="DEV1",
        timestamp_str="2026-05-28 10:00:10.000",
        output_dir=tmp_path / "e2",
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.myos.camera",
        cooldown_seconds=300,
        device_debounce_seconds=30,
    ) is False

    # t=1015: 另一包 apps.adm 紧跟着崩溃 → 命中 30s 整机物理防抖
    fake_clock["t"] = 1015.0
    assert br.export_bugreport_for_timestamp(
        serial="DEV1",
        timestamp_str="2026-05-28 10:00:15.000",
        output_dir=tmp_path / "e3",
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.google.android.apps.adm",
        cooldown_seconds=300,
        device_debounce_seconds=30,
    ) is False

    # t=1035: 超过 30s 整机防抖，apps.adm 不被 camera 的 300s 冷却饿死 → 放行抓取
    fake_clock["t"] = 1035.0
    assert br.export_bugreport_for_timestamp(
        serial="DEV1",
        timestamp_str="2026-05-28 10:00:35.000",
        output_dir=tmp_path / "e4",
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.google.android.apps.adm",
        cooldown_seconds=300,
        device_debounce_seconds=30,
    ) is True
    assert (tmp_path / "e4" / "bugreport").is_dir()

    # t=1070: camera 仍在 300s 冷却内 → 依旧跳过
    fake_clock["t"] = 1070.0
    assert br.export_bugreport_for_timestamp(
        serial="DEV1",
        timestamp_str="2026-05-28 10:01:10.000",
        output_dir=tmp_path / "e5",
        event_type="CRASH",
        event_subtype="JE",
        pkg_name="com.myos.camera",
        cooldown_seconds=300,
        device_debounce_seconds=30,
    ) is False
    assert not (tmp_path / "e5" / "bugreport").exists()


def test_bugreport_failure_timeout_and_invalid_zip_leave_no_empty_dir(tmp_path, monkeypatch):
    """#4521: 失败 / 超时 / 非法非 ZIP 输出均不遗留空 bugreport/ 目录或 .partial 垃圾。"""
    br._last_export_ts.clear()

    # 1. rc != 0
    monkeypatch.setattr(
        br.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            args=argv, returncode=1, stdout="", stderr="failed",
        ),
    )
    d_fail = tmp_path / "fail"
    assert br.export_bugreport_for_timestamp(
        serial="S1", timestamp_str="2026-05-28 10:00:00.000", output_dir=d_fail,
        event_type="CRASH", cooldown_seconds=0,
    ) is False
    assert not (d_fail / "bugreport").exists()
    assert list(d_fail.glob("*partial*")) == []

    # 2. TimeoutExpired
    def _raise_timeout(argv, **kw):
        Path(argv[-1]).write_bytes(b"PK\x03\x04 truncated")
        raise subprocess.TimeoutExpired(argv, 10)

    monkeypatch.setattr(br.subprocess, "run", _raise_timeout)
    d_to = tmp_path / "timeout"
    assert br.export_bugreport_for_timestamp(
        serial="S1", timestamp_str="2026-05-28 10:00:00.000", output_dir=d_to,
        event_type="CRASH", cooldown_seconds=0,
    ) is False
    assert not (d_to / "bugreport").exists()
    assert list(d_to.glob("*partial*")) == []

    # 3. rc == 0 但输出不是有效 ZIP 头（如纯文本错误输出）
    def _write_garbage(argv, **kw):
        Path(argv[-1]).write_text("error: device offline", encoding="utf-8")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(br.subprocess, "run", _write_garbage)
    d_bad = tmp_path / "garbage"
    assert br.export_bugreport_for_timestamp(
        serial="S1", timestamp_str="2026-05-28 10:00:00.000", output_dir=d_bad,
        event_type="CRASH", cooldown_seconds=0,
    ) is False
    assert not (d_bad / "bugreport").exists()
    assert list(d_bad.glob("*partial*")) == []
