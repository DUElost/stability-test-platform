"""B14 U1 isolated PostgreSQL tests: §5 capacity bounds, §7 counter-examples, retention, and shadow read."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from backend.core.database import AsyncSessionLocal, async_engine


@pytest.fixture
async def async_session(db_session):
    del db_session  # ensure testcontainers PG & tables are initialized
    async with AsyncSessionLocal() as session:
        yield session
    await async_engine.dispose()

from backend.agent.contracts.segment_evidence import (
    MAX_MATERIALS_PER_SEGMENT,
    NORMAL_MATERIAL_CAP,
    build_segment_evidence_envelope,
    derive_segment_id,
)
from backend.models.device_lease import DeviceLease
from backend.models.enums import (
    DeviceStatus,
    HostStatus,
    JobStatus,
    LeaseStatus,
    LeaseType,
    PlanRunStatus,
)
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.segment_evidence import SegmentEvidenceMaterial, SegmentProjection
from backend.scheduler import cron_scheduler
from backend.services.agent_step_status import StepTraceIn, upload_agent_step_traces
from backend.services.errors import Conflict
from backend.services.segment_evidence import (
    build_plan_run_segment_evidence_shadow,
)


def _powercycle_pipeline(slots: list[tuple[str, int]]) -> dict:
    return {
        "lifecycle": {
            "timeout_seconds": 3600,
            "init": [
                {
                    "step_id": slot,
                    "step_key": slot,
                    "action": "script:powercycle_setup",
                    "version": "1.2.11",
                    "params": {"test_times": times},
                }
                for slot, times in slots
            ],
            "patrol": {
                "interval_seconds": 300,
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


async def _seed_run_with_jobs(
    async_session,
    *,
    pipelines: list[dict],
    run_status: str = PlanRunStatus.RUNNING.value,
    started_at: datetime | None = None,
) -> tuple[PlanRun, list[tuple[JobInstance, str]]]:
    suffix = uuid4().hex[:8]
    host = Host(
        id=f"h-{suffix}",
        hostname=f"host-{suffix}",
        ip="127.0.0.1",
        status=HostStatus.ONLINE.value,
    )
    async_session.add(host)
    await async_session.flush()

    plan = Plan(
        name=f"plan-{suffix}",
    )
    async_session.add(plan)
    await async_session.flush()

    run = PlanRun(
        plan_id=plan.id,
        status=run_status,
        plan_snapshot={"name": plan.name, "plan_id": plan.id},
        run_type="MANUAL",
        triggered_by="test",
        started_at=started_at or datetime.now(timezone.utc),
    )
    async_session.add(run)
    await async_session.flush()

    out_jobs: list[tuple[JobInstance, str]] = []
    for idx, pdef in enumerate(pipelines):
        dev = Device(
            serial=f"SER-{suffix}-{idx}",
            host_id=host.id,
            status=DeviceStatus.BUSY.value,
        )
        async_session.add(dev)
        await async_session.flush()

        job = JobInstance(
            plan_run_id=run.id,
            plan_id=plan.id,
            device_id=dev.id,
            host_id=host.id,
            status=JobStatus.RUNNING.value,
            pipeline_def=pdef,
        )
        async_session.add(job)
        await async_session.flush()

        token = f"tok-{suffix}-{idx}"
        lease = DeviceLease(
            device_id=dev.id,
            job_id=job.id,
            host_id=host.id,
            lease_type=LeaseType.JOB.value,
            status=LeaseStatus.ACTIVE.value,
            fencing_token=token,
            lease_generation=1,
            agent_instance_id=f"agent-{suffix}",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        async_session.add(lease)
        await async_session.flush()
        out_jobs.append((job, token))

    await async_session.commit()
    return run, out_jobs


@pytest.mark.asyncio
async def test_b14_u1_e2e_slots_idempotency_conflict_token_rotation_and_shadow(async_session):
    p_two_slots = _powercycle_pipeline([("slot_a", 5), ("slot_b", 3)])
    p_adb = {
        "lifecycle": {
            "timeout_seconds": 60,
            "init": [
                {
                    "step_id": "powercycle_adb_setup",
                    "action": "script:powercycle_adb_setup",
                    "version": "1.0.0",
                    "params": {"test_times": 4},
                }
            ],
            "teardown": [],
        }
    }
    p_legacy = {"stages": {"execute": []}}

    run, jobs = await _seed_run_with_jobs(
        async_session, pipelines=[p_two_slots, p_adb, p_legacy]
    )
    job_two, tok_1 = jobs[0]

    seg_a = derive_segment_id(job_two.id, "slot_a")
    seg_b = derive_segment_id(job_two.id, "slot_b")

    # 1. Two static slots + same action unit across two different trace_event_ids -> counted once!
    env_a1 = build_segment_evidence_envelope(
        job_id=job_two.id,
        slot_key="slot_a",
        segment_id=seg_a,
        observation_seq=1,
        stage="patrol",
        step_id="powercycle_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"uri": "nfs://missing-file.json", "original_state": "missing"},
        evidence={"boot_transitions": ["boot-1", "boot-2"]},
    )
    env_a2_same_action = build_segment_evidence_envelope(
        job_id=job_two.id,
        slot_key="slot_a",
        segment_id=seg_a,
        observation_seq=2,
        stage="teardown",
        step_id="powercycle_finish",
        event_type="COMPLETED",
        evidence_kind="specialty_finish",
        source_ref={"uri": "nfs://missing-file.json", "original_state": "missing"},
        evidence={"boot_transitions": ["boot-2"], "business_status": "PASS"},
    )
    await upload_agent_step_traces(
        async_session,
        [
            StepTraceIn(
                job_id=job_two.id,
                step_id="powercycle_check",
                stage="patrol",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_a1["trace_event_id"],
                metadata={"segment_evidence": env_a1},
                fencing_token=tok_1,
            ),
            StepTraceIn(
                job_id=job_two.id,
                step_id="powercycle_finish",
                stage="teardown",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_a2_same_action["trace_event_id"],
                metadata={"segment_evidence": env_a2_same_action},
                fencing_token=tok_1,
            ),
        ],
    )

    # 2. Idempotent retry of env_a1 -> no duplicate material
    await upload_agent_step_traces(
        async_session,
        [
            StepTraceIn(
                job_id=job_two.id,
                step_id="powercycle_check",
                stage="patrol",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_a1["trace_event_id"],
                metadata={"segment_evidence": env_a1},
                fencing_token=tok_1,
            )
        ],
    )

    # 3. Same trace_event_id with DIFFERENT content on slot_b -> conflict & insufficient_evidence!
    env_b1 = build_segment_evidence_envelope(
        job_id=job_two.id,
        slot_key="slot_b",
        segment_id=seg_b,
        observation_seq=1,
        stage="patrol",
        step_id="powercycle_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "powercycle_check"},
        evidence={"boot_transitions": ["b-1"]},
    )
    env_b1_mutated = build_segment_evidence_envelope(
        job_id=job_two.id,
        slot_key="slot_b",
        segment_id=seg_b,
        observation_seq=1,
        stage="patrol",
        step_id="powercycle_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "powercycle_check"},
        evidence={"boot_transitions": ["b-1", "b-2"]},
        trace_event_id=env_b1["trace_event_id"],
    )
    await upload_agent_step_traces(
        async_session,
        [
            StepTraceIn(
                job_id=job_two.id,
                step_id="powercycle_check",
                stage="patrol",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_b1["trace_event_id"],
                metadata={"segment_evidence": env_b1},
                fencing_token=tok_1,
            )
        ],
    )
    await upload_agent_step_traces(
        async_session,
        [
            StepTraceIn(
                job_id=job_two.id,
                step_id="powercycle_check",
                stage="patrol",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_b1_mutated["trace_event_id"],
                metadata={"segment_evidence": env_b1_mutated},
                fencing_token=tok_1,
            )
        ],
    )

    # 4. Token rotation: stale token rejected with 409 Conflict
    lease = (
        await async_session.execute(
            select(DeviceLease).where(DeviceLease.job_id == job_two.id)
        )
    ).scalar_one()
    lease.fencing_token = "tok-rotated-2"
    await async_session.commit()

    with pytest.raises(Conflict):
        await upload_agent_step_traces(
            async_session,
            [
                StepTraceIn(
                    job_id=job_two.id,
                    step_id="powercycle_check",
                    stage="patrol",
                    event_type="COMPLETED",
                    status="COMPLETED",
                    trace_event_id="segtrace:stale",
                    metadata={"segment_evidence": env_a1},
                    fencing_token=tok_1,
                )
            ],
        )

    # 5. Shadow read: full-run aggregation BEFORE pagination!
    shadow_page1 = await build_plan_run_segment_evidence_shadow(
        async_session, run.id, limit=1, offset=0
    )
    assert shadow_page1["summary"]["total_segments"] == 3  # slot_a, slot_b, adb
    assert shadow_page1["summary"]["uncovered_host_adb_count"] == 1
    assert shadow_page1["summary"]["uncovered_job_count"] == 1
    assert shadow_page1["summary"]["totals_by_specialty_unit"]["power-cycle"]["proven_total"] == 2
    assert len(shadow_page1["segments"]) == 1

    shadow_all = await build_plan_run_segment_evidence_shadow(
        async_session, run.id, limit=50, offset=0
    )
    by_slot = {s["slot_key"]: s for s in shadow_all["segments"]}
    assert by_slot["slot_a"]["verdict"] == "proven_positive"
    assert by_slot["slot_a"]["proven_count"] == 2
    assert by_slot["slot_a"]["evidence_refs"][0]["original_state"] == "missing"
    assert by_slot["slot_b"]["verdict"] == "insufficient_evidence"
    assert by_slot["slot_b"]["proven_count"] is None
    assert "trace_key_content_conflict" in by_slot["slot_b"]["reason_codes"]
    assert by_slot["powercycle_adb_setup"]["coverage_status"] == "uncovered_host_adb"
    assert by_slot["powercycle_adb_setup"]["verdict"] == "insufficient_evidence"


@pytest.mark.asyncio
async def test_b14_u1_full_segment_zero_vs_partial_zero_and_capacity_pg_benchmark(
    async_session, db_session, monkeypatch
):
    pdef = _powercycle_pipeline([("slot_zero", 5), ("slot_partial", 5), ("slot_overflow", 10)])
    run, jobs = await _seed_run_with_jobs(
        async_session,
        pipelines=[pdef],
        run_status=PlanRunStatus.SUCCESS.value,
        started_at=datetime.now(timezone.utc) - timedelta(days=90),
    )
    job, tok = jobs[0]
    seg_zero = derive_segment_id(job.id, "slot_zero")
    seg_partial = derive_segment_id(job.id, "slot_partial")
    seg_over = derive_segment_id(job.id, "slot_overflow")

    # Full-segment zero refutation -> proven_zero (0)
    env_zero = build_segment_evidence_envelope(
        job_id=job.id,
        slot_key="slot_zero",
        segment_id=seg_zero,
        observation_seq=1,
        stage="teardown",
        step_id="powercycle_finish",
        event_type="COMPLETED",
        evidence_kind="specialty_finish",
        source_ref={"step_id": "powercycle_finish"},
        evidence={"full_segment_zero_refuted": True, "business_status": "INCOMPLETE"},
    )
    # Local/partial refutation WITHOUT full_segment_zero_refuted=True -> insufficient_evidence (None), never false 0!
    env_partial = build_segment_evidence_envelope(
        job_id=job.id,
        slot_key="slot_partial",
        segment_id=seg_partial,
        observation_seq=1,
        stage="patrol",
        step_id="powercycle_check",
        event_type="COMPLETED",
        evidence_kind="patrol_observation",
        source_ref={"step_id": "powercycle_check"},
        evidence={"full_segment_zero_refuted": False, "service_alive": True},
    )
    await upload_agent_step_traces(
        async_session,
        [
            StepTraceIn(
                job_id=job.id,
                step_id="powercycle_finish",
                stage="teardown",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_zero["trace_event_id"],
                metadata={"segment_evidence": env_zero},
                fencing_token=tok,
            ),
            StepTraceIn(
                job_id=job.id,
                step_id="powercycle_check",
                stage="patrol",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_partial["trace_event_id"],
                metadata={"segment_evidence": env_partial},
                fencing_token=tok,
            ),
        ],
    )

    # Overflow 1024 budget on slot_overflow: send 1020 normal patrol observations + late finish
    batch = []
    for seq in range(1, 1021):
        env = build_segment_evidence_envelope(
            job_id=job.id,
            slot_key="slot_overflow",
            segment_id=seg_over,
            observation_seq=seq,
            stage="patrol",
            step_id="powercycle_check",
            event_type="COMPLETED",
            evidence_kind="patrol_observation",
            source_ref={"step_id": "powercycle_check"},
            evidence={"action_unit_id": f"boot-{seq}"},
        )
        batch.append(
            StepTraceIn(
                job_id=job.id,
                step_id="powercycle_check",
                stage="patrol",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env["trace_event_id"],
                metadata={"segment_evidence": env},
                fencing_token=tok,
            )
        )
    # Upload in chunks of 200
    for i in range(0, len(batch), 200):
        await upload_agent_step_traces(async_session, batch[i : i + 200])

    # Late finish still fits in reserved tail slots (<= 1024)
    env_finish = build_segment_evidence_envelope(
        job_id=job.id,
        slot_key="slot_overflow",
        segment_id=seg_over,
        observation_seq=1021,
        stage="teardown",
        step_id="powercycle_finish",
        event_type="COMPLETED",
        evidence_kind="specialty_finish",
        source_ref={"step_id": "powercycle_finish"},
        evidence={"business_status": "PASS"},
    )
    await upload_agent_step_traces(
        async_session,
        [
            StepTraceIn(
                job_id=job.id,
                step_id="powercycle_finish",
                stage="teardown",
                event_type="COMPLETED",
                status="COMPLETED",
                trace_event_id=env_finish["trace_event_id"],
                metadata={"segment_evidence": env_finish},
                fencing_token=tok,
            )
        ],
    )

    shadow = await build_plan_run_segment_evidence_shadow(async_session, run.id)
    by_slot = {s["slot_key"]: s for s in shadow["segments"]}
    assert by_slot["slot_zero"]["verdict"] == "proven_zero"
    assert by_slot["slot_zero"]["proven_count"] == 0
    assert by_slot["slot_partial"]["verdict"] == "insufficient_evidence"
    assert by_slot["slot_partial"]["proven_count"] is None
    assert by_slot["slot_overflow"]["budget_exceeded"] is True
    assert by_slot["slot_overflow"]["material_count"] <= MAX_MATERIALS_PER_SEGMENT
    assert by_slot["slot_overflow"]["material_count"] == NORMAL_MATERIAL_CAP + 2  # +1 budget_gap +1 finish
    assert by_slot["slot_overflow"]["verdict"] == "proven_positive"
    assert "material_budget_exceeded" in by_slot["slot_overflow"]["reason_codes"]

    # Measure PG fixture size (bytes, rows, relation & index size)
    stats = (
        await async_session.execute(
            text(
                """
                SELECT
                    (SELECT count(*) FROM segment_projection) AS proj_rows,
                    (SELECT count(*) FROM segment_evidence_material) AS mat_rows,
                    (SELECT coalesce(sum(material_bytes), 0) FROM segment_evidence_material) AS mat_logical_bytes,
                    pg_relation_size('segment_projection') AS proj_rel_bytes,
                    pg_indexes_size('segment_projection') AS proj_idx_bytes,
                    pg_relation_size('segment_evidence_material') AS mat_rel_bytes,
                    pg_indexes_size('segment_evidence_material') AS mat_idx_bytes
                """
            )
        )
    ).mappings().one()
    print(f"B14_U1_PG_BENCHMARK={dict(stats)}")
    assert stats["mat_rows"] <= MAX_MATERIALS_PER_SEGMENT + 2


def test_b14_u1_retention_cleanup_deletes_segment_evidence(db_session, monkeypatch):
    suffix = uuid4().hex[:8]
    host = Host(
        id=f"h-ret-{suffix}",
        hostname=f"host-ret-{suffix}",
        ip="127.0.0.1",
        status=HostStatus.ONLINE.value,
    )
    plan = Plan(name=f"plan-ret-{suffix}")
    db_session.add_all([host, plan])
    db_session.flush()

    run = PlanRun(
        plan_id=plan.id,
        status=PlanRunStatus.SUCCESS.value,
        plan_snapshot={"name": plan.name, "plan_id": plan.id},
        run_type="MANUAL",
        triggered_by="test",
        started_at=datetime.now(timezone.utc) - timedelta(days=90),
    )
    dev = Device(
        serial=f"SER-RET-{suffix}",
        host_id=host.id,
        status=DeviceStatus.ONLINE.value,
    )
    db_session.add_all([run, dev])
    db_session.flush()

    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=dev.id,
        host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def=_powercycle_pipeline([("slot_ret", 2)]),
    )
    db_session.add(job)
    db_session.flush()

    proj = SegmentProjection(
        plan_run_id=run.id,
        job_id=job.id,
        device_id=dev.id,
        specialty="power-cycle",
        slot_key="slot_ret",
        segment_id=derive_segment_id(job.id, "slot_ret"),
    )
    db_session.add(proj)
    db_session.flush()

    mat = SegmentEvidenceMaterial(
        plan_run_id=run.id,
        job_id=job.id,
        segment_projection_id=proj.id,
        segment_id=proj.segment_id,
        slot_key="slot_ret",
        trace_event_id=f"segtrace:ret-{suffix}",
        observation_seq=1,
        stage="init",
        step_id="slot_ret",
        event_type="COMPLETED",
        evidence_kind="segment_prepared",
        content_digest="0" * 64,
        admission_source="test",
        material_bytes=10,
        material_json={"ok": True},
    )
    db_session.add(mat)
    db_session.commit()

    monkeypatch.setattr(cron_scheduler, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(cron_scheduler, "purge_orphan_dle_events", lambda: 0)
    monkeypatch.setattr(cron_scheduler, "purge_run_storage_dirs", lambda *_a, **_kw: set())
    monkeypatch.setattr(db_session, "close", lambda: None)
    cron_scheduler.run_retention_cleanup()

    assert db_session.query(SegmentProjection).filter_by(plan_run_id=run.id).count() == 0
    assert db_session.query(SegmentEvidenceMaterial).filter_by(plan_run_id=run.id).count() == 0
    db_session.commit()
