"""#4600-8: UNKNOWN/empty DLE platform belongs to the MTK partition."""

from pathlib import Path

import pytest

from backend.agent.aee.scan_scope import scan_sources, stage_spill_inputs
from backend.agent.scan_runner import ScanRunner


@pytest.fixture(autouse=True)
def _reset_scan_runner():
    ScanRunner._reset_for_tests()
    yield
    ScanRunner._reset_for_tests()


@pytest.mark.parametrize("platform", ["MTK", "UNKNOWN", "", None, "unknown "])
def test_scan_runner_keeps_unknown_and_empty_platform_events_in_mtk(
    tmp_path: Path, monkeypatch, platform,
):
    runner = ScanRunner.instance()
    runner.configure(
        scan_tool_python="python",
        scan_tool_script="/tools/start_log_scan.py",
        hdd_root=str(tmp_path),
    )
    events = [
        {"id": "mtk-candidate", "serial": "SER-A", "platform": platform},
        {"id": "unisoc", "serial": "SER-A", "platform": "UNISOC"},
        {"id": "qcom", "serial": "SER-A", "platform": "QCOM"},
    ]
    monkeypatch.setattr("backend.agent.scan_runner.load_scan_events", lambda *args: events)
    monkeypatch.setattr(runner, "run_local_scan", lambda **kwargs: None)

    runner.run_scan_and_upload(42, "host-1", is_final=False)

    assert [ev["id"] for ev in runner._scan_events] == ["mtk-candidate"]


@pytest.mark.parametrize("platform", ["MTK", "UNKNOWN", "", None])
def test_scan_sources_routes_unknown_and_empty_to_mtk_only(tmp_path: Path, platform):
    hdd = tmp_path / "hdd"
    scan_root = tmp_path / "staged"
    rel = Path("V1_1104_MonkeyAEEinfo") / "SER-A" / "vendor_aee_exp" / "event"
    (hdd / rel).mkdir(parents=True)
    (scan_root / rel).mkdir(parents=True)
    events = [
        {"id": "mtk-candidate", "local_path": str(hdd / rel), "platform": platform},
        {"id": "unisoc", "local_path": str(hdd / rel), "platform": "UNISOC"},
        {"id": "qcom", "local_path": str(hdd / rel), "platform": "QCOM"},
    ]

    mtk_sources = scan_sources(hdd, scan_root, events, platform="mtk")
    unisoc_sources = scan_sources(hdd, scan_root, events, platform="unisoc")

    assert [src["id"] for src in mtk_sources] == ["mtk-candidate"]
    assert [src["id"] for src in unisoc_sources] == ["unisoc"]


def _mtk_spill_case(tmp_path: Path, platform, dle_id: str = "dle-1"):
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    local_dir = hdd / "V1_1104_MonkeyAEEinfo" / "SER-A" / "vendor_aee_exp" / "event"
    local_dir.mkdir(parents=True)
    (local_dir / "main.dbg").write_bytes(b"evidence")
    remote_dir = nfs / "devices" / "42" / dle_id / "event"
    remote_dir.mkdir(parents=True)
    (remote_dir / "main.dbg").write_bytes(b"evidence")
    ev = {
        "id": dle_id,
        "serial": "SER-A",
        "platform": platform,
        "plan_run_id": 42,
        "host_id": "host-1",
        "local_path": str(local_dir),
        "remote_path": str(remote_dir),
        "occurrence_key": "occurrence-1",
    }
    item = {
        "dle_id": dle_id,
        "remote_path": str(remote_dir),
        "occurrence_key": "occurrence-1",
    }
    return hdd, nfs, ev, item


def _unisoc_spill_case(tmp_path: Path, platform, dle_id: str = "dle-1"):
    hdd = tmp_path / "hdd"
    nfs = tmp_path / "nfs"
    local_dir = hdd / "uniview_events" / "42" / "V1" / "SER-A" / "event"
    local_dir.mkdir(parents=True)
    (local_dir / "unievent_info").write_text("{}\n")
    remote_dir = nfs / "devices" / "42" / dle_id / "event"
    remote_dir.mkdir(parents=True)
    (remote_dir / "unievent_info").write_text("{}\n")
    ev = {
        "id": dle_id,
        "serial": "SER-A",
        "platform": platform,
        "plan_run_id": 42,
        "host_id": "host-1",
        "local_path": str(local_dir),
        "remote_path": str(remote_dir),
        "occurrence_key": "occurrence-1",
    }
    item = {
        "dle_id": dle_id,
        "remote_path": str(remote_dir),
        "occurrence_key": "occurrence-1",
    }
    return hdd, nfs, ev, item


@pytest.mark.parametrize("platform", ["MTK", "UNKNOWN", "", None])
def test_stage_spill_inputs_accepts_unknown_and_empty_for_mtk(tmp_path: Path, platform):
    hdd, nfs, ev, item = _mtk_spill_case(tmp_path, platform)
    scan_root = tmp_path / "staged"
    scan_root.mkdir()

    sources = stage_spill_inputs(
        hdd, scan_root, nfs, 42, ["SER-A"], [item], [ev], platform="mtk",
    )

    assert [src["id"] for src in sources] == ["dle-1"]
    assert sources[0]["source"] == "spill"
    assert (Path(sources[0]["scan_path"]) / "main.dbg").read_bytes() == b"evidence"


@pytest.mark.parametrize("platform", ["MTK", "UNKNOWN", "", None])
def test_stage_spill_inputs_keeps_unknown_and_empty_out_of_unisoc(tmp_path: Path, platform):
    hdd, nfs, ev, item = _unisoc_spill_case(tmp_path, platform)
    scan_root = tmp_path / "staged"
    scan_root.mkdir()

    with pytest.raises(ValueError, match="outside partition"):
        stage_spill_inputs(
            hdd, scan_root, nfs, 42, ["SER-A"], [item], [ev], platform="unisoc",
        )


def test_stage_spill_inputs_rejects_unisoc_event_for_mtk(tmp_path: Path):
    hdd, nfs, ev, item = _mtk_spill_case(tmp_path, "UNISOC")
    scan_root = tmp_path / "staged"
    scan_root.mkdir()

    with pytest.raises(ValueError, match="outside partition"):
        stage_spill_inputs(
            hdd, scan_root, nfs, 42, ["SER-A"], [item], [ev], platform="mtk",
        )


def test_stage_spill_inputs_accepts_unisoc_event_for_unisoc(tmp_path: Path):
    hdd, nfs, ev, item = _unisoc_spill_case(tmp_path, "UNISOC")
    scan_root = tmp_path / "staged"
    scan_root.mkdir()

    sources = stage_spill_inputs(
        hdd, scan_root, nfs, 42, ["SER-A"], [item], [ev], platform="unisoc",
    )

    assert [src["id"] for src in sources] == ["dle-1"]
    assert (Path(sources[0]["scan_path"]) / "unievent_info").read_text() == "{}\n"
