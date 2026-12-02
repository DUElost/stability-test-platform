"""B14 U1 Agent-side isolated tests: contracts, SQLite persistence, 3 crash windows, throttling, 409."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.agent.contracts.segment_evidence import (
    MAX_MATERIAL_RECORD_BYTES,
    PROGRESS_MERGE_WINDOW_SECONDS,
    derive_segment_id,
    encode_standardized_material,
    extract_frozen_segments_from_pipeline_def,
)
from backend.agent.registry.local_db import LocalDB
from backend.agent.registry.patrol_checkpoint_store import PatrolCycleCheckpointStore
from backend.agent.segment_evidence_runtime import SegmentEvidenceRuntime
from backend.agent.step_trace_uploader import StepTraceUploader


def _two_slot_pipeline() -> dict:
    return {
        "lifecycle": {
            "timeout_seconds": 60,
            "init": [
                {
                    "step_id": "powercycle_setup_a",
                    "step_key": "slot_a",
                    "action": "script:powercycle_setup",
                    "version": "1.2.11",
                    "params": {"test_times": 5},
                },
                {
                    "step_id": "powercycle_setup_b",
                    "step_key": "slot_b",
                    "action": "script:powercycle_setup",
                    "version": "1.2.11",
                    "params": {"test_times": 3},
                },
            ],
            "patrol": {
                "interval_seconds": 30,
                "steps": [
                    {
                        "step_id": "powercycle_check",
                        "action": "script:powercycle_check",
                        "version": "1.0.13",
                        "params": {},
                    }
                ],
            },
            "teardown": [],
        }
    }


def test_two_static_slots_distinct_segment_ids():
    pdef = _two_slot_pipeline()
    segs = extract_frozen_segments_from_pipeline_def(101, pdef)
    assert len(segs) == 2
    assert segs[0]["slot_key"] == "slot_a"
    assert segs[1]["slot_key"] == "slot_b"
    assert segs[0]["segment_id"] != segs[1]["segment_id"]
    assert segs[0]["segment_id"] == derive_segment_id(101, "slot_a")
    assert segs[0]["planned_count"] == 5
    assert segs[1]["planned_count"] == 3


def test_local_db_segment_schema_idempotent_and_seq_watermark(tmp_path: Path):
    db = LocalDB()
    db_path = str(tmp_path / "agent.db")
    db.initialize(db_path)
    # Re-initialize should be idempotent
    db.initialize(db_path)

    seg_id = derive_segment_id(77, "slot_a")
    state = db.register_segment_state(77, "slot_a", seg_id, "power-cycle", planned_count=10)
    assert state["segment_id"] == seg_id
    assert state["init_completed"] is False
    assert state["next_observation_seq"] == 1

    s1 = db.allocate_segment_observation_seq(77, "slot_a")
    s2 = db.allocate_segment_observation_seq(77, "slot_a")
    assert (s1, s2) == (1, 2)

    # Takeover watermark sync advances to server watermark
    synced = db.sync_segment_observation_watermark(77, "slot_a", 10)
    assert synced == 10
    assert db.allocate_segment_observation_seq(77, "slot_a") == 10
    db.close()


def test_three_crash_windows_recovery(tmp_path: Path):
    db = LocalDB()
    db.initialize(str(tmp_path / "agent_crash.db"))
    cp_store = PatrolCycleCheckpointStore(tmp_path / "cp.db")
    cp_store.initialize()

    pdef = {
        "lifecycle": {
            "timeout_seconds": 60,
            "init": [
                {
                    "step_id": "powercycle_setup",
                    "action": "script:powercycle_setup",
                    "version": "1.2.11",
                    "params": {"test_times": 2},
                }
            ],
            "teardown": [],
        }
    }
    seg_id = derive_segment_id(501, "powercycle_setup")

    # Window 1: Segment registered, NO action intent, even if patrol_checkpoint exists ->
    # can_skip_init() MUST be False because init_completed=0.
    db.register_segment_state(501, "powercycle_setup", seg_id, "power-cycle")
    cp_store.save("501", {"cycle": 1, "cruise_elapsed_seconds": 1.0})
    rt1 = SegmentEvidenceRuntime(
        job_id=501, pipeline_def=pdef, local_db=db, fencing_token="tok-1"
    )
    assert rt1.can_skip_init() is False
    ok1, reason1 = rt1.prepare_before_init()
    assert ok1 is True and reason1 is None

    # Window 2a: Crash AFTER PENDING_ACTION intent, BEFORE confirmation, NO readback ->
    # MUST stop safely without re-executing destructive action!
    rt1.before_device_action(
        slot_key="powercycle_setup",
        step_id="powercycle_setup",
        action_id="init:powercycle_setup",
    )
    rt2_uncertain = SegmentEvidenceRuntime(
        job_id=501, pipeline_def=pdef, local_db=db, fencing_token="tok-2"
    )
    ok2, reason2 = rt2_uncertain.prepare_before_init()
    assert ok2 is False
    assert "segment_recovery_uncertain" in (reason2 or "")

    # Window 2b: Crash AFTER PENDING_ACTION intent on job 502, WITH reliable readback ->
    # confirms action, emits action_confirmed, and allows safe continuation.
    db.register_segment_state(502, "powercycle_setup", derive_segment_id(502, "powercycle_setup"), "power-cycle")
    rt_502 = SegmentEvidenceRuntime(
        job_id=502, pipeline_def=pdef, local_db=db, fencing_token="tok-1"
    )
    rt_502.before_device_action(
        slot_key="powercycle_setup",
        step_id="powercycle_setup",
        action_id="init:powercycle_setup",
    )
    rt_502_rec = SegmentEvidenceRuntime(
        job_id=502,
        pipeline_def=pdef,
        local_db=db,
        fencing_token="tok-2",
        readback_fn=lambda _intent: ("confirmed", {"action_unit_id": "boot_1"}),
    )
    ok_502, _ = rt_502_rec.prepare_before_init()
    assert ok_502 is True
    rt_502_rec.mark_init_completed("powercycle_setup")
    assert rt_502_rec.can_skip_init() is True
    db.close()


def test_agent_same_key_different_content_conflict_and_progress_throttle(tmp_path: Path):
    db = LocalDB()
    db.initialize(str(tmp_path / "agent_obs.db"))
    pdef = {
        "lifecycle": {
            "timeout_seconds": 60,
            "init": [
                {
                    "step_id": "aging_ddr_setup",
                    "action": "script:aging_ddr_setup",
                    "version": "1.0.0",
                    "params": {"aging_module_pass_count": 7},
                }
            ],
            "teardown": [],
        }
    }
    rt = SegmentEvidenceRuntime(
        job_id=601, pipeline_def=pdef, local_db=db, fencing_token="tok-1"
    )
    rt.prepare_before_init()

    # 60-min pure-progress merge window (host time, not device clock)
    e1 = rt.emit_observation(
        slot_key="aging_ddr_setup",
        stage="patrol",
        step_id="aging_ddr_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "aging_ddr_check"},
        evidence={"is_pure_progress": True, "ddr_session_id": "s1", "module_passes": []},
        is_pure_progress=True,
        now_ts=1000.0,
    )
    assert e1 is not None
    e2 = rt.emit_observation(
        slot_key="aging_ddr_setup",
        stage="patrol",
        step_id="aging_ddr_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "aging_ddr_check"},
        evidence={"is_pure_progress": True, "ddr_session_id": "s1", "module_passes": []},
        is_pure_progress=True,
        now_ts=1000.0 + PROGRESS_MERGE_WINDOW_SECONDS - 1,
    )
    assert e2 is None  # throttled within 60 minutes

    # Same key, same content -> idempotent; same key, different content -> conflict!
    dup = rt.emit_observation(
        slot_key="aging_ddr_setup",
        stage="patrol",
        step_id="aging_ddr_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "aging_ddr_check"},
        evidence={"is_pure_progress": True, "ddr_session_id": "s1", "module_passes": []},
        forced_observation_seq=e1["observation_seq"],
    )
    assert dup is not None
    conflict = rt.emit_observation(
        slot_key="aging_ddr_setup",
        stage="patrol",
        step_id="aging_ddr_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "aging_ddr_check"},
        evidence={"is_pure_progress": True, "ddr_session_id": "s1", "module_passes": [1]},
        forced_observation_seq=e1["observation_seq"],
    )
    assert conflict is not None
    assert conflict["evidence_kind"] == "attribution_conflict"
    db.close()


def test_utf8_4095_4096_4097_boundary_encoding():
    base = {
        "schema_version": 1,
        "job_id": 1,
        "slot_key": "s1",
        "segment_id": "seg_1",
        "trace_event_id": "t1",
        "observation_seq": 1,
        "evidence_kind": "patrol_observation",
        "evidence": {"note": ""},
    }
    overhead = len(json.dumps(base, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    # Test exact 4095, 4096, 4097 UTF-8 bytes including multi-byte Chinese characters ("中" = 3 UTF-8 bytes)
    target_4095 = 4095 - overhead
    # Use 3-byte chars + ASCII padding
    multibyte_4095 = "中" * (target_4095 // 3) + "a" * (target_4095 % 3)
    rec_4095, b_4095, gap_4095 = encode_standardized_material({**base, "evidence": {"note": multibyte_4095}})
    assert len(b_4095) == 4095 and gap_4095 is False

    rec_4096, b_4096, gap_4096 = encode_standardized_material({**base, "evidence": {"note": multibyte_4095 + "a"}})
    assert len(b_4096) == 4096 and gap_4096 is False

    rec_4097, b_4097, gap_4097 = encode_standardized_material({**base, "evidence": {"note": multibyte_4095 + "ab"}})
    assert gap_4097 is True
    assert rec_4097["evidence_kind"] == "budget_gap"
    assert rec_4097["actual_bytes"] == 4097
    assert len(b_4097) <= MAX_MATERIAL_RECORD_BYTES


def test_step_trace_uploader_409_does_not_rewrite_token(tmp_path: Path):
    db = LocalDB()
    db.initialize(str(tmp_path / "uploader.db"))
    db.save_step_trace(
        job_id=99,
        step_id="powercycle_setup",
        stage="init",
        event_type="COMPLETED",
        status="COMPLETED",
        fencing_token="old-stale-token",
        trace_event_id="segtrace:old",
    )
    uploader = StepTraceUploader("http://127.0.0.1:8000", db)
    resp = MagicMock()
    resp.status_code = 409
    import requests
    err = requests.HTTPError("409 Conflict", response=resp)
    with patch("backend.agent.step_trace_uploader.requests.post", side_effect=err) as mock_post:
        resolved = uploader._upload_once()
    assert resolved == 1
    # Token sent was NEVER rewritten to bypass 409
    sent_payload = mock_post.call_args.kwargs["json"][0]
    assert sent_payload["fencing_token"] == "old-stale-token"
    assert db.get_unacked_traces() == []
    db.close()
