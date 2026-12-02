"""B14 D1-D4 shared contracts for specialty segment identity, evidence, and projection.

Contract purity (ADR-0054 D1/D2):
- Stdlib-only; zero ``backend.*`` imports, zero I/O at import time.
- Shared between Agent (relative import ``from .contracts.segment_evidence import ...``)
  and control plane (``from backend.agent.contracts.segment_evidence import ...``).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SEGMENT_EVIDENCE_SCHEMA_VERSION = 1
SEGMENT_EVIDENCE_RULE_VERSION = "b14-u1-v1"

SPECIALTY_POWERCYCLE = "power-cycle"
SPECIALTY_AGING_DDR = "aging-ddr"

COVERAGE_COVERED = "covered"
COVERAGE_UNCOVERED_HOST_ADB = "uncovered_host_adb"
COVERAGE_UNCOVERED_LEGACY = "uncovered_legacy"
COVERAGE_UNRESOLVED = "unresolved"

EVIDENCE_KIND_SEGMENT_PREPARED = "segment_prepared"
EVIDENCE_KIND_ACTION_INTENT = "action_intent"
EVIDENCE_KIND_ACTION_CONFIRMED = "action_confirmed"
EVIDENCE_KIND_PATROL_OBSERVATION = "patrol_observation"
EVIDENCE_KIND_SPECIALTY_FINISH = "specialty_finish"
EVIDENCE_KIND_ATTRIBUTION_CONFLICT = "attribution_conflict"
EVIDENCE_KIND_BUDGET_GAP = "budget_gap"

PHASE_EXPECTED = "expected"
PHASE_BOUND = "bound"
PHASE_FINISHED = "finished"
PHASE_UNKNOWN = "unknown"

VERDICT_PROVEN_POSITIVE = "proven_positive"
VERDICT_PROVEN_ZERO = "proven_zero"
VERDICT_INSUFFICIENT_EVIDENCE = "insufficient_evidence"

ORIGINAL_READABLE = "readable"
ORIGINAL_MISSING = "missing"
ORIGINAL_UNREACHABLE = "unreachable"
ORIGINAL_UNCHECKED = "unchecked"

UNIT_CYCLES = "cycles"
UNIT_MODULES = "modules"

# #4263 §5 capacity & evidence-loss bounds
MAX_MATERIAL_RECORD_BYTES = 4096
MAX_MATERIALS_PER_SEGMENT = 1024
RESERVED_TAIL_SLOTS = 16
NORMAL_MATERIAL_CAP = MAX_MATERIALS_PER_SEGMENT - RESERVED_TAIL_SLOTS
MAX_PROJECTION_SUMMARY_BYTES = 4096
PROGRESS_MERGE_WINDOW_SECONDS = 3600

# Setup action -> (specialty, coverage_status, unit, planned_param_key)
_SETUP_ACTION_SPECS: Dict[str, Tuple[str, str, str, str]] = {
    "script:powercycle_setup": (
        SPECIALTY_POWERCYCLE,
        COVERAGE_COVERED,
        UNIT_CYCLES,
        "test_times",
    ),
    "script:aging_ddr_setup": (
        SPECIALTY_AGING_DDR,
        COVERAGE_COVERED,
        UNIT_MODULES,
        "aging_module_pass_count",
    ),
    "script:powercycle_adb_setup": (
        SPECIALTY_POWERCYCLE,
        COVERAGE_UNCOVERED_HOST_ADB,
        UNIT_CYCLES,
        "test_times",
    ),
}

_FINISH_ACTION_SPECIALTY: Dict[str, str] = {
    "script:powercycle_finish": SPECIALTY_POWERCYCLE,
    "script:aging_ddr_finish": SPECIALTY_AGING_DDR,
    "script:powercycle_adb_finish": SPECIALTY_POWERCYCLE,
}


def canonical_json_bytes(obj: Any) -> bytes:
    """Encode *obj* as compact deterministic UTF-8 JSON bytes."""
    return json.dumps(
        obj,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode("utf-8")


def derive_segment_id(job_id: int, slot_key: str) -> str:
    """Derive a stable segment_id for *(job_id, slot_key)*."""
    raw = json.dumps([int(job_id), str(slot_key)], separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"seg_{digest}"


def derive_trace_event_id(
    job_id: int,
    segment_id: str,
    stage: str,
    step_id: str,
    event_type: str,
    observation_seq: int,
) -> str:
    """Unambiguous trace_event_id derived from segment observation identity (D1)."""
    raw = json.dumps(
        [
            int(job_id),
            str(segment_id),
            str(stage),
            str(step_id),
            str(event_type),
            int(observation_seq),
        ],
        separators=(",", ":"),
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]
    return f"segtrace:{digest}"


def is_enumerable_pipeline_def(pipeline_def: Any) -> bool:
    """Return True if *pipeline_def* uses the frozen lifecycle structure."""
    if not isinstance(pipeline_def, Mapping):
        return False
    lifecycle = pipeline_def.get("lifecycle")
    if not isinstance(lifecycle, Mapping):
        return False
    return isinstance(lifecycle.get("init"), list)


def _positive_int_or_none(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and val > 0:
        return val
    if isinstance(val, str) and val.isdigit():
        parsed = int(val)
        return parsed if parsed > 0 else None
    return None


def extract_frozen_segments_from_pipeline_def(
    job_id: int,
    pipeline_def: Any,
) -> List[Dict[str, Any]]:
    """Extract deterministic frozen segment bindings from *pipeline_def*.

    Each specialty setup step in ``lifecycle.init`` defines one static slot.
    Slot key prefers explicit ``slot_key``, then ``step_key``, then ``step_id``.
    Duplicate slot keys within the same job are flagged ``unresolved`` rather
    than silently merged.
    """
    if not is_enumerable_pipeline_def(pipeline_def):
        return []

    lifecycle = pipeline_def["lifecycle"]
    init_steps = lifecycle.get("init") or []
    seen_slots: Dict[str, int] = {}
    segments: List[Dict[str, Any]] = []

    for step in init_steps:
        if not isinstance(step, Mapping):
            continue
        action = str(step.get("action") or "").strip()
        spec = _SETUP_ACTION_SPECS.get(action)
        if spec is None:
            continue
        specialty, coverage_status, unit, planned_key = spec
        slot_key = str(
            step.get("slot_key")
            or step.get("step_key")
            or step.get("step_id")
            or ""
        ).strip()
        if not slot_key:
            continue

        seen_slots[slot_key] = seen_slots.get(slot_key, 0) + 1
        effective_coverage = coverage_status
        if seen_slots[slot_key] > 1:
            effective_coverage = COVERAGE_UNRESOLVED

        params = step.get("params") if isinstance(step.get("params"), Mapping) else {}
        planned_count = _positive_int_or_none(params.get(planned_key))
        segment_id = derive_segment_id(job_id, slot_key)

        segments.append(
            {
                "job_id": int(job_id),
                "slot_key": slot_key,
                "segment_id": segment_id,
                "specialty": specialty,
                "coverage_status": effective_coverage,
                "unit": unit,
                "planned_count": planned_count,
                "setup_step_id": str(step.get("step_id") or slot_key),
                "setup_action": action,
            }
        )

    return segments


def compute_observation_digest(envelope: Mapping[str, Any]) -> str:
    """Compute canonical digest of semantic observation fields (D1).

    Transport fields (``fencing_token``, ``sent_at``, ``received_at``) are
    excluded so retries with rotated tokens or timestamps compare identically.
    """
    semantic = {
        "schema_version": envelope.get("schema_version", SEGMENT_EVIDENCE_SCHEMA_VERSION),
        "job_id": int(envelope["job_id"]),
        "slot_key": str(envelope["slot_key"]),
        "segment_id": str(envelope["segment_id"]),
        "stage": str(envelope["stage"]),
        "step_id": str(envelope["step_id"]),
        "event_type": str(envelope["event_type"]),
        "observation_seq": int(envelope["observation_seq"]),
        "evidence_kind": str(envelope["evidence_kind"]),
        "source_ref": envelope.get("source_ref") or {},
        "evidence": envelope.get("evidence") or {},
    }
    return hashlib.sha256(canonical_json_bytes(semantic)).hexdigest()


def build_segment_evidence_envelope(
    *,
    job_id: int,
    slot_key: str,
    segment_id: str,
    observation_seq: int,
    stage: str,
    step_id: str,
    event_type: str,
    evidence_kind: str,
    source_ref: Mapping[str, Any],
    evidence: Mapping[str, Any],
    observed_at: Optional[str] = None,
    device_observed_at: Optional[str] = None,
    trace_event_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a D1-compliant segment evidence envelope."""
    seq = int(observation_seq)
    tid = trace_event_id or derive_trace_event_id(
        job_id=job_id,
        segment_id=segment_id,
        stage=stage,
        step_id=step_id,
        event_type=event_type,
        observation_seq=seq,
    )
    ts = observed_at or datetime.now(timezone.utc).isoformat()
    env: Dict[str, Any] = {
        "schema_version": SEGMENT_EVIDENCE_SCHEMA_VERSION,
        "job_id": int(job_id),
        "slot_key": str(slot_key),
        "segment_id": str(segment_id),
        "trace_event_id": tid,
        "observation_seq": seq,
        "stage": str(stage),
        "step_id": str(step_id),
        "event_type": str(event_type),
        "observed_at": ts,
        "evidence_kind": str(evidence_kind),
        "source_ref": dict(source_ref),
        "evidence": dict(evidence),
    }
    if device_observed_at is not None:
        env["device_observed_at"] = str(device_observed_at)
    return env


