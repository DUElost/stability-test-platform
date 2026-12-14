"""#4469：UNIVIEW 事件摘要提取、历史归档回退解析与 DLE/CrashDetails 透出测试。"""

from __future__ import annotations

import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from backend.agent.aee.collectors.unisoc import UnisocPlatformCollector
from backend.agent.contracts.uniview_info import (
    extract_uniview_event_summary,
    summarize_unievent_info_text,
)
from backend.services.plan_run_result_views import build_plan_run_log_events
from backend.services.plan_run_watcher_summary import _resolve_uniview_event_summary

_UVLO_UNIEVENT_INFO = """{"sn":"0008NX26C3000113","software_version":"trunk-16-261205V406","soc_model":"UMS9230E"}
{"event_id":"103000002","event_type":"FAULT","event_level":"GENERAL","event_name":"Boot Category"}
{"kick_datetime":"2026-12-11_22:28:07.635","event_time":1796999287635,"reboot_reason":"uvlo pwroff","pwroff_reason":"uvlo pwroff","reboot_reason":"Sudden momentary power loss"}
"""

_PANIC_UNIEVENT_INFO = """{"sn":"0008NX26C3000999","software_version":"trunk-16-261205V406"}
{"event_id":"103000002","event_type":"FAULT","event_level":"CRITICAL","event_name":"Boot Category"}
{"kick_datetime":"2026-12-11_18:00:00.000","event_time":1796983200000,"reboot_reason":"ap_watchdog_timeout","pwroff_reason":"watchdog"}
"""


def test_summarize_unievent_info_text_uvlo_and_panic():
    uvlo = summarize_unievent_info_text(_UVLO_UNIEVENT_INFO)
    assert uvlo["pwroff_reason"] == "uvlo pwroff"
    assert uvlo["reboot_reason"] == "uvlo pwroff"
    assert uvlo["kick_datetime"] == "2026-12-11_22:28:07.635"
    assert uvlo["hint_category"] == "environment_power"
    assert "低电欠压断电" in uvlo["event_summary"]
    assert "Sudden momentary power loss" in uvlo["event_summary"]

    panic = summarize_unievent_info_text(_PANIC_UNIEVENT_INFO)
    assert panic["hint_category"] == "kernel_panic"
    assert "系统异常重启" in panic["event_summary"]
    assert "ap_watchdog_timeout" in panic["event_summary"]

    assert extract_uniview_event_summary({}) == {}


def test_unisoc_collector_populates_extra_summary():
    with tempfile.TemporaryDirectory() as tmpdir:
        event_dir = Path(tmpdir) / "Reboot.103000002"
        event_dir.mkdir()
        (event_dir / "unievent_info").write_text(_UVLO_UNIEVENT_INFO, encoding="utf-8")

        meta = UnisocPlatformCollector().parse_metadata(event_dir)
        assert meta.event_subtype == "Reboot"
        assert meta.extra_summary is not None
        assert meta.extra_summary["pwroff_reason"] == "uvlo pwroff"
        assert meta.extra_summary["hint_category"] == "environment_power"


def test_resolve_uniview_event_summary_reads_archived_unievent_info_and_caches():
    with tempfile.TemporaryDirectory() as tmpdir:
        ev_dir = Path(tmpdir) / "devices" / "2188" / "evt1" / "Reboot.103000002"
        ev_dir.mkdir(parents=True)
        (ev_dir / "unievent_info").write_text(_UVLO_UNIEVENT_INFO, encoding="utf-8")

        cache: dict[str, dict] = {}
        with patch.dict("os.environ", {"STP_AEE_NFS_ROOT": tmpdir}):
            summary = _resolve_uniview_event_summary(
                "UNIVIEW",
                {},
                dle_remote_path=str(ev_dir),
                cache=cache,
            )
        assert summary["pwroff_reason"] == "uvlo pwroff"
        assert summary["hint_category"] == "environment_power"
        assert "低电欠压断电" in summary["event_summary"]
        assert str(ev_dir.resolve()) in cache


def test_build_plan_run_log_events_enriches_uniview_summary():
    with tempfile.TemporaryDirectory() as tmpdir:
        ev_dir = Path(tmpdir) / "devices" / "2188" / "evt1" / "Reboot.103000002"
        ev_dir.mkdir(parents=True)
        (ev_dir / "unievent_info").write_text(_UVLO_UNIEVENT_INFO, encoding="utf-8")

        dle_row = SimpleNamespace(
            id="evt-1",
            serial="0008NX26C3000113",
            platform="UNISOC",
            event_type="UNIVIEW",
            event_subtype="Reboot",
            state="REMOTE",
            local_path="/data/ylog/uniview_exception/Reboot.103000002",
            remote_path=str(ev_dir),
            detected_at=datetime(2026, 12, 11, 14, 28, 53, tzinfo=timezone.utc),
            device_timestamp=datetime(2026, 12, 11, 14, 28, 7, tzinfo=timezone.utc),
            job_id=215189,
            host_id="172-21-15-64",
            signal_seq_no=1,
        )

        with (
            patch.dict("os.environ", {"STP_AEE_NFS_ROOT": tmpdir}),
            patch(
                "backend.services.plan_run_result_views.list_plan_run_device_log_events",
                return_value=([dle_row], 1),
            ),
            patch(
                "backend.services.plan_run_result_views.list_plan_run_device_log_event_platforms",
                return_value=["UNISOC"],
            ),
            patch(
                "backend.services.plan_run_result_views.facts.list_verified_publication_dle_ids",
                return_value=set(),
            ),
        ):
            out = build_plan_run_log_events(MagicMock(), 2188)

        assert len(out.items) == 1
        item = out.items[0]
        assert item.pwroff_reason == "uvlo pwroff"
        assert item.hint_category == "environment_power"
        assert "低电欠压断电" in (item.event_summary or "")
