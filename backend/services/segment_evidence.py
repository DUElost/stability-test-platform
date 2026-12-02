"""B14 U1 control-plane service: segment evidence ingest, reconciliation, and shadow read."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent.contracts.segment_evidence import (
    COVERAGE_COVERED,
    COVERAGE_UNCOVERED_HOST_ADB,
    COVERAGE_UNRESOLVED,
    EVIDENCE_KIND_ATTRIBUTION_CONFLICT,
    EVIDENCE_KIND_BUDGET_GAP,
    EVIDENCE_KIND_PATROL_OBSERVATION,
    EVIDENCE_KIND_SPECIALTY_FINISH,
    MAX_MATERIALS_PER_SEGMENT,
    NORMAL_MATERIAL_CAP,
    ORIGINAL_UNCHECKED,
    PHASE_EXPECTED,
    PROGRESS_MERGE_WINDOW_SECONDS,
    SEGMENT_EVIDENCE_RULE_VERSION,
    VERDICT_INSUFFICIENT_EVIDENCE,
    cap_projection_summary,
    compute_observation_digest,
    encode_standardized_material,
    evaluate_segment_projection,
    extract_frozen_segments_from_pipeline_def,
    is_enumerable_pipeline_def,
    validate_segment_evidence_envelope,
)
from backend.models.job import JobInstance
from backend.models.plan_run import PlanRun
from backend.models.segment_evidence import SegmentEvidenceMaterial, SegmentProjection
from backend.services.errors import NotFound

_CRITICAL_KINDS = frozenset(
    {
        EVIDENCE_KIND_SPECIALTY_FINISH,
        EVIDENCE_KIND_ATTRIBUTION_CONFLICT,
        EVIDENCE_KIND_BUDGET_GAP,
    }
)


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def ensure_expected_segments_for_job(
    db: AsyncSession,
    job: JobInstance,
) -> List[SegmentProjection]:
    """Ensure SegmentProjection rows exist for all frozen slots of *job*."""
    bindings = extract_frozen_segments_from_pipeline_def(job.id, job.pipeline_def)
    if not bindings:
        return []

    existing_rows = (
        await db.execute(
            select(SegmentProjection).where(SegmentProjection.job_id == job.id)
        )
    ).scalars().all()
    by_slot = {row.slot_key: row for row in existing_rows}
    out: List[SegmentProjection] = []

    for b in bindings:
        slot_key = b["slot_key"]
        proj = by_slot.get(slot_key)
        if proj is None:
            reason_codes = (
                ["uncovered_host_adb"]
                if b["coverage_status"] == COVERAGE_UNCOVERED_HOST_ADB
                else (
                    ["unresolved_slot_attribution"]
                    if b["coverage_status"] == COVERAGE_UNRESOLVED
                    else ["no_evidence_received"]
                )
            )
            proj = SegmentProjection(
                plan_run_id=job.plan_run_id,
                job_id=job.id,
                device_id=job.device_id,
                specialty=b["specialty"],
                slot_key=slot_key,
                segment_id=b["segment_id"],
                coverage_status=b["coverage_status"],
                segment_phase=PHASE_EXPECTED,
                business_status=None,
                verdict=VERDICT_INSUFFICIENT_EVIDENCE,
                proven_count=None,
                unit=b["unit"],
                planned_count=b["planned_count"],
                reason_codes=reason_codes,
                rule_version=SEGMENT_EVIDENCE_RULE_VERSION,
                material_count=0,
                material_bytes=0,
                budget_exceeded=False,
                summary_json={},
                last_observation_seq=0,
            )
            db.add(proj)
            await db.flush()
            by_slot[slot_key] = proj
        out.append(proj)
    return out


async def get_segment_watermarks_for_job(
    db: AsyncSession,
    job_id: int,
) -> Dict[str, int]:
    """Return ``{slot_key: next_observation_seq}`` for recovery watermark sync."""
    rows = (
        await db.execute(
            select(
                SegmentProjection.slot_key,
                SegmentProjection.last_observation_seq,
            ).where(SegmentProjection.job_id == job_id)
        )
    ).all()
    return {r.slot_key: int(r.last_observation_seq or 0) + 1 for r in rows}


async def _recompute_projection(
    db: AsyncSession,
    proj: SegmentProjection,
) -> None:
    mats = (
        await db.execute(
            select(SegmentEvidenceMaterial)
            .where(SegmentEvidenceMaterial.segment_projection_id == proj.id)
            .order_by(SegmentEvidenceMaterial.observation_seq.asc(), SegmentEvidenceMaterial.id.asc())
        )
    ).scalars().all()

    mat_dicts = [
        {
            "trace_event_id": m.trace_event_id,
            "observation_seq": m.observation_seq,
            "evidence_kind": m.evidence_kind,
            "material_json": m.material_json,
            "is_conflict": m.is_conflict,
            "conflict_reason": m.conflict_reason,
            "original_uri": m.original_uri,
            "original_state": m.original_state,
        }
        for m in mats
    ]
    evaluated = evaluate_segment_projection(
        specialty=proj.specialty,
        coverage_status=proj.coverage_status,
        unit=proj.unit,
        planned_count=proj.planned_count,
        materials=mat_dicts,
        budget_exceeded=bool(proj.budget_exceeded),
    )
    proj.segment_phase = evaluated["segment_phase"]
    proj.business_status = evaluated["business_status"]
    proj.verdict = evaluated["verdict"]
    proj.proven_count = evaluated["proven_count"]
    proj.reason_codes = evaluated["reason_codes"]
    proj.rule_version = evaluated["rule_version"]
    proj.material_count = len(mats)
    proj.material_bytes = sum(int(m.material_bytes or 0) for m in mats)
    proj.last_observation_seq = max(
        [int(proj.last_observation_seq or 0), *(int(m.observation_seq or 0) for m in mats)]
    )

    refs = [
        {
            "trace_event_id": m.trace_event_id,
            "observation_seq": m.observation_seq,
            "evidence_kind": m.evidence_kind,
            "original_uri": m.original_uri,
            "original_state": m.original_state,
            "is_conflict": bool(m.is_conflict),
        }
        for m in mats[-32:]
    ]
    proj.summary_json = cap_projection_summary(
        {
            "verdict": proj.verdict,
            "proven_count": proj.proven_count,
            "unit": proj.unit,
            "reason_codes": proj.reason_codes,
            "evidence_refs": refs,
        }
    )


async def ingest_segment_evidence_from_traces(
    db: AsyncSession,
    traces: Sequence[Mapping[str, Any]],
    *,
    admission_source: str = "step_trace_batch",
) -> Dict[str, int]:
    """Ingest D1 segment evidence envelopes carried in StepTrace metadata."""
    inserted_materials = 0
    conflicts_recorded = 0
    touched_projections: Dict[int, SegmentProjection] = {}
    jobs_cache: Dict[int, Optional[JobInstance]] = {}
    bindings_cache: Dict[int, Dict[str, Dict[str, Any]]] = {}

    now = datetime.now(timezone.utc)

    for trace in traces:
        meta = trace.get("metadata")
        if not isinstance(meta, Mapping) or "segment_evidence" not in meta:
            continue
        env = meta.get("segment_evidence")
        valid, _err = validate_segment_evidence_envelope(env)
        if not valid or not isinstance(env, Mapping):
            continue

        job_id = int(env["job_id"])
        if job_id not in jobs_cache:
            job = await db.get(JobInstance, job_id)
            jobs_cache[job_id] = job
            if job is not None:
                await ensure_expected_segments_for_job(db, job)
                bindings_cache[job_id] = {
                    b["slot_key"]: b
                    for b in extract_frozen_segments_from_pipeline_def(job.id, job.pipeline_def)
                }
            else:
                bindings_cache[job_id] = {}

        job = jobs_cache[job_id]
        if job is None:
            continue

        slot_key = str(env["slot_key"])
        segment_id = str(env["segment_id"])
        frozen = bindings_cache[job_id].get(slot_key)

        proj = (
            await db.execute(
                select(SegmentProjection).where(
                    SegmentProjection.job_id == job_id,
                    SegmentProjection.slot_key == slot_key,
                )
            )
        ).scalar_one_or_none()

        binding_mismatch = frozen is None or frozen["segment_id"] != segment_id
        if proj is None:
            proj = SegmentProjection(
                plan_run_id=job.plan_run_id,
                job_id=job.id,
                device_id=job.device_id,
                specialty=frozen["specialty"] if frozen else "unknown",
                slot_key=slot_key,
                segment_id=frozen["segment_id"] if frozen else segment_id,
                coverage_status=COVERAGE_UNRESOLVED if binding_mismatch else COVERAGE_COVERED,
                segment_phase=PHASE_EXPECTED,
                verdict=VERDICT_INSUFFICIENT_EVIDENCE,
                unit=frozen["unit"] if frozen else None,
                planned_count=frozen["planned_count"] if frozen else None,
                reason_codes=["segment_binding_mismatch"] if binding_mismatch else [],
                rule_version=SEGMENT_EVIDENCE_RULE_VERSION,
            )
            db.add(proj)
            await db.flush()

        trace_event_id = str(env["trace_event_id"])
        digest = compute_observation_digest(env)

        existing_for_key = (
            await db.execute(
                select(SegmentEvidenceMaterial.content_digest).where(
                    SegmentEvidenceMaterial.job_id == job_id,
                    SegmentEvidenceMaterial.slot_key == slot_key,
                    SegmentEvidenceMaterial.trace_event_id == trace_event_id,
                )
            )
        ).scalars().all()

        if digest in existing_for_key:
            # Idempotent retry
            continue

        is_conflict = len(existing_for_key) > 0 or binding_mismatch
        conflict_reason = (
            "segment_binding_mismatch"
            if binding_mismatch
            else ("trace_key_content_conflict" if len(existing_for_key) > 0 else None)
        )
        if is_conflict:
            conflicts_recorded += 1

        kind = str(env["evidence_kind"])
        ev_body = env.get("evidence") if isinstance(env.get("evidence"), Mapping) else {}
        is_pure_progress = (
            kind == EVIDENCE_KIND_PATROL_OBSERVATION
            and bool(ev_body.get("is_pure_progress"))
            and not is_conflict
        )
        if is_pure_progress and proj.last_progress_ts is not None:
            elapsed = (now - proj.last_progress_ts).total_seconds()
            if elapsed < PROGRESS_MERGE_WINDOW_SECONDS:
                continue

        current_count = int(proj.material_count or 0)
        is_critical = is_conflict or kind in _CRITICAL_KINDS

        if not is_critical and current_count >= NORMAL_MATERIAL_CAP:
            # Emit one budget_gap material if not yet exceeded, then stop accepting normal materials
            if not proj.budget_exceeded and current_count < MAX_MATERIALS_PER_SEGMENT:
                gap_env = {
                    "schema_version": env.get("schema_version", 1),
                    "job_id": job_id,
                    "slot_key": slot_key,
                    "segment_id": proj.segment_id,
                    "trace_event_id": f"{trace_event_id}:budget_gap",
                    "observation_seq": int(env["observation_seq"]),
                    "stage": str(env["stage"]),
                    "step_id": str(env["step_id"]),
                    "event_type": "BUDGET_GAP",
                    "evidence_kind": EVIDENCE_KIND_BUDGET_GAP,
                    "reason_code": "material_budget_exceeded",
                }
                gap_rec, gap_bytes, _ = encode_standardized_material(gap_env)
                await _insert_material_row(
                    db,
                    proj=proj,
                    env=gap_env,
                    stored_record=gap_rec,
                    material_bytes=len(gap_bytes),
                    content_digest=compute_observation_digest(
                        {**gap_env, "source_ref": {}, "evidence": {"reason_code": "material_budget_exceeded"}}
                    ),
                    fencing_token=trace.get("fencing_token"),
                    admission_source=admission_source,
                    received_at=now,
                    is_conflict=False,
                    conflict_reason=None,
                )
                inserted_materials += 1
                proj.material_count = current_count + 1
            proj.budget_exceeded = True
            touched_projections[proj.id] = proj
            continue

        if current_count >= MAX_MATERIALS_PER_SEGMENT:
            proj.budget_exceeded = True
            touched_projections[proj.id] = proj
            continue

        stored_rec, encoded_bytes, is_oversized = encode_standardized_material(
            env,
            internal_ref=(
                env.get("source_ref", {}).get("internal_ref")
                if isinstance(env.get("source_ref"), Mapping)
                else None
            ),
        )
        src_ref = env.get("source_ref") if isinstance(env.get("source_ref"), Mapping) else {}
        orig_uri = src_ref.get("uri") if isinstance(src_ref.get("uri"), str) else None
        if orig_uri and len(orig_uri) > 512:
            orig_uri = None

        inserted = await _insert_material_row(
            db,
            proj=proj,
            env=env,
            stored_record=stored_rec,
            material_bytes=len(encoded_bytes),
            content_digest=digest,
            fencing_token=trace.get("fencing_token"),
            admission_source=admission_source,
            received_at=now,
            original_uri=orig_uri,
            original_state=str(src_ref.get("original_state") or ORIGINAL_UNCHECKED),
            is_conflict=is_conflict,
            conflict_reason=conflict_reason,
        )
        if inserted:
            inserted_materials += 1
            proj.material_count = current_count + 1
            if is_pure_progress:
                proj.last_progress_ts = now
            if is_oversized:
                proj.reason_codes = list({*(proj.reason_codes or []), "material_size_exceeded"})
            touched_projections[proj.id] = proj

    for proj in touched_projections.values():
        await _recompute_projection(db, proj)

    return {
        "inserted_materials": inserted_materials,
        "conflicts_recorded": conflicts_recorded,
    }


async def _insert_material_row(
    db: AsyncSession,
    *,
    proj: SegmentProjection,
    env: Mapping[str, Any],
    stored_record: Mapping[str, Any],
    material_bytes: int,
    content_digest: str,
    fencing_token: Optional[str],
    admission_source: str,
    received_at: datetime,
    original_uri: Optional[str] = None,
    original_state: str = ORIGINAL_UNCHECKED,
    is_conflict: bool = False,
    conflict_reason: Optional[str] = None,
) -> bool:
    stmt = (
        pg_insert(SegmentEvidenceMaterial)
        .values(
            plan_run_id=proj.plan_run_id,
            job_id=proj.job_id,
            segment_projection_id=proj.id,
            segment_id=proj.segment_id,
            slot_key=proj.slot_key,
            trace_event_id=str(env["trace_event_id"]),
            observation_seq=int(env["observation_seq"]),
            stage=str(env["stage"]),
            step_id=str(env["step_id"]),
            event_type=str(env["event_type"]),
            evidence_kind=str(stored_record.get("evidence_kind") or env["evidence_kind"]),
            content_digest=content_digest,
            fencing_token=str(fencing_token)[:128] if fencing_token else None,
            admission_source=admission_source,
            observed_at=_parse_iso_dt(env.get("observed_at")),
            received_at=received_at,
            original_uri=original_uri,
            original_state=original_state,
            material_bytes=int(material_bytes),
            material_json=dict(stored_record),
            is_conflict=is_conflict,
            conflict_reason=conflict_reason,
        )
        .on_conflict_do_nothing(constraint="uq_segment_material_dedup")
    )
    res = await db.execute(stmt)
    return (res.rowcount or 0) > 0


async def build_plan_run_segment_evidence_shadow(
    db: AsyncSession,
    plan_run_id: int,
    *,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """Shadow read interface (D4): aggregate all segments before pagination."""
    plan_run = await db.get(PlanRun, plan_run_id)
    if plan_run is None:
        raise NotFound("plan_run not found")

    jobs = (
        await db.execute(
            select(JobInstance)
            .where(JobInstance.plan_run_id == plan_run_id)
            .order_by(JobInstance.id.asc())
        )
    ).scalars().all()

    existing_projs = (
        await db.execute(
            select(SegmentProjection).where(SegmentProjection.plan_run_id == plan_run_id)
        )
    ).scalars().all()
    proj_by_key = {(p.job_id, p.slot_key): p for p in existing_projs}

    proj_ids = [p.id for p in existing_projs]
    materials_by_proj: Dict[int, List[SegmentEvidenceMaterial]] = {}
    if proj_ids:
        mats = (
            await db.execute(
                select(SegmentEvidenceMaterial)
                .where(SegmentEvidenceMaterial.segment_projection_id.in_(proj_ids))
                .order_by(
                    SegmentEvidenceMaterial.observation_seq.asc(),
                    SegmentEvidenceMaterial.id.asc(),
                )
            )
        ).scalars().all()
        for m in mats:
            materials_by_proj.setdefault(m.segment_projection_id, []).append(m)

    all_segments: List[Dict[str, Any]] = []
    uncovered_jobs: List[Dict[str, Any]] = []

    for job in jobs:
        if not is_enumerable_pipeline_def(job.pipeline_def):
            uncovered_jobs.append(
                {
                    "job_id": job.id,
                    "device_id": job.device_id,
                    "job_status": job.status,
                    "reason": "non_enumerable_legacy_pipeline",
                }
            )
            continue

        bindings = extract_frozen_segments_from_pipeline_def(job.id, job.pipeline_def)
        for b in bindings:
            proj = proj_by_key.get((job.id, b["slot_key"]))
            if proj is not None:
                mats = materials_by_proj.get(proj.id, [])
                evidence_refs = [
                    {
                        "trace_event_id": m.trace_event_id,
                        "observation_seq": m.observation_seq,
                        "evidence_kind": m.evidence_kind,
                        "original_uri": m.original_uri,
                        "original_state": m.original_state,
                        "is_conflict": bool(m.is_conflict),
                        "material_bytes": m.material_bytes,
                    }
                    for m in mats
                ]
                seg_item = {
                    "plan_run_id": plan_run_id,
                    "job_id": job.id,
                    "device_id": job.device_id,
                    "specialty": proj.specialty,
                    "slot_key": proj.slot_key,
                    "segment_id": proj.segment_id,
                    "coverage_status": proj.coverage_status,
                    "job_status": job.status,
                    "segment_phase": proj.segment_phase,
                    "business_status": proj.business_status,
                    "verdict": proj.verdict,
                    "proven_count": proj.proven_count,
                    "unit": proj.unit,
                    "planned_count": proj.planned_count,
                    "reason_codes": list(proj.reason_codes or []),
                    "rule_version": proj.rule_version,
                    "budget_exceeded": bool(proj.budget_exceeded),
                    "material_count": int(proj.material_count or 0),
                    "material_bytes": int(proj.material_bytes or 0),
                    "evidence_refs": evidence_refs,
                }
            else:
                reason = (
                    ["uncovered_host_adb"]
                    if b["coverage_status"] == COVERAGE_UNCOVERED_HOST_ADB
                    else ["no_evidence_received"]
                )
                seg_item = {
                    "plan_run_id": plan_run_id,
                    "job_id": job.id,
                    "device_id": job.device_id,
                    "specialty": b["specialty"],
                    "slot_key": b["slot_key"],
                    "segment_id": b["segment_id"],
                    "coverage_status": b["coverage_status"],
                    "job_status": job.status,
                    "segment_phase": PHASE_EXPECTED,
                    "business_status": None,
                    "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
                    "proven_count": None,
                    "unit": b["unit"],
                    "planned_count": b["planned_count"],
                    "reason_codes": reason,
                    "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
                    "budget_exceeded": False,
                    "material_count": 0,
                    "material_bytes": 0,
                    "evidence_refs": [],
                }
            all_segments.append(seg_item)

    # Full-run aggregation BEFORE pagination (D4)
    verdict_counts: Dict[str, int] = {
        "proven_positive": 0,
        "proven_zero": 0,
        "insufficient_evidence": 0,
    }
    totals_by_specialty_unit: Dict[str, Dict[str, Any]] = {}
    uncovered_host_adb_count = 0

    for seg in all_segments:
        v = seg["verdict"]
        verdict_counts[v] = verdict_counts.get(v, 0) + 1
        if seg["coverage_status"] == COVERAGE_UNCOVERED_HOST_ADB:
            uncovered_host_adb_count += 1
        spec = seg["specialty"]
        unit = seg["unit"]
        if unit:
            bucket = totals_by_specialty_unit.setdefault(
                spec,
                {"specialty": spec, "unit": unit, "proven_total": 0, "segment_count": 0},
            )
            bucket["segment_count"] += 1
            if isinstance(seg["proven_count"], int):
                bucket["proven_total"] += seg["proven_count"]

    page = all_segments[offset : offset + limit] if limit > 0 else all_segments[offset:]

    return {
        "plan_run_id": plan_run_id,
        "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        "summary": {
            "total_segments": len(all_segments),
            "verdict_counts": verdict_counts,
            "uncovered_host_adb_count": uncovered_host_adb_count,
            "uncovered_job_count": len(uncovered_jobs),
            "totals_by_specialty_unit": totals_by_specialty_unit,
        },
        "pagination": {
            "limit": limit,
            "offset": offset,
            "total": len(all_segments),
        },
        "segments": page,
        "uncovered_jobs": uncovered_jobs,
    }