def validate_segment_evidence_envelope(envelope: Any) -> Tuple[bool, Optional[str]]:
    """Validate required D1 envelope fields."""
    if not isinstance(envelope, Mapping):
        return False, "envelope must be a mapping"
    required = (
        "job_id",
        "slot_key",
        "segment_id",
        "trace_event_id",
        "observation_seq",
        "stage",
        "step_id",
        "event_type",
        "evidence_kind",
    )
    for key in required:
        val = envelope.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            return False, f"missing required field: {key}"
    if not isinstance(envelope.get("observation_seq"), int) or envelope["observation_seq"] < 1:
        return False, "observation_seq must be a positive integer"
    return True, None


def encode_standardized_material(
    record: Mapping[str, Any],
    *,
    internal_ref: Optional[str] = None,
    max_bytes: int = MAX_MATERIAL_RECORD_BYTES,
) -> Tuple[Dict[str, Any], bytes, bool]:
    """Encode a standardized material record within *max_bytes* UTF-8 (§5).

    Returns ``(stored_record, encoded_bytes, is_oversized_gap)``.
    If the record exceeds *max_bytes* even after replacing ``original_uri`` with
    *internal_ref*, never silently truncate; instead return a compact
    ``budget_gap`` record preserving identity, source digest, and actual byte size.
    """
    candidate = dict(record)
    encoded = canonical_json_bytes(candidate)
    if len(encoded) <= max_bytes:
        return candidate, encoded, False

    if internal_ref:
        src = dict(candidate.get("source_ref") or {})
        if "uri" in src or "original_uri" in candidate:
            src["uri"] = internal_ref
            candidate["source_ref"] = src
            candidate["original_uri"] = internal_ref
            encoded = canonical_json_bytes(candidate)
            if len(encoded) <= max_bytes:
                return candidate, encoded, False

    gap_record: Dict[str, Any] = {
        "schema_version": SEGMENT_EVIDENCE_SCHEMA_VERSION,
        "job_id": candidate.get("job_id"),
        "slot_key": candidate.get("slot_key"),
        "segment_id": candidate.get("segment_id"),
        "trace_event_id": candidate.get("trace_event_id"),
        "observation_seq": candidate.get("observation_seq"),
        "evidence_kind": EVIDENCE_KIND_BUDGET_GAP,
        "reason_code": "material_size_exceeded",
        "actual_bytes": len(encoded),
        "max_bytes": max_bytes,
        "source_digest": hashlib.sha256(encoded).hexdigest(),
    }
    gap_bytes = canonical_json_bytes(gap_record)
    return gap_record, gap_bytes, True


def cap_projection_summary(
    summary: Mapping[str, Any],
    max_bytes: int = MAX_PROJECTION_SUMMARY_BYTES,
) -> Dict[str, Any]:
    """Ensure projection summary JSON stays within *max_bytes* UTF-8 (§5)."""
    out = dict(summary)
    if len(canonical_json_bytes(out)) <= max_bytes:
        return out
    # Trim verbose ref previews while preserving verdict, counts, and reason_codes
    refs = out.get("evidence_refs")
    if isinstance(refs, list):
        trimmed_refs = []
        for r in refs[:16]:
            if isinstance(r, Mapping):
                trimmed_refs.append(
                    {
                        "trace_event_id": r.get("trace_event_id"),
                        "evidence_kind": r.get("evidence_kind"),
                        "original_state": r.get("original_state"),
                    }
                )
        out["evidence_refs"] = trimmed_refs
        out["summary_trimmed"] = True
    while len(canonical_json_bytes(out)) > max_bytes and isinstance(out.get("evidence_refs"), list) and out["evidence_refs"]:
        out["evidence_refs"] = out["evidence_refs"][:-1]
        out["summary_trimmed"] = True
    return out


def evaluate_segment_projection(
    *,
    specialty: str,
    coverage_status: str,
    unit: Optional[str],
    planned_count: Optional[int],
    materials: Sequence[Mapping[str, Any]],
    budget_exceeded: bool = False,
) -> Dict[str, Any]:
    """Deterministically compute D2-D4 segment projection from persisted materials."""
    reason_codes: List[str] = []
    if coverage_status == COVERAGE_UNCOVERED_HOST_ADB:
        reason_codes.append("uncovered_host_adb")
        return {
            "segment_phase": PHASE_UNKNOWN,
            "business_status": None,
            "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
            "proven_count": None,
            "unit": unit,
            "planned_count": planned_count,
            "reason_codes": reason_codes,
            "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        }
    if coverage_status == COVERAGE_UNRESOLVED:
        reason_codes.append("unresolved_slot_attribution")
        return {
            "segment_phase": PHASE_UNKNOWN,
            "business_status": None,
            "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
            "proven_count": None,
            "unit": unit,
            "planned_count": planned_count,
            "reason_codes": reason_codes,
            "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        }

    if not materials:
        reason_codes.append("no_evidence_received")
        return {
            "segment_phase": PHASE_EXPECTED,
            "business_status": None,
            "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
            "proven_count": None,
            "unit": unit,
            "planned_count": planned_count,
            "reason_codes": reason_codes,
            "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        }

    has_conflict = False
    has_oversized_gap = False
    has_finish = False
    has_bound = False
    business_status: Optional[str] = None
    full_segment_zero_refuted = False

    # Deduplicated action units (D1: same action across different trace_event_ids counts once)
    powercycle_units: set[str] = set()
    ddr_session_ids: set[str] = set()
    ddr_module_units: set[str] = set()

    for mat in materials:
        if mat.get("is_conflict"):
            has_conflict = True
            cr = mat.get("conflict_reason") or "attribution_conflict"
            if cr not in reason_codes:
                reason_codes.append(cr)

        payload = mat.get("material_json") if isinstance(mat.get("material_json"), Mapping) else mat
        kind = str(payload.get("evidence_kind") or mat.get("evidence_kind") or "")
        ev = payload.get("evidence") if isinstance(payload.get("evidence"), Mapping) else {}

        if kind == EVIDENCE_KIND_ATTRIBUTION_CONFLICT:
            has_conflict = True
            rc = str(ev.get("reason_code") or payload.get("reason_code") or "attribution_conflict")
            if rc not in reason_codes:
                reason_codes.append(rc)
        elif kind == EVIDENCE_KIND_BUDGET_GAP:
            if payload.get("reason_code") == "material_size_exceeded":
                has_oversized_gap = True
                if "material_size_exceeded" not in reason_codes:
                    reason_codes.append("material_size_exceeded")
            else:
                if "material_budget_exceeded" not in reason_codes:
                    reason_codes.append("material_budget_exceeded")

        if kind in (
            EVIDENCE_KIND_SEGMENT_PREPARED,
            EVIDENCE_KIND_ACTION_INTENT,
            EVIDENCE_KIND_ACTION_CONFIRMED,
            EVIDENCE_KIND_PATROL_OBSERVATION,
        ):
            has_bound = True

        if kind == EVIDENCE_KIND_SPECIALTY_FINISH:
            has_finish = True
            has_bound = True
            bs = ev.get("business_status") or ev.get("final_status")
            if isinstance(bs, str) and bs.strip():
                business_status = bs.strip().upper()

        if ev.get("full_segment_zero_refuted") is True:
            full_segment_zero_refuted = True

        # Extract deduplicated action units for covered specialties
        if specialty == SPECIALTY_POWERCYCLE:
            for key in ("boot_transitions", "action_unit_ids", "confirmed_cycles"):
                vals = ev.get(key)
                if isinstance(vals, list):
                    for item in vals:
                        if item is not None and str(item).strip():
                            powercycle_units.add(str(item).strip())
            unit_id = ev.get("action_unit_id")
            if unit_id is not None and str(unit_id).strip() and kind in (
                EVIDENCE_KIND_ACTION_CONFIRMED,
                EVIDENCE_KIND_PATROL_OBSERVATION,
                EVIDENCE_KIND_SPECIALTY_FINISH,
            ):
                powercycle_units.add(str(unit_id).strip())
        elif specialty == SPECIALTY_AGING_DDR:
            sid = ev.get("ddr_session_id") or ev.get("session_id")
            if isinstance(sid, str) and sid.strip():
                ddr_session_ids.add(sid.strip())
            for key in ("module_passes", "action_unit_ids", "entered_modules"):
                vals = ev.get(key)
                if isinstance(vals, list):
                    for item in vals:
                        if item is not None and str(item).strip():
                            s_part = sid.strip() if isinstance(sid, str) and sid.strip() else "unknown_session"
                            ddr_module_units.add(f"{s_part}:{str(item).strip()}")
            unit_id = ev.get("action_unit_id")
            if unit_id is not None and str(unit_id).strip() and kind in (
                EVIDENCE_KIND_ACTION_CONFIRMED,
                EVIDENCE_KIND_PATROL_OBSERVATION,
                EVIDENCE_KIND_SPECIALTY_FINISH,
            ):
                s_part = sid.strip() if isinstance(sid, str) and sid.strip() else "unknown_session"
                ddr_module_units.add(f"{s_part}:{str(unit_id).strip()}")

    if specialty == SPECIALTY_AGING_DDR and len(ddr_session_ids) > 1:
        has_conflict = True
        if "session_conflict" not in reason_codes:
            reason_codes.append("session_conflict")

    if budget_exceeded and "material_budget_exceeded" not in reason_codes:
        reason_codes.append("material_budget_exceeded")

    segment_phase = (
        PHASE_FINISHED if has_finish else (PHASE_BOUND if has_bound else PHASE_UNKNOWN)
    )

    if has_conflict:
        return {
            "segment_phase": segment_phase,
            "business_status": business_status,
            "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
            "proven_count": None,
            "unit": unit,
            "planned_count": planned_count,
            "reason_codes": reason_codes,
            "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        }

    proven_units = (
        len(powercycle_units)
        if specialty == SPECIALTY_POWERCYCLE
        else len(ddr_module_units)
    )

    # Positive proven lower bound (D2/D3/§5: still valid as lower bound even if budget exceeded,
    # unless a conflict or critical oversized gap invalidates attribution).
    if proven_units > 0 and not has_oversized_gap:
        if not has_finish and "missing_finish" not in reason_codes:
            reason_codes.append("missing_finish")
        return {
            "segment_phase": segment_phase,
            "business_status": business_status,
            "verdict": VERDICT_PROVEN_POSITIVE,
            "proven_count": proven_units,
            "unit": unit,
            "planned_count": planned_count,
            "reason_codes": reason_codes,
            "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        }

    # Proven zero requires full-segment refutation AND intact coverage (no budget/oversized gap).
    if full_segment_zero_refuted and not budget_exceeded and not has_oversized_gap:
        return {
            "segment_phase": segment_phase,
            "business_status": business_status,
            "verdict": VERDICT_PROVEN_ZERO,
            "proven_count": 0,
            "unit": unit,
            "planned_count": planned_count,
            "reason_codes": reason_codes,
            "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
        }

    if full_segment_zero_refuted and (budget_exceeded or has_oversized_gap):
        if "coverage_gap_downgraded_zero" not in reason_codes:
            reason_codes.append("coverage_gap_downgraded_zero")

    if not has_finish and "missing_finish" not in reason_codes:
        reason_codes.append("missing_finish")
    if proven_units == 0 and "no_proven_action" not in reason_codes:
        reason_codes.append("no_proven_action")

    return {
        "segment_phase": segment_phase,
        "business_status": business_status,
        "verdict": VERDICT_INSUFFICIENT_EVIDENCE,
        "proven_count": None,
        "unit": unit,
        "planned_count": planned_count,
        "reason_codes": reason_codes,
        "rule_version": SEGMENT_EVIDENCE_RULE_VERSION,
    }
