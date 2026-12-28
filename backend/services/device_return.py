"""Device-return debt control plane — ADR-0061 D5 / #3723 §3.4 U3.

Unified entry for every JOB-lease release path listed in #3723 §1.2.
Within one device row lock the service:

1. Maps job ``disarm_results`` into per-family return_state + open debt rows;
2. Converts the JOB lease into a MAINTENANCE debt lease (or releases it) so
   the device always has exactly one ACTIVE lease while open debts exist;
3. Advances ``lease_generation`` on conversion so the old fencing token dies.

Debt leases do **not** auto-expire: protection is ``lease_type=MAINTENANCE`` +
``reason=归还欠账`` (reconciler / emergency release already refuse non-JOB).
``expires_at`` is a schema filler only — never the release decision.
``host_id`` is the device's real host, never a fictional platform host.
"""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
from sqlalchemy.orm.attributes import flag_modified
from backend.models.host import Host
from backend.models.plan_run import PlanRun
from backend.core.audit import expand_resource_type_filter
from backend.models.audit import AuditLog
from backend.services.audit_writer import record_audit, record_audit_async
from backend.core.job_timeout_config import HOST_HEARTBEAT_TIMEOUT_SECONDS, running_heartbeat_timeout_seconds, abort_reap_clock
from backend.agent.contracts.device_return import (
    freeze_disarm_guard, receive_disarm_evidence, select_disarm_steps,
    probe_result_policy, step_version_of, PLATFORM_INTERRUPTED_EXIT_CODES,
)
from backend.agent.contracts.finishing_guard import (
    FINISHING_KIND_TEARDOWN_DISARM,
    as_teardown_disarm_wire,
    coerce_job_finishing_guard,
    effective_abort_force,
    finishing_guard_deadline,
    finishing_kind_of,
    is_clock_regressed,
    mark_clock_regressed,
)

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from backend.agent.contracts.device_return import (
    AGGREGATE_MODE_EVENT_SCOPED,
    AGGREGATE_MODE_STANDING,
    AUTO_DISCHARGE_AGENT_DISARM_SCRIPT,
    DEBT_CLOSE_DISCHARGED,
    DEBT_CLOSE_OVERRIDDEN,
    DEBT_STATE_CLOSED,
    DEBT_STATE_OPEN,
    DISARM_RESULT_CONFIRMED,
    DISARM_RESULT_EXECUTED_UNVERIFIED,
    DISARM_RESULT_FAILED,
    DISARM_RESULT_INCOMPLETE,
    DISARM_RESULT_NOT_EXECUTED,
    DISARM_RESULT_READBACK_FAILED,
    DISCHARGE_CAPABILITY_AUTO_DISCHARGE,
    FAMILY_RETURN_DEBT,
    FAMILY_RETURN_RETURNED,
    FAMILY_RETURN_UNVERIFIED,
    FAMILY_STEPS,
    FLASH_INTEGRITY_FAMILY,
    OBLIGATION_FAMILIES,
    ONBOARDED,
    OVERRIDE_PRECHECK_CONFIRM_NO_RESIDUAL_FLASH_PROCESS,
    RETURN_SOURCE_DISCHARGE,
    RETURN_SOURCE_INIT_CHECK,
    RETURN_SOURCE_JOB,
    RETURN_SOURCE_OVERRIDE,
    RETURN_SOURCE_STOCK,
    classify_debt_discharge_capability,
    family_for_footprint_script,
    family_for_teardown_script,
    is_split_disarm_step_for_family,
    probe_entry_response,
    script_name_from_step,
)
from backend.core.metrics import (
    clear_stale_device_return_debt_stalled,
    set_device_return_debt_oldest_seconds,
    set_device_return_debt_open,
    set_device_return_debt_stalled,
)
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import LeaseStatus, LeaseType
from backend.models.host import Device
from backend.models.job import JobInstance, StepTrace
from backend.services.disarm_derive import derive_disarm_results_from_traces
from backend.services.network_return import (
    close_usbnet_session_on_late_confirmed_async,
    close_usbnet_session_on_late_confirmed_sync,
    close_usbnet_sessions_on_discharge_sync,
    close_usbnet_sessions_on_override_sync,
    enrich_open_debts_with_usbnet_sessions_sync,
    job_usbnet_footprint_decision_async,
    job_usbnet_footprint_decision_sync,
    settle_job_network_session_async,
    settle_job_network_session_sync,
)

logger = logging.getLogger(__name__)

# D5.2: MAINTENANCE debt lease markers (machine-stable).
DEBT_LEASE_REASON = "归还欠账"
DEBT_LEASE_HOLDER = "platform"
DEBT_LEASE_AGENT_INSTANCE_ID = "platform"
# Decodable in every session timezone from UTC-12 to UTC+14. Schema filler only:
# debt-lease identification and release decisions never read this field.
_DEBT_LEASE_EXPIRES_AT = datetime(9999, 1, 1, tzinfo=timezone.utc)

_SOURCE_KIND_JOB = "job"
_SOURCE_KIND_STOCK = "stock"

_DEBT_CAUSES = frozenset({
    DISARM_RESULT_FAILED,
    DISARM_RESULT_READBACK_FAILED,
    DISARM_RESULT_NOT_EXECUTED,
    DISARM_RESULT_INCOMPLETE,
})


@dataclass(frozen=True)
class LeaseOutcome:
    """Result of handling a JOB lease at a terminal / release point."""

    released: bool
    converted_to_debt: bool
    open_debt_count: int
    fencing_token: Optional[str] = None


def is_debt_lease(lease: DeviceLease | None) -> bool:
    """True when the ACTIVE lease is the platform return-debt carrier."""
    if lease is None:
        return False
    return (
        lease.lease_type == LeaseType.MAINTENANCE.value
        and lease.reason == DEBT_LEASE_REASON
        and lease.holder == DEBT_LEASE_HOLDER
    )


def map_disarm_result_to_family_state(
    result: str,
    *,
    onboarded: bool,
) -> str:
    """D1.3: map one disarm result to family return state."""
    if result == DISARM_RESULT_CONFIRMED:
        return FAMILY_RETURN_RETURNED
    if result == DISARM_RESULT_EXECUTED_UNVERIFIED:
        return FAMILY_RETURN_UNVERIFIED
    if result == DISARM_RESULT_FAILED:
        # D8.4: non-onboarded failed → unverified (transition posture).
        return FAMILY_RETURN_DEBT if onboarded else FAMILY_RETURN_UNVERIFIED
    if result == DISARM_RESULT_READBACK_FAILED:
        return FAMILY_RETURN_DEBT
    if result in (DISARM_RESULT_NOT_EXECUTED, DISARM_RESULT_INCOMPLETE):
        return FAMILY_RETURN_DEBT
    # Unknown machine value: conservative debt.
    return FAMILY_RETURN_DEBT


def device_aggregate_return_state(return_state: Mapping[str, Any] | None) -> str:
    """D1.4: debt > unverified > returned (event-scoped families count only when present)."""
    if not return_state:
        return FAMILY_RETURN_UNVERIFIED
    states: list[str] = []
    for family, spec in OBLIGATION_FAMILIES.items():
        entry = return_state.get(family)
        if spec.get("aggregate_mode") == AGGREGATE_MODE_EVENT_SCOPED:
            if not isinstance(entry, Mapping):
                continue
            states.append(str(entry.get("state") or FAMILY_RETURN_UNVERIFIED))
            continue
        if not isinstance(entry, Mapping):
            states.append(FAMILY_RETURN_UNVERIFIED)
            continue
        states.append(str(entry.get("state") or FAMILY_RETURN_UNVERIFIED))
    if FAMILY_RETURN_DEBT in states:
        return FAMILY_RETURN_DEBT
    if FAMILY_RETURN_UNVERIFIED in states:
        return FAMILY_RETURN_UNVERIFIED
    if states and all(s == FAMILY_RETURN_RETURNED for s in states):
        return FAMILY_RETURN_RETURNED
    return FAMILY_RETURN_UNVERIFIED


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _family_onboarded(family: str) -> bool:
    return family in ONBOARDED


_V2_FLASH_STAGE_ENUM = 1
_V2_POST_5A_STAGE_ENUM = 7
_V2_FLASH_STAGE_NAMES = frozenset({"WORKFLOW_STAGE_FLASH", "FLASH"})
_V2_POST_5A_STAGE_NAMES = frozenset({"WORKFLOW_STAGE_POST_5A_DISARM", "POST_5A_DISARM"})


def _is_v2_pipeline_def(pipeline_def: Any) -> bool:
    if not isinstance(pipeline_def, Mapping):
        return False
    version = pipeline_def.get("workflow_version")
    return not isinstance(version, bool) and version == 2


def _v2_enabled_steps(pipeline_def: Any) -> list[Mapping[str, Any]]:
    if not _is_v2_pipeline_def(pipeline_def):
        return []
    raw_steps = pipeline_def.get("v2_steps")
    if not isinstance(raw_steps, list):
        return []
    return [
        step
        for step in raw_steps
        if isinstance(step, Mapping) and step.get("enabled") is not False
    ]


def _v2_stage_matches(step: Mapping[str, Any], enum_value: int, names: frozenset[str]) -> bool:
    raw = step.get("stage")
    if raw is None:
        raw = step.get("v2_stage")
    if raw is None:
        raw = step.get("workflow_stage")
    if isinstance(raw, bool):
        return False
    if isinstance(raw, int):
        return raw == enum_value
    if isinstance(raw, str):
        return raw.strip().upper() in names
    return False


def _v2_normalize_kind(raw: Any) -> str:
    if isinstance(raw, bool) or raw is None:
        return ""
    if isinstance(raw, int):
        if raw == 1:
            return "builtin"
        if raw == 2:
            return "script"
        return ""
    if isinstance(raw, str):
        token = raw.strip().upper()
        if token in ("ACTION_KIND_BUILTIN", "BUILTIN"):
            return "builtin"
        if token in ("ACTION_KIND_SCRIPT", "SCRIPT"):
            return "script"
    return ""


def _v2_parse_action_string(raw: Any) -> tuple[str, str, str]:
    if not isinstance(raw, str):
        return "", "", ""
    text = raw.strip()
    if not text:
        return "", "", ""
    kind = ""
    prefix, sep, rest = text.partition(":")
    if sep:
        prefix_norm = prefix.strip().lower()
        if prefix_norm in ("builtin", "script"):
            kind = prefix_norm
            text = rest.strip()
    name = text
    version = ""
    if "@" in text:
        base, _, at_version = text.partition("@")
        name = base.strip()
        version = at_version.strip()
    return kind, name.strip(), version


def _v2_step_action_parts(step: Mapping[str, Any]) -> tuple[str, str, str]:
    """Normalize one canonical v2_steps element to ``(kind, bare_name, version)``."""
    action_kind, action_name, action_at_version = _v2_parse_action_string(step.get("action"))
    pair_kind = _v2_normalize_kind(step.get("action_kind"))
    pair_name = ""
    pair_version = ""
    raw_name = step.get("action_name")
    if isinstance(raw_name, str) and raw_name.strip():
        parsed_kind, parsed_name, parsed_ver = _v2_parse_action_string(raw_name)
        pair_name = parsed_name
        if parsed_kind and not pair_kind:
            pair_kind = parsed_kind
        pair_version = parsed_ver
    kind = pair_kind or action_kind
    name = pair_name or action_name
    if name and not kind:
        kind = "script"
    version = ""
    raw_version = step.get("action_version")
    if isinstance(raw_version, str) and raw_version.strip():
        version = raw_version.strip()
    elif action_at_version:
        version = action_at_version
    elif pair_version:
        version = pair_version
    else:
        version = step_version_of(step)
    return kind, name.strip(), version


def _v2_step_params(step: Mapping[str, Any]) -> Mapping[str, Any]:
    params = step.get("params")
    if isinstance(params, Mapping):
        return params
    raw_json = step.get("params_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
        except (TypeError, ValueError):
            return {}
        if isinstance(parsed, Mapping):
            return parsed
    return {}


def _v2_post_5a_steps(pipeline_def: Any) -> list[Mapping[str, Any]]:
    out: list[Mapping[str, Any]] = []
    for step in _v2_enabled_steps(pipeline_def):
        if not _v2_stage_matches(step, _V2_POST_5A_STAGE_ENUM, _V2_POST_5A_STAGE_NAMES):
            continue
        kind, name, version = _v2_step_action_parts(step)
        normalized = dict(step)
        if name:
            normalized["action"] = f"{kind}:{name}" if kind else name
        if version:
            normalized["version"] = version
        out.append(normalized)
    return out


def _v2_family_has_split_disarm_script(family: str) -> bool:
    spec = FAMILY_STEPS.get(family)
    if not spec:
        return False
    disarm = tuple(spec.get("disarm") or ())
    onboarded_steps = tuple(spec.get("disarm_onboarded") or ())
    return bool(onboarded_steps) and onboarded_steps != disarm


def _v2_action_is_recognized_disarm(
    family: str,
    kind: str,
    name: str,
    params: Mapping[str, Any],
) -> bool:
    if not family or not name:
        return False
    kind_norm = (kind or "").strip().lower()
    if kind_norm == "builtin":
        if name.strip().lower() != "stop_process":
            return False
        raw_explicit = params.get("obligation_family") if isinstance(params, Mapping) else None
        explicit = raw_explicit.strip() if isinstance(raw_explicit, str) else ""
        return not explicit or explicit == family
    if kind_norm not in ("", "script"):
        return False
    if family == FLASH_INTEGRITY_FAMILY:
        return False
    spec = FAMILY_STEPS.get(family)
    if not spec:
        return False
    script = name.strip().lower()
    disarm_names = {str(n).lower() for n in (spec.get("disarm") or ())}
    onboarded_names = {str(n).lower() for n in (spec.get("disarm_onboarded") or ())}
    if script not in disarm_names and script not in onboarded_names:
        return False
    if _v2_family_has_split_disarm_script(family):
        # Split families (power-cycle / gpu / aging-ddr) only recognize the split
        # *_disarm step; legacy unsplit *_finish and collect-only scripts return
        # False so a misconfigured V2 plan does not create false debt.
        return script in onboarded_names and script not in disarm_names
    # Non-split families share one registered teardown script (monkey_teardown,
    # teardown_network, sleep_finish, mtbf_finish) — that script is the disarm.
    return True


def _v2_step_is_recognized_disarm(family: str, step: Mapping[str, Any]) -> bool:
    kind, name, _version = _v2_step_action_parts(step)
    return _v2_action_is_recognized_disarm(family, kind, name, _v2_step_params(step))


def _v2_step_identity_matches(
    step: Mapping[str, Any], reported_name: str, step_id: str
) -> bool:
    sid = str(step.get("step_id") or "").strip()
    if step_id and sid == step_id:
        return True
    if reported_name:
        reported_kind, reported, _ = _v2_parse_action_string(reported_name)
        step_kind, step_name, _ = _v2_step_action_parts(step)
        if step_name and reported and step_name.lower() == reported.lower():
            return not reported_kind or not step_kind or step_kind == reported_kind
    return False


def _v2_job_step_onboarded_for_family(
    pipeline_def: Any,
    family: str,
    entry: Mapping[str, Any] | None,
) -> bool:
    steps = _v2_enabled_steps(pipeline_def)
    if not steps:
        return False
    if family == FLASH_INTEGRITY_FAMILY:
        return any(
            _v2_stage_matches(step, _V2_FLASH_STAGE_ENUM, _V2_FLASH_STAGE_NAMES)
            for step in steps
        )
    steps_5a = [
        step
        for step in steps
        if _v2_stage_matches(step, _V2_POST_5A_STAGE_ENUM, _V2_POST_5A_STAGE_NAMES)
    ]
    if not steps_5a:
        return False
    entry_map: Mapping[str, Any] = entry if isinstance(entry, Mapping) else {}
    raw_reported = entry_map.get("disarm_action_name")
    reported_name = raw_reported.strip() if isinstance(raw_reported, str) else ""
    step_id = str(entry_map.get("step_id") or "").strip()

    if reported_name or step_id:
        matched = [
            step
            for step in steps_5a
            if _v2_step_identity_matches(step, reported_name, step_id)
        ]
        if matched:
            return any(_v2_step_is_recognized_disarm(family, step) for step in matched)
        if reported_name:
            kind, name, _parsed_version = _v2_parse_action_string(reported_name)
            params: Mapping[str, Any] = {}
            for step in steps:
                step_kind, step_name, _ = _v2_step_action_parts(step)
                if step_name and name and step_name.lower() == name.lower():
                    if not kind:
                        kind = step_kind
                    params = _v2_step_params(step)
                    break
            return _v2_action_is_recognized_disarm(family, kind, name, params)
        return False
    return any(_v2_step_is_recognized_disarm(family, step) for step in steps_5a)


def _teardown_steps_from_pipeline(pipeline_def: Any) -> list[Mapping[str, Any]]:
    if not isinstance(pipeline_def, Mapping):
        return []
    if _is_v2_pipeline_def(pipeline_def):
        return _v2_post_5a_steps(pipeline_def)
    lifecycle = pipeline_def.get("lifecycle")
    stages = lifecycle if isinstance(lifecycle, Mapping) else pipeline_def
    steps = stages.get("teardown") if isinstance(stages, Mapping) else None
    if isinstance(steps, Mapping):
        steps = steps.get("steps") or []
    if not isinstance(steps, list):
        return []
    return [s for s in steps if isinstance(s, Mapping)]


def _job_step_onboarded_for_family(
    job: JobInstance | None,
    family: str,
    entry: Mapping[str, Any] | None = None,
) -> bool:
    """Determine if ``job``'s actual teardown step for ``family`` is a split disarm step.

    ADR-0061 D2.9 & D8.4 (#3837 / #4406 U2): legacy unsplit ``*_finish@1.0.x``
    steps do not count as split disarm even when ``family in ONBOARDED``.
    """
    if job is None:
        return False
    pipeline_def = getattr(job, "pipeline_def", None)
    if _is_v2_pipeline_def(pipeline_def):
        return _v2_job_step_onboarded_for_family(pipeline_def, family, entry)
    if not _family_onboarded(family):
        return False
    steps = _teardown_steps_from_pipeline(pipeline_def)
    step_id = str((entry or {}).get("step_id") or "").strip() if isinstance(entry, Mapping) else ""
    if step_id:
        matched = next(
            (
                s
                for s in steps
                if str(s.get("step_id") or script_name_from_step(s)) == step_id
            ),
            None,
        )
        if matched is not None:
            return is_split_disarm_step_for_family(
                family,
                script_name_from_step(matched),
                step_version_of(matched),
                onboarded=ONBOARDED,
            )
    family_steps = [
        s
        for s in steps
        if family_for_teardown_script(script_name_from_step(s), onboarded=ONBOARDED) == family
    ]
    if family_steps:
        return any(
            is_split_disarm_step_for_family(
                family,
                script_name_from_step(s),
                step_version_of(s),
                onboarded=ONBOARDED,
            )
            for s in family_steps
        )
    return False


def _resolve_job_family_return_state(
    family: str,
    result: str,
    *,
    job: JobInstance | None,
    entry: Mapping[str, Any] | None,
) -> str:
    if family == "usb_net" and result != DISARM_RESULT_CONFIRMED:
        # ADR-0066 D4.4: usb_net requires dual-side confirmation; any unconfirmed
        # outcome establishes debt so session & lease stay consistent.
        return FAMILY_RETURN_DEBT
    return map_disarm_result_to_family_state(
        result,
        onboarded=_job_step_onboarded_for_family(job, family, entry),
    )


def _normalize_disarm_results(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for family, entry in raw.items():
        # Accept every registered obligation family (not only FAMILY_STEPS):
        # flash_integrity is registered in OBLIGATION_FAMILIES but excluded from
        # FAMILY_STEPS by contract R6, and V2 reports its Stage 1 failure through
        # the same disarm_results payload.
        if family not in OBLIGATION_FAMILIES:
            continue
        if isinstance(entry, Mapping):
            result = entry.get("result")
            if isinstance(result, str):
                out[str(family)] = dict(entry)
        elif isinstance(entry, str):
            out[str(family)] = {"result": entry}
    return out


def _pipeline_step_id_to_script(pipeline_def: Any) -> dict[str, str]:
    """Map step_id → script leaf name from a job pipeline_def."""
    mapping: dict[str, str] = {}
    if not isinstance(pipeline_def, Mapping):
        return mapping
    if _is_v2_pipeline_def(pipeline_def):
        for step in _v2_enabled_steps(pipeline_def):
            sid = str(step.get("step_id") or "")
            kind, name, _version = _v2_step_action_parts(step)
            if sid and name and kind in ("", "script"):
                mapping[sid] = name
        return mapping
    lifecycle = pipeline_def.get("lifecycle")
    stages: Mapping[str, Any]
    if isinstance(lifecycle, Mapping):
        stages = lifecycle
    else:
        stages = pipeline_def
    for stage in ("init", "teardown", "patrol"):
        steps = stages.get(stage) if isinstance(stages, Mapping) else None
        if isinstance(steps, Mapping):
            steps = steps.get("steps") or []
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            sid = step.get("step_id") or ""
            script = script_name_from_step(step)
            if sid and script:
                mapping[str(sid)] = script
    return mapping


def _footprint_families_from_traces(
    pipeline_def: Any,
    traces: Iterable[Any],
) -> set[str]:
    """Families with init footprint evidence (any init-stage trace of a footprint script)."""
    id_to_script = _pipeline_step_id_to_script(pipeline_def)
    families: set[str] = set()
    for tr in traces or []:
        stage = getattr(tr, "stage", None) if not isinstance(tr, Mapping) else tr.get("stage")
        if str(stage or "") != "init":
            continue
        step_id = getattr(tr, "step_id", None) if not isinstance(tr, Mapping) else tr.get("step_id")
        status = getattr(tr, "status", None) if not isinstance(tr, Mapping) else tr.get("status")
        script = id_to_script.get(str(step_id or ""), "")
        family = family_for_footprint_script(script)
        if family and not (family == "usb_net" and str(status or "").upper() == "SKIPPED"):
            families.add(family)
    return families


def _footprint_families_for_job_sync(
    db: Session,
    job: JobInstance,
    *,
    usbnet_decision: tuple[bool, bool] | None = None,
) -> set[str]:
    pipeline_def = getattr(job, "pipeline_def", None)
    if _pipeline_step_id_to_script(pipeline_def):
        traces = list(
            db.execute(select(StepTrace).where(StepTrace.job_id == job.id)).scalars().all()
        )
        families = _footprint_families_from_traces(pipeline_def, traces)
    else:
        families = set()
    force_usbnet, allow_usbnet = (
        usbnet_decision
        if usbnet_decision is not None
        else job_usbnet_footprint_decision_sync(db, job)
    )
    if force_usbnet:
        families.add("usb_net")
    elif not allow_usbnet:
        families.discard("usb_net")
    return families


async def _footprint_families_for_job_async(
    db: AsyncSession,
    job: JobInstance,
    *,
    usbnet_decision: tuple[bool, bool] | None = None,
) -> set[str]:
    pipeline_def = getattr(job, "pipeline_def", None)
    if _pipeline_step_id_to_script(pipeline_def):
        traces = list(
            (
                await db.execute(select(StepTrace).where(StepTrace.job_id == job.id))
            ).scalars().all()
        )
        families = _footprint_families_from_traces(pipeline_def, traces)
    else:
        families = set()
    force_usbnet, allow_usbnet = (
        usbnet_decision
        if usbnet_decision is not None
        else await job_usbnet_footprint_decision_async(db, job)
    )
    if force_usbnet:
        families.add("usb_net")
    elif not allow_usbnet:
        families.discard("usb_net")
    return families


def _supplement_incomplete_for_footprints(
    results: dict[str, dict[str, Any]],
    footprint_families: set[str],
) -> dict[str, dict[str, Any]]:
    """§3.4.1 / D4.2: no terminal report + footprint → incomplete (do not invent for bare PENDING)."""
    out = dict(results)
    for family in footprint_families:
        if family in out:
            continue
        out[family] = {
            "result": DISARM_RESULT_INCOMPLETE,
            "reason": "no_terminal_report_with_footprint",
        }
    return out


def _recompute_return_state_from_open_debts(
    device: Device,
    open_rows: list[DeviceReturnDebt],
    *,
    now: datetime,
) -> None:
    """D5.10: family state is debt iff an open entry exists for that family."""
    open_families = {row.family for row in open_rows}
    if not open_families and not (device.return_state or {}):
        return
    current = dict(device.return_state or {})
    for family in open_families:
        entry = dict(current.get(family) or {})
        entry["state"] = FAMILY_RETURN_DEBT
        entry["updated_at"] = now.isoformat()
        if "source" not in entry:
            row = next(r for r in open_rows if r.family == family)
            entry["source"] = (
                RETURN_SOURCE_STOCK
                if row.source_kind == _SOURCE_KIND_STOCK
                else RETURN_SOURCE_JOB
            )
        current[family] = entry
    for family in list(current):
        if family in open_families:
            continue
        entry = current.get(family)
        if isinstance(entry, Mapping) and entry.get("state") == FAMILY_RETURN_DEBT:
            spec = OBLIGATION_FAMILIES.get(family)
            if spec and spec.get("aggregate_mode") == AGGREGATE_MODE_EVENT_SCOPED:
                current.pop(family, None)
            else:
                updated = dict(entry)
                updated["state"] = FAMILY_RETURN_UNVERIFIED
                updated["updated_at"] = now.isoformat()
                current[family] = updated
    device.return_state = current


def _set_family_return_state(
    device: Device,
    family: str,
    *,
    state: str,
    source: str,
    now: datetime,
    extra: Mapping[str, Any] | None = None,
) -> None:
    current = dict(device.return_state or {})
    entry: dict[str, Any] = {
        "state": state,
        "source": source,
        "updated_at": now.isoformat(),
    }
    if extra:
        entry.update(dict(extra))
    current[family] = entry
    device.return_state = current


# ── sync helpers (recycler / emergency / retirement / init) ───────────────


def _lock_device_sync(db: Session, device_id: int) -> Device | None:
    # populate_existing: callers may already hold a stale Device in the identity
    # map; FOR UPDATE alone does not refresh JSONB return_state (review-r1 F2).
    # Flush first: populate_existing discards unflushed Device edits, and
    # SessionLocal is autoflush=False (#3723 §3.4.3).
    db.flush()
    return (
        db.execute(
            select(Device)
            .where(Device.id == device_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()


def _open_debts_sync(db: Session, device_id: int) -> list[DeviceReturnDebt]:
    return list(
        db.execute(
            select(DeviceReturnDebt).where(
                DeviceReturnDebt.device_id == device_id,
                DeviceReturnDebt.state == DEBT_STATE_OPEN,
            )
        ).scalars().all()
    )


def open_debts_for_device_sync(db: Session, device_id: int) -> list[DeviceReturnDebt]:
    """Read-only: open debt rows in creation order (ADR-0061 D5.9 / #3723 U6).

    The UI needs a stable oldest-first list; tie-break on id so rows created in
    the same transaction still have a deterministic order.
    """
    return list(
        db.execute(
            select(DeviceReturnDebt)
            .where(
                DeviceReturnDebt.device_id == device_id,
                DeviceReturnDebt.state == DEBT_STATE_OPEN,
            )
            .order_by(DeviceReturnDebt.created_at.asc(), DeviceReturnDebt.id.asc())
        ).scalars().all()
    )


def _active_lease_sync(db: Session, device_id: int) -> DeviceLease | None:
    return (
        db.execute(
            select(DeviceLease)
            .where(
                DeviceLease.device_id == device_id,
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
            .with_for_update()
        )
    ).scalars().first()


def _upsert_open_debt_sync(
    db: Session,
    *,
    device_id: int,
    family: str,
    source_kind: str,
    source_job_id: int | None,
    source_fencing_token: str | None,
    cause: str,
    evidence: Mapping[str, Any] | None,
    now: datetime,
) -> DeviceReturnDebt:
    if family not in OBLIGATION_FAMILIES:
        raise ValueError(f"Unregistered device-return obligation family: {family!r}")
    existing = (
        db.execute(
            select(DeviceReturnDebt).where(
                DeviceReturnDebt.device_id == device_id,
                DeviceReturnDebt.family == family,
                DeviceReturnDebt.source_kind == source_kind,
                DeviceReturnDebt.source_job_id.is_(source_job_id)
                if source_job_id is None
                else DeviceReturnDebt.source_job_id == source_job_id,
                DeviceReturnDebt.state == DEBT_STATE_OPEN,
            )
        )
    ).scalars().first()
    if existing is not None:
        # Idempotent replay: keep the open row, refresh evidence lightly.
        if evidence:
            existing.evidence = dict(evidence)
        return existing
    row = DeviceReturnDebt(
        device_id=device_id,
        family=family,
        source_kind=source_kind,
        source_job_id=source_job_id,
        source_fencing_token=source_fencing_token,
        cause=cause,
        state=DEBT_STATE_OPEN,
        created_at=now,
        evidence=dict(evidence) if evidence else None,
    )
    db.add(row)
    db.flush()
    return row


def _apply_job_disarm_to_debt_sync(
    db: Session,
    device: Device,
    job: JobInstance,
    *,
    fencing_token: str | None,
    now: datetime,
) -> tuple[int, dict[str, dict[str, Any]]]:
    """Write/close debt rows from this job's disarm_results. Returns (open_count, results)."""
    results = _normalize_disarm_results(getattr(job, "disarm_results", None))
    usbnet_decision = job_usbnet_footprint_decision_sync(db, job)
    footprints = _footprint_families_for_job_sync(
        db, job, usbnet_decision=usbnet_decision
    )
    _, allow_usbnet = usbnet_decision
    if not allow_usbnet:
        results.pop("usb_net", None)
    results = _supplement_incomplete_for_footprints(results, footprints)
    if results:
        # Nested savepoint only when writing disarm/debt rows so a unique-index
        # race does not poison the outer txn while empty jobs skip SAVEPOINT roundtrips.
        try:
            with db.begin_nested():
                for family, entry in results.items():
                    result = str(entry.get("result") or "")
                    family_state = _resolve_job_family_return_state(
                        family,
                        result,
                        job=job,
                        entry=entry,
                    )
                    _set_family_return_state(
                        device,
                        family,
                        state=family_state,
                        source=RETURN_SOURCE_JOB,
                        now=now,
                        extra={"job_id": job.id, "disarm_result": result},
                    )
                    if family_state == FAMILY_RETURN_DEBT:
                        _upsert_open_debt_sync(
                            db,
                            device_id=device.id,
                            family=family,
                            source_kind=_SOURCE_KIND_JOB,
                            source_job_id=job.id,
                            source_fencing_token=fencing_token,
                            cause=result or DISARM_RESULT_NOT_EXECUTED,
                            evidence=entry,
                            now=now,
                        )
        except IntegrityError:
            results = _normalize_disarm_results(getattr(job, "disarm_results", None))
    open_rows = _open_debts_sync(db, device.id)
    _recompute_return_state_from_open_debts(device, open_rows, now=now)
    return len(open_rows), results


def _bump_generation_sync(db: Session, device: Device) -> int:
    result = db.execute(
        update(Device)
        .where(Device.id == device.id)
        .values(lease_generation=Device.lease_generation + 1)
        .returning(Device.lease_generation)
    )
    row = result.fetchone()
    assert row is not None
    new_gen = int(row[0])
    device.lease_generation = new_gen
    return new_gen


def _convert_active_job_to_debt_lease_sync(
    db: Session,
    device: Device,
    lease: DeviceLease,
    *,
    now: datetime,
) -> DeviceLease:
    """In-place JOB → MAINTENANCE debt conversion; advances fencing generation."""
    new_gen = _bump_generation_sync(db, device)
    lease.lease_type = LeaseType.MAINTENANCE.value
    lease.job_id = None
    lease.reason = DEBT_LEASE_REASON
    lease.holder = DEBT_LEASE_HOLDER
    lease.agent_instance_id = DEBT_LEASE_AGENT_INSTANCE_ID
    lease.host_id = device.host_id
    lease.lease_generation = new_gen
    lease.fencing_token = f"{device.id}:{new_gen}"
    lease.renewed_at = now
    lease.expires_at = _DEBT_LEASE_EXPIRES_AT
    lease.status = LeaseStatus.ACTIVE.value
    lease.released_at = None
    db.flush()
    return lease


def _acquire_debt_lease_sync(
    db: Session,
    device: Device,
    *,
    now: datetime,
) -> DeviceLease | None:
    """Acquire a debt lease when the device has no ACTIVE lease (init / unretire).

    Caller must already hold the Device row lock (`FOR UPDATE`). Checks for an
    existing ACTIVE lease *before* bumping ``device.lease_generation`` and wraps
    bump + insert in a savepoint so conflicts never advance generation (#4610).
    """
    if device.retired_at is not None or not device.host_id:
        return None
    existing = _active_lease_sync(db, device.id)
    if existing is not None:
        return None
    try:
        with db.begin_nested():
            new_gen = _bump_generation_sync(db, device)
            lease = DeviceLease(
                device_id=device.id,
                job_id=None,
                host_id=device.host_id,
                lease_type=LeaseType.MAINTENANCE.value,
                status=LeaseStatus.ACTIVE.value,
                fencing_token=f"{device.id}:{new_gen}",
                lease_generation=new_gen,
                agent_instance_id=DEBT_LEASE_AGENT_INSTANCE_ID,
                reason=DEBT_LEASE_REASON,
                holder=DEBT_LEASE_HOLDER,
                acquired_at=now,
                renewed_at=now,
                expires_at=_DEBT_LEASE_EXPIRES_AT,
            )
            db.add(lease)
            db.flush()
    except IntegrityError:
        return None
    return lease


def _release_job_lease_sync(
    db: Session, device_id: int, job_id: int
) -> bool:
    now = _now()
    result = db.execute(
        update(DeviceLease)
        .where(
            DeviceLease.device_id == device_id,
            DeviceLease.job_id == job_id,
            DeviceLease.lease_type == LeaseType.JOB.value,
            DeviceLease.status == LeaseStatus.ACTIVE.value,
        )
        .values(status=LeaseStatus.RELEASED.value, released_at=now)
    )
    return bool(result.rowcount)


def handle_job_lease_release_sync(
    db: Session,
    *,
    device_id: int,
    job_id: int,
    job: JobInstance | None = None,
) -> LeaseOutcome:
    """Unified JOB-lease release entry (sync) — recycler / emergency / recovery.

    Must run inside the caller's transaction with any already-held locks.
    Locks the device row, applies disarm→debt mapping when a job is available,
    then either converts to a debt lease or releases the JOB lease.
    """
    now = _now()
    device = _lock_device_sync(db, device_id)
    if device is None:
        return LeaseOutcome(released=False, converted_to_debt=False, open_debt_count=0)

    if job is None:
        job = db.get(JobInstance, job_id)

    lease = _active_lease_sync(db, device_id)
    fencing = lease.fencing_token if lease is not None else None

    open_count = 0
    job_disarm_results: dict[str, dict[str, Any]] = {}
    if job is not None:
        open_count, job_disarm_results = _apply_job_disarm_to_debt_sync(
            db, device, job, fencing_token=fencing, now=now
        )
    else:
        open_count = len(_open_debts_sync(db, device_id))

    # ADR-0066 D4.4 / B13 U2: settle job device_network_session in the same txn
    # before deciding lease release vs debt-lease conversion (does not modify device_return_debt).
    settle_job_network_session_sync(
        db,
        device_id=device_id,
        job_id=job_id,
        results=job_disarm_results,
        now=now,
    )

    if open_count > 0:
        if lease is not None and lease.lease_type == LeaseType.JOB.value and lease.job_id == job_id:
            converted = _convert_active_job_to_debt_lease_sync(db, device, lease, now=now)
            return LeaseOutcome(
                released=False,
                converted_to_debt=True,
                open_debt_count=open_count,
                fencing_token=converted.fencing_token,
            )
        if lease is not None and is_debt_lease(lease):
            return LeaseOutcome(
                released=False,
                converted_to_debt=False,
                open_debt_count=open_count,
                fencing_token=lease.fencing_token,
            )
        if lease is None:
            acquired = _acquire_debt_lease_sync(db, device, now=now)
            return LeaseOutcome(
                released=False,
                converted_to_debt=bool(acquired),
                open_debt_count=open_count,
                fencing_token=acquired.fencing_token if acquired else None,
            )
        # Some other ACTIVE lease (SCRIPT / non-debt MAINTENANCE): leave it;
        # D5.3 says convert when *this* occupancy releases — here we only
        # handle the JOB identified by job_id.
        released = _release_job_lease_sync(db, device_id, job_id)
        return LeaseOutcome(
            released=released,
            converted_to_debt=False,
            open_debt_count=open_count,
        )

    released = _release_job_lease_sync(db, device_id, job_id)
    return LeaseOutcome(
        released=released,
        converted_to_debt=False,
        open_debt_count=0,
    )


# ── async helpers (completion / recovery / reconciler) ────────────────────


async def _lock_device_async(db: AsyncSession, device_id: int) -> Device | None:
    # Same identity-map refresh as sync (review-r1 F2).
    # Flush first for parity with sync / autoflush=False callers (#3723 §3.4.3).
    await db.flush()
    result = await db.execute(
        select(Device)
        .where(Device.id == device_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalars().first()


async def _open_debts_async(db: AsyncSession, device_id: int) -> list[DeviceReturnDebt]:
    result = await db.execute(
        select(DeviceReturnDebt).where(
            DeviceReturnDebt.device_id == device_id,
            DeviceReturnDebt.state == DEBT_STATE_OPEN,
        )
    )
    return list(result.scalars().all())


async def _active_lease_async(db: AsyncSession, device_id: int) -> DeviceLease | None:
    result = await db.execute(
        select(DeviceLease)
        .where(
            DeviceLease.device_id == device_id,
            DeviceLease.status == LeaseStatus.ACTIVE.value,
        )
        .with_for_update()
    )
    return result.scalars().first()


async def _upsert_open_debt_async(
    db: AsyncSession,
    *,
    device_id: int,
    family: str,
    source_kind: str,
    source_job_id: int | None,
    source_fencing_token: str | None,
    cause: str,
    evidence: Mapping[str, Any] | None,
    now: datetime,
) -> DeviceReturnDebt:
    if family not in OBLIGATION_FAMILIES:
        raise ValueError(f"Unregistered device-return obligation family: {family!r}")
    q = select(DeviceReturnDebt).where(
        DeviceReturnDebt.device_id == device_id,
        DeviceReturnDebt.family == family,
        DeviceReturnDebt.source_kind == source_kind,
        DeviceReturnDebt.state == DEBT_STATE_OPEN,
    )
    if source_job_id is None:
        q = q.where(DeviceReturnDebt.source_job_id.is_(None))
    else:
        q = q.where(DeviceReturnDebt.source_job_id == source_job_id)
    existing = (await db.execute(q)).scalars().first()
    if existing is not None:
        if evidence:
            existing.evidence = dict(evidence)
        return existing
    row = DeviceReturnDebt(
        device_id=device_id,
        family=family,
        source_kind=source_kind,
        source_job_id=source_job_id,
        source_fencing_token=source_fencing_token,
        cause=cause,
        state=DEBT_STATE_OPEN,
        created_at=now,
        evidence=dict(evidence) if evidence else None,
    )
    db.add(row)
    await db.flush()
    return row


async def _apply_job_disarm_to_debt_async(
    db: AsyncSession,
    device: Device,
    job: JobInstance,
    *,
    fencing_token: str | None,
    now: datetime,
) -> tuple[int, dict[str, dict[str, Any]]]:
    results = _normalize_disarm_results(getattr(job, "disarm_results", None))
    usbnet_decision = await job_usbnet_footprint_decision_async(db, job)
    footprints = await _footprint_families_for_job_async(
        db, job, usbnet_decision=usbnet_decision
    )
    _, allow_usbnet = usbnet_decision
    if not allow_usbnet:
        results.pop("usb_net", None)
    results = _supplement_incomplete_for_footprints(results, footprints)
    if results:
        try:
            async with db.begin_nested():
                for family, entry in results.items():
                    result = str(entry.get("result") or "")
                    family_state = _resolve_job_family_return_state(
                        family,
                        result,
                        job=job,
                        entry=entry,
                    )
                    _set_family_return_state(
                        device,
                        family,
                        state=family_state,
                        source=RETURN_SOURCE_JOB,
                        now=now,
                        extra={"job_id": job.id, "disarm_result": result},
                    )
                    if family_state == FAMILY_RETURN_DEBT:
                        await _upsert_open_debt_async(
                            db,
                            device_id=device.id,
                            family=family,
                            source_kind=_SOURCE_KIND_JOB,
                            source_job_id=job.id,
                            source_fencing_token=fencing_token,
                            cause=result or DISARM_RESULT_NOT_EXECUTED,
                            evidence=entry,
                            now=now,
                        )
        except IntegrityError:
            results = _normalize_disarm_results(getattr(job, "disarm_results", None))
    open_rows = await _open_debts_async(db, device.id)
    _recompute_return_state_from_open_debts(device, open_rows, now=now)
    return len(open_rows), results


async def _bump_generation_async(db: AsyncSession, device: Device) -> int:
    result = await db.execute(
        update(Device)
        .where(Device.id == device.id)
        .values(lease_generation=Device.lease_generation + 1)
        .returning(Device.lease_generation)
    )
    row = result.fetchone()
    assert row is not None
    new_gen = int(row[0])
    device.lease_generation = new_gen
    return new_gen


async def _convert_active_job_to_debt_lease_async(
    db: AsyncSession,
    device: Device,
    lease: DeviceLease,
    *,
    now: datetime,
) -> DeviceLease:
    new_gen = await _bump_generation_async(db, device)
    lease.lease_type = LeaseType.MAINTENANCE.value
    lease.job_id = None
    lease.reason = DEBT_LEASE_REASON
    lease.holder = DEBT_LEASE_HOLDER
    lease.agent_instance_id = DEBT_LEASE_AGENT_INSTANCE_ID
    lease.host_id = device.host_id
    lease.lease_generation = new_gen
    lease.fencing_token = f"{device.id}:{new_gen}"
    lease.renewed_at = now
    lease.expires_at = _DEBT_LEASE_EXPIRES_AT
    lease.status = LeaseStatus.ACTIVE.value
    lease.released_at = None
    await db.flush()
    return lease


async def _acquire_debt_lease_async(
    db: AsyncSession,
    device: Device,
    *,
    now: datetime,
) -> DeviceLease | None:
    if device.retired_at is not None or not device.host_id:
        return None
    existing = await _active_lease_async(db, device.id)
    if existing is not None:
        return None
    try:
        async with db.begin_nested():
            new_gen = await _bump_generation_async(db, device)
            lease = DeviceLease(
                device_id=device.id,
                job_id=None,
                host_id=device.host_id,
                lease_type=LeaseType.MAINTENANCE.value,
                status=LeaseStatus.ACTIVE.value,
                fencing_token=f"{device.id}:{new_gen}",
                lease_generation=new_gen,
                agent_instance_id=DEBT_LEASE_AGENT_INSTANCE_ID,
                reason=DEBT_LEASE_REASON,
                holder=DEBT_LEASE_HOLDER,
                acquired_at=now,
                renewed_at=now,
                expires_at=_DEBT_LEASE_EXPIRES_AT,
            )
            db.add(lease)
            await db.flush()
    except IntegrityError:
        return None
    return lease


async def _release_job_lease_async(
    db: AsyncSession, device_id: int, job_id: int
) -> bool:
    now = _now()
    result = await db.execute(
        update(DeviceLease)
        .where(
            DeviceLease.device_id == device_id,
            DeviceLease.job_id == job_id,
            DeviceLease.lease_type == LeaseType.JOB.value,
            DeviceLease.status == LeaseStatus.ACTIVE.value,
        )
        .values(status=LeaseStatus.RELEASED.value, released_at=now)
    )
    return bool(result.rowcount)


async def handle_job_lease_release(
    db: AsyncSession,
    *,
    device_id: int,
    job_id: int,
    job: JobInstance | None = None,
) -> LeaseOutcome:
    """Unified JOB-lease release entry (async) — completion / recovery / reconciler."""
    now = _now()
    device = await _lock_device_async(db, device_id)
    if device is None:
        return LeaseOutcome(released=False, converted_to_debt=False, open_debt_count=0)

    if job is None:
        job = await db.get(JobInstance, job_id)

    lease = await _active_lease_async(db, device_id)
    fencing = lease.fencing_token if lease is not None else None

    open_count = 0
    job_disarm_results: dict[str, dict[str, Any]] = {}
    if job is not None:
        open_count, job_disarm_results = await _apply_job_disarm_to_debt_async(
            db, device, job, fencing_token=fencing, now=now
        )
    else:
        open_count = len(await _open_debts_async(db, device_id))

    await settle_job_network_session_async(
        db,
        device_id=device_id,
        job_id=job_id,
        results=job_disarm_results,
        now=now,
    )

    if open_count > 0:
        if lease is not None and lease.lease_type == LeaseType.JOB.value and lease.job_id == job_id:
            converted = await _convert_active_job_to_debt_lease_async(
                db, device, lease, now=now
            )
            logger.info(
                "device_return_converted_to_debt device=%s job=%s open=%s token=%s",
                device_id, job_id, open_count, converted.fencing_token,
            )
            return LeaseOutcome(
                released=False,
                converted_to_debt=True,
                open_debt_count=open_count,
                fencing_token=converted.fencing_token,
            )
        if lease is not None and is_debt_lease(lease):
            return LeaseOutcome(
                released=False,
                converted_to_debt=False,
                open_debt_count=open_count,
                fencing_token=lease.fencing_token,
            )
        if lease is None:
            acquired = await _acquire_debt_lease_async(db, device, now=now)
            return LeaseOutcome(
                released=False,
                converted_to_debt=bool(acquired),
                open_debt_count=open_count,
                fencing_token=acquired.fencing_token if acquired else None,
            )
        released = await _release_job_lease_async(db, device_id, job_id)
        return LeaseOutcome(
            released=released,
            converted_to_debt=False,
            open_debt_count=open_count,
        )

    released = await _release_job_lease_async(db, device_id, job_id)
    if released:
        logger.info("device_return_released_job_lease device=%s job=%s", device_id, job_id)
    return LeaseOutcome(
        released=released,
        converted_to_debt=False,
        open_debt_count=0,
    )


# ── discharge / override / late complete ──────────────────────────────────


def close_flash_integrity_debts_sync(
    db: Session,
    *,
    device_id: int,
    device: Device | None = None,
    job_id: int | None = None,
    source_job_id: int | None = None,
    target_state: str | None = None,
    source: str = RETURN_SOURCE_JOB,
    closed_reason: str = "discharged",
    now: datetime | None = None,
) -> int:
    """Close ``flash_integrity`` open debts (optionally scoped by ``source_job_id``).

    Maintains D5.10 bidirectional consistency on ``device.return_state`` in the
    same transaction: clears ``"debt"`` (or writes ``target_state``) iff 0
    open ``flash_integrity`` rows remain after closing.
    """
    ts = now or _now()
    target_device = device if device is not None else _lock_device_sync(db, device_id)
    closed = _close_family_debts_sync(
        db,
        device_id=device_id,
        families=(FLASH_INTEGRITY_FAMILY,),
        closed_reason=closed_reason,
        now=ts,
        source_job_id=source_job_id,
    )
    open_rows = _open_debts_sync(db, device_id)
    remaining_flash = [r for r in open_rows if r.family == FLASH_INTEGRITY_FAMILY]
    if target_device is not None:
        if remaining_flash:
            _recompute_return_state_from_open_debts(target_device, open_rows, now=ts)
        elif target_state is not None:
            extra = {"job_id": job_id} if job_id is not None else None
            _set_family_return_state(
                target_device,
                FLASH_INTEGRITY_FAMILY,
                state=target_state,
                source=source,
                now=ts,
                extra=extra,
            )
            _recompute_return_state_from_open_debts(target_device, open_rows, now=ts)
        else:
            _recompute_return_state_from_open_debts(target_device, open_rows, now=ts)
        db.flush()
    return closed


def _close_family_debts_sync(
    db: Session,
    *,
    device_id: int,
    families: Iterable[str],
    closed_reason: str,
    now: datetime,
    source_job_id: int | None = None,
) -> int:
    closed = 0
    family_set = set(families)
    for row in _open_debts_sync(db, device_id):
        if row.family not in family_set:
            continue
        if source_job_id is not None and row.source_job_id != source_job_id:
            continue
        row.state = DEBT_STATE_CLOSED
        row.closed_reason = closed_reason
        row.closed_at = now
        closed += 1
    # SessionLocal is autoflush=False: subsequent _open_debts_sync /
    # _maybe_release_debt_lease_sync must see the closed rows (review-r1 F1).
    if closed:
        db.flush()
    return closed


def _maybe_release_debt_lease_sync(db: Session, device: Device, *, now: datetime) -> bool:
    if _open_debts_sync(db, device.id):
        return False
    lease = _active_lease_sync(db, device.id)
    if not is_debt_lease(lease):
        return False
    assert lease is not None
    lease.status = LeaseStatus.RELEASED.value
    lease.released_at = now
    db.flush()
    return True


def apply_discharge_sync(
    db: Session,
    *,
    device_id: int,
    fencing_token: str,
    family_results: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Agent discharge report (D5.5). Validates debt-lease token; partial ok."""
    now = _now()
    device = _lock_device_sync(db, device_id)
    if device is None:
        return {"ok": False, "code": "DEVICE_NOT_FOUND"}
    lease = _active_lease_sync(db, device_id)
    if not is_debt_lease(lease) or lease is None or lease.fencing_token != fencing_token:
        return {"ok": False, "code": "DEBT_TOKEN_INVALID"}

    discharged_families: list[str] = []
    rejected_families: list[dict] = []
    accepted_count = 0
    for family, entry in family_results.items():
        if family not in FAMILY_STEPS:
            continue
        result = str(entry.get("result") or "")
        policy = evaluate_probe_entry(device, family, entry, token_valid=True)
        decision = probe_entry_response(family, entry, policy, entry_point="discharge")
        if decision["status_code"] == 422:
            audit_unverified_probe(db, resource_id=device_id, family=family, entry=entry, policy=policy, entry_point="discharge",
                                   report_identity=hashlib.sha256(fencing_token.encode()).hexdigest())
            rejected_families.append(decision)
            continue
        if policy["trusted"]:
            result = policy["result"]
        accepted_count += 1
        onboarded = _family_onboarded(family)
        family_state = map_disarm_result_to_family_state(result, onboarded=onboarded)
        _set_family_return_state(
            device,
            family,
            state=family_state,
            source=RETURN_SOURCE_DISCHARGE,
            now=now,
            extra={"disarm_result": result},
        )
        # Successful discharge for a family closes ALL open debts of that family.
        if policy["trusted"] and result == DISARM_RESULT_CONFIRMED:
            _close_family_debts_sync(
                db,
                device_id=device_id,
                families=[family],
                closed_reason=DEBT_CLOSE_DISCHARGED,
                now=now,
            )
            if family == "usb_net":
                close_usbnet_sessions_on_discharge_sync(
                    db, device_id=device_id, now=now,
                )
            discharged_families.append(family)

    if rejected_families and not accepted_count:
        return {"ok": True, "discharged_families": [], "debt_lease_released": False,
                "open_debt_count": len(_open_debts_sync(db, device_id)),
                "fencing_token": lease.fencing_token, "rejected_families": rejected_families}
    released = _maybe_release_debt_lease_sync(db, device, now=now)
    open_rows = _open_debts_sync(db, device_id)
    _recompute_return_state_from_open_debts(device, open_rows, now=now)
    open_left = len(open_rows)
    return {
        "ok": True,
        "discharged_families": discharged_families,
        "debt_lease_released": released,
        "open_debt_count": open_left,
        "fencing_token": None if released else lease.fencing_token,
        "rejected_families": rejected_families,
    }


def apply_override_sync(
    db: Session,
    *,
    device_id: int,
    families: Iterable[str] | None,
    reason_category: str,
    evidence_ref: str,
    confirm_no_residual_flash_process: bool = False,
) -> dict[str, Any]:
    """Admin override (D5.7 / #4406 U2): close selected families as unverified/override."""
    now = _now()
    device = _lock_device_sync(db, device_id)
    if device is None:
        return {"ok": False, "code": "DEVICE_NOT_FOUND"}
    open_rows_before = _open_debts_sync(db, device_id)
    open_families = {row.family for row in open_rows_before}
    if families:
        requested = list(dict.fromkeys(families))
        target = [
            family
            for family in requested
            if family in OBLIGATION_FAMILIES
            and OBLIGATION_FAMILIES[family].get("override_allowed")
        ]
    else:
        target = [
            family
            for family, spec in OBLIGATION_FAMILIES.items()
            if spec.get("override_allowed")
            and (
                spec.get("aggregate_mode") == AGGREGATE_MODE_STANDING
                or (
                    spec.get("aggregate_mode") == AGGREGATE_MODE_EVENT_SCOPED
                    and family in open_families
                )
            )
        ]

    blocked_flash_families = [
        family
        for family in target
        if OBLIGATION_FAMILIES[family].get("override_precheck")
        == OVERRIDE_PRECHECK_CONFIRM_NO_RESIDUAL_FLASH_PROCESS
        and family in open_families
    ]
    if blocked_flash_families and confirm_no_residual_flash_process is not True:
        return {
            "ok": False,
            "status_code": 422,
            "code": "FLASH_RESIDUAL_PROCESS_CONFIRM_REQUIRED",
            "message": "放行 flash_integrity 欠账前必须确认目标宿主机无残留刷机进程（ADR-0065 D6.5）",
            "families": blocked_flash_families,
        }

    for family in target:
        extra: dict[str, Any] = {
            "reason_category": reason_category,
            "evidence_ref": evidence_ref,
        }
        if (
            OBLIGATION_FAMILIES[family].get("override_precheck")
            == OVERRIDE_PRECHECK_CONFIRM_NO_RESIDUAL_FLASH_PROCESS
        ):
            extra["confirm_no_residual_flash_process"] = bool(
                confirm_no_residual_flash_process
            )
        _set_family_return_state(
            device,
            family,
            state=FAMILY_RETURN_UNVERIFIED,
            source=RETURN_SOURCE_OVERRIDE,
            now=now,
            extra=extra,
        )
    closed = _close_family_debts_sync(
        db,
        device_id=device_id,
        families=target,
        closed_reason=DEBT_CLOSE_OVERRIDDEN,
        now=now,
    )
    manual_lease_released = False
    if "usb_net" in target:
        override_net = close_usbnet_sessions_on_override_sync(
            db, device=device, now=now,
        )
        manual_lease_released = bool(override_net["manual_lease_released"])
    released = _maybe_release_debt_lease_sync(db, device, now=now) or manual_lease_released
    open_rows = _open_debts_sync(db, device_id)
    _recompute_return_state_from_open_debts(device, open_rows, now=now)
    return {
        "ok": True,
        "families": target,
        "closed_count": closed,
        "debt_lease_released": released,
        "open_debt_count": len(open_rows),
    }


def apply_late_confirmed_sync(
    db: Session,
    *,
    device_id: int,
    job_id: int,
    fencing_token: str,
    confirmed_families: Iterable[str],
) -> dict[str, Any]:
    """D5.6: late complete with confirmed may close same-source open debts."""
    now = _now()
    device = _lock_device_sync(db, device_id)
    if device is None:
        return {"ok": False, "code": "DEVICE_NOT_FOUND"}
    closed = 0
    touched: set[str] = set()
    for family in confirmed_families:
        rows = [
            r for r in _open_debts_sync(db, device_id)
            if r.family == family
            and r.source_kind == _SOURCE_KIND_JOB
            and r.source_job_id == job_id
            and r.source_fencing_token == fencing_token
        ]
        for row in rows:
            row.state = DEBT_STATE_CLOSED
            row.closed_reason = DEBT_CLOSE_DISCHARGED
            row.closed_at = now
            closed += 1
            touched.add(family)
        if family in touched:
            _set_family_return_state(
                device,
                family,
                state=FAMILY_RETURN_RETURNED if _family_onboarded(family) else FAMILY_RETURN_UNVERIFIED,
                source=RETURN_SOURCE_JOB,
                now=now,
                extra={"job_id": job_id, "late_confirmed": True},
            )
    if closed:
        if "usb_net" in touched:
            close_usbnet_session_on_late_confirmed_sync(
                db,
                device_id=device_id,
                job_id=job_id,
                fencing_token=fencing_token,
                now=now,
            )
        db.flush()
    released = _maybe_release_debt_lease_sync(db, device, now=now)
    open_rows = _open_debts_sync(db, device_id)
    _recompute_return_state_from_open_debts(device, open_rows, now=now)
    return {
        "ok": True,
        "closed_count": closed,
        "debt_lease_released": released,
        "open_debt_count": len(open_rows),
    }


async def apply_late_confirmed(
    db: AsyncSession,
    *,
    device_id: int,
    job_id: int,
    fencing_token: str,
    confirmed_families: Iterable[str],
) -> dict[str, Any]:
    """Async D5.6 late-confirmed closer (wired from ``/complete``)."""
    now = _now()
    device = await _lock_device_async(db, device_id)
    if device is None:
        return {"ok": False, "code": "DEVICE_NOT_FOUND"}
    closed = 0
    touched: set[str] = set()
    open_rows = await _open_debts_async(db, device_id)
    for family in confirmed_families:
        rows = [
            r for r in open_rows
            if r.family == family
            and r.source_kind == _SOURCE_KIND_JOB
            and r.source_job_id == job_id
            and r.source_fencing_token == fencing_token
        ]
        for row in rows:
            row.state = DEBT_STATE_CLOSED
            row.closed_reason = DEBT_CLOSE_DISCHARGED
            row.closed_at = now
            closed += 1
            touched.add(family)
        if family in touched:
            _set_family_return_state(
                device,
                family,
                state=FAMILY_RETURN_RETURNED if _family_onboarded(family) else FAMILY_RETURN_UNVERIFIED,
                source=RETURN_SOURCE_JOB,
                now=now,
                extra={"job_id": job_id, "late_confirmed": True},
            )
    if closed:
        if "usb_net" in touched:
            await close_usbnet_session_on_late_confirmed_async(
                db,
                device_id=device_id,
                job_id=job_id,
                fencing_token=fencing_token,
                now=now,
            )
        await db.flush()
    # Release debt lease if no open rows remain.
    open_rows = await _open_debts_async(db, device_id)
    released = False
    if not open_rows:
        lease = await _active_lease_async(db, device_id)
        if is_debt_lease(lease) and lease is not None:
            lease.status = LeaseStatus.RELEASED.value
            lease.released_at = now
            await db.flush()
            released = True
    open_rows = await _open_debts_async(db, device_id)
    _recompute_return_state_from_open_debts(device, open_rows, now=now)
    return {
        "ok": True,
        "closed_count": closed,
        "debt_lease_released": released,
        "open_debt_count": len(open_rows),
    }


async def try_apply_late_confirmed(
    db: AsyncSession,
    *,
    device_id: int,
    job_id: int,
    fencing_token: str,
    disarm_results: Any,
) -> dict[str, Any] | None:
    """Return late-confirmed outcome when D5.6 source checks pass; else None.

    Strict: only closes JOB-sourced open rows whose ``source_fencing_token``
    exactly matches the caller token. Does not relax unrelated stale-token rules.
    """
    results = _normalize_disarm_results(disarm_results)
    confirmed = [
        family
        for family, entry in results.items()
        if str(entry.get("result") or "") == DISARM_RESULT_CONFIRMED
    ]
    if not confirmed:
        return None
    open_rows = await _open_debts_async(db, device_id)
    matching = [
        row
        for row in open_rows
        if row.family in confirmed
        and row.source_kind == _SOURCE_KIND_JOB
        and row.source_job_id == job_id
        and row.source_fencing_token == fencing_token
    ]
    if not matching:
        # ADR-0066 D4.5 / B13 U2: idempotent replay of an already-applied late
        # confirmed payload must succeed read-only without touching newer sessions.
        closed_matching = list(
            (
                await db.execute(
                    select(DeviceReturnDebt.family).where(
                        DeviceReturnDebt.device_id == device_id,
                        DeviceReturnDebt.family.in_(confirmed),
                        DeviceReturnDebt.source_kind == _SOURCE_KIND_JOB,
                        DeviceReturnDebt.source_job_id == job_id,
                        DeviceReturnDebt.source_fencing_token == fencing_token,
                        DeviceReturnDebt.state == DEBT_STATE_CLOSED,
                        DeviceReturnDebt.closed_reason == DEBT_CLOSE_DISCHARGED,
                    )
                )
            ).scalars().all()
        )
        if not closed_matching or not set(confirmed).issubset(set(closed_matching)):
            return None
        device = await db.get(Device, device_id)
        job = await db.get(JobInstance, job_id)
        if device is None or job is None:
            return None
        for family in confirmed:
            policy = evaluate_probe_entry(device, family, results[family], token_valid=True, job=job)
            decision = probe_entry_response(family, results[family], policy, entry_point="late")
            if decision["ignore"] or not policy["trusted"] or policy["result"] != DISARM_RESULT_CONFIRMED:
                return None
        return {
            "ok": True,
            "closed_count": 0,
            "debt_lease_released": False,
            "open_debt_count": len(open_rows),
            "idempotent": True,
        }
    device = await _lock_device_async(db, device_id)
    job = await db.get(JobInstance, job_id)
    if device is None or job is None:
        return None
    verified = []
    for family in confirmed:
        policy = evaluate_probe_entry(device, family, results[family], token_valid=True, job=job)
        decision = probe_entry_response(family, results[family], policy, entry_point="late")
        if not decision["ignore"] and policy["trusted"] and policy["result"] == DISARM_RESULT_CONFIRMED:
            verified.append(family)
        else:
            await audit_unverified_probe_async(
                db, resource_id=job_id, family=family, entry=results[family], policy=policy,
                entry_point="late", resource_type="job_instance",
            )
    if not verified:
        return {"ok": True, "closed_count": 0, "debt_lease_released": False,
                "open_debt_count": len(open_rows)}
    return await apply_late_confirmed(
        db,
        device_id=device_id,
        job_id=job_id,
        fencing_token=fencing_token,
        confirmed_families=verified,
    )


# ── retirement (D5.8) ─────────────────────────────────────────────────────


def release_debt_lease_for_retirement_sync(db: Session, device: Device) -> bool:
    """Release debt lease inside retire txn; open debts stay open."""
    now = _now()
    lease = _active_lease_sync(db, device.id)
    if not is_debt_lease(lease):
        return False
    assert lease is not None
    lease.status = LeaseStatus.RELEASED.value
    lease.released_at = now
    db.flush()
    return True


def restore_debt_lease_on_unretire_sync(db: Session, device: Device) -> DeviceLease | None:
    """If open debts remain after unretire, rebuild debt lease in same txn."""
    if not _open_debts_sync(db, device.id):
        return None
    return _acquire_debt_lease_sync(db, device, now=_now())


def has_only_debt_lease_sync(db: Session, device_id: int) -> bool:
    lease = (
        db.execute(
            select(DeviceLease).where(
                DeviceLease.device_id == device_id,
                DeviceLease.status == LeaseStatus.ACTIVE.value,
            )
        )
    ).scalars().first()
    return is_debt_lease(lease)


# ── admission / heartbeat helpers ─────────────────────────────────────────


def devices_with_open_debt_sync(db: Session, device_ids: Iterable[int]) -> set[int]:
    ids = list(device_ids)
    if not ids:
        return set()
    rows = db.execute(
        select(DeviceReturnDebt.device_id).where(
            DeviceReturnDebt.device_id.in_(ids),
            DeviceReturnDebt.state == DEBT_STATE_OPEN,
        ).distinct()
    ).all()
    return {int(r[0]) for r in rows}


def open_debts_for_host_sync(db: Session, host_id: str) -> list[dict[str, Any]]:
    """Heartbeat ``return_debts`` payload for online devices on this host."""
    rows = (
        db.execute(
            select(DeviceReturnDebt, Device, DeviceLease)
            .join(Device, Device.id == DeviceReturnDebt.device_id)
            .outerjoin(
                DeviceLease,
                (DeviceLease.device_id == Device.id)
                & (DeviceLease.status == LeaseStatus.ACTIVE.value),
            )
            .where(
                Device.host_id == host_id,
                Device.retired_at.is_(None),
                DeviceReturnDebt.state == DEBT_STATE_OPEN,
            )
        )
    ).all()
    # Group by device
    by_device: dict[int, dict[str, Any]] = {}
    for debt, device, lease in rows:
        if not is_debt_lease(lease):
            continue
        spec = OBLIGATION_FAMILIES.get(debt.family)
        if not spec or spec.get("auto_discharge_mode") != AUTO_DISCHARGE_AGENT_DISARM_SCRIPT:
            continue
        bucket = by_device.setdefault(
            device.id,
            {
                "device_id": device.id,
                "serial": device.serial,
                "fencing_token": lease.fencing_token,
                "families": [],
            },
        )
        if debt.family not in bucket["families"]:
            bucket["families"].append(debt.family)
    return enrich_open_debts_with_usbnet_sessions_sync(db, list(by_device.values()))


# ── init (D1.7 / D5.11) ───────────────────────────────────────────────────


def _history_disarm_results_for_job_sync(
    db: Session,
    job: JobInstance,
) -> dict[str, dict[str, Any]]:
    """§3.0.6 / §3.4.1.2: prefer stored disarm_results; else derive from StepTraces.

    Pre-stage-A jobs often have NULL ``disarm_results`` (nullable column, no
    backfill). Successful teardown COMPLETED must map to executed_unverified,
    not incomplete-from-footprint-only.
    """
    results = _normalize_disarm_results(getattr(job, "disarm_results", None))
    if results:
        return results
    traces = list(
        db.execute(select(StepTrace).where(StepTrace.job_id == job.id)).scalars().all()
    )
    derived = derive_disarm_results_from_traces(
        getattr(job, "pipeline_def", None), traces
    )
    return _normalize_disarm_results(derived)


def _history_entry_for_family_sync(
    db: Session,
    *,
    device_id: int,
    family: str,
) -> tuple[JobInstance | None, str | None, dict[str, Any] | None]:
    """D1.7: latest ended job that left a footprint or reported/derived disarm for family.

    Jobs are scanned newest-first by ``ended_at``, so a later successful disarm
    covers older residue, and a later failure is not shadowed by an older success.
    """
    jobs = list(
        db.execute(
            select(JobInstance)
            .where(
                JobInstance.device_id == device_id,
                JobInstance.ended_at.is_not(None),
            )
            .order_by(JobInstance.ended_at.desc(), JobInstance.id.desc())
        ).scalars().all()
    )
    for job in jobs:
        results = _history_disarm_results_for_job_sync(db, job)
        if family in results:
            entry = results[family]
            return job, str(entry.get("result") or "") or None, entry
        footprints = _footprint_families_for_job_sync(db, job)
        if family in footprints:
            # Footprint with neither stored nor derived disarm evidence → incomplete.
            return job, DISARM_RESULT_INCOMPLETE, None
    return None, None, None


def _history_result_for_family_sync(
    db: Session,
    *,
    device_id: int,
    family: str,
) -> tuple[JobInstance | None, str | None]:
    job, result, _entry = _history_entry_for_family_sync(
        db, device_id=device_id, family=family,
    )
    return job, result


def init_device_return_sync(
    db: Session,
    *,
    device_id: int,
    dry_run: bool = True,
) -> dict[str, Any]:
    """One-shot / repeatable stage-B init for a single device (D1.7 / D5.11)."""
    now = _now()
    device = _lock_device_sync(db, device_id)
    if device is None:
        return {"device_id": device_id, "status": "not_found"}
    if device.retired_at is not None:
        return {"device_id": device_id, "status": "retired_skipped"}

    summary: dict[str, Any] = {
        "device_id": device_id,
        "serial": device.serial,
        "families": {},
        "acquired_debt_lease": False,
        "dry_run": dry_run,
    }

    current = dict(device.return_state or {})
    changed = False
    for family in FAMILY_STEPS:
        family_spec = OBLIGATION_FAMILIES.get(family) or {}
        if family_spec.get("aggregate_mode") == AGGREGATE_MODE_EVENT_SCOPED:
            # Event-scoped families (aging-ddr / flash_integrity) only enter
            # return_state through event evidence; stock init must never write
            # unverified entries that would degrade existing V1 standing-6 devices.
            continue
        if family in current and isinstance(current[family], Mapping):
            summary["families"][family] = dict(current[family])
            continue

        if not _family_onboarded(family):
            # Non-onboarded: stock unverified only — never returned (D1.7 / D8.7).
            entry = {
                "state": FAMILY_RETURN_UNVERIFIED,
                "source": RETURN_SOURCE_STOCK,
                "updated_at": now.isoformat(),
            }
            summary["families"][family] = entry
            if not dry_run:
                current[family] = entry
                changed = True
            continue

        hist_job, hist_result, hist_entry = _history_entry_for_family_sync(
            db, device_id=device_id, family=family
        )
        if hist_job is None or not hist_result:
            entry = {
                "state": FAMILY_RETURN_UNVERIFIED,
                "source": RETURN_SOURCE_STOCK,
                "updated_at": now.isoformat(),
            }
            summary["families"][family] = entry
            if not dry_run:
                current[family] = entry
                changed = True
            continue

        step_onboarded = _job_step_onboarded_for_family(hist_job, family, hist_entry)
        family_state = map_disarm_result_to_family_state(
            hist_result, onboarded=step_onboarded
        )
        # Historical jobs lack verified-probe support → never initialize as returned.
        if family_state == FAMILY_RETURN_RETURNED:
            family_state = FAMILY_RETURN_UNVERIFIED
        entry = {
            "state": family_state,
            "source": RETURN_SOURCE_STOCK,
            "updated_at": now.isoformat(),
            "history_job_id": hist_job.id,
            "disarm_result": hist_result,
        }
        summary["families"][family] = entry
        if not dry_run:
            current[family] = entry
            changed = True
            if family_state == FAMILY_RETURN_DEBT:
                _upsert_open_debt_sync(
                    db,
                    device_id=device_id,
                    family=family,
                    source_kind=_SOURCE_KIND_STOCK,
                    source_job_id=hist_job.id,
                    source_fencing_token=None,
                    cause=hist_result,
                    evidence={"history_job_id": hist_job.id, "disarm_result": hist_result},
                    now=now,
                )

    if not dry_run and changed:
        device.return_state = current

    open_rows = _open_debts_sync(db, device_id)
    if not dry_run:
        _recompute_return_state_from_open_debts(device, open_rows, now=now)
        # Refresh summary families from recomputed state.
        for family, entry in dict(device.return_state or {}).items():
            if isinstance(entry, Mapping):
                summary["families"][family] = dict(entry)

    lease = _active_lease_sync(db, device_id)
    needs_debt = bool(open_rows) or any(
        (summary["families"].get(f) or {}).get("state") == FAMILY_RETURN_DEBT
        for f in FAMILY_STEPS
    )
    if needs_debt:
        if lease is None and not dry_run:
            acquired = _acquire_debt_lease_sync(db, device, now=now)
            summary["acquired_debt_lease"] = bool(acquired)
            if acquired is None:
                summary["status"] = "lease_conflict_retry"
                return summary
        elif lease is not None and not is_debt_lease(lease):
            summary["status"] = "occupied_debt_recorded"
            summary["open_debt_count"] = len(open_rows)
            return summary

    summary["status"] = "ok"
    summary["open_debt_count"] = (
        len(_open_debts_sync(db, device_id)) if not dry_run else len(open_rows)
    )
    return summary


def _extract_run_complete_update(trace: StepTrace | None) -> tuple[str | None, dict[str, Any]]:
    if trace is None:
        return None, {}
    err = str(trace.error_message or "").strip() or None
    raw_output = trace.output
    if not raw_output:
        return err, {}
    try:
        parsed = json.loads(raw_output)
    except (TypeError, ValueError, json.JSONDecodeError):
        return err, {}
    if not isinstance(parsed, Mapping):
        return err, {}
    update_fields = parsed.get("update")
    if not isinstance(update_fields, Mapping):
        return err, {}
    if not err and update_fields.get("error_message"):
        err = str(update_fields.get("error_message") or "").strip() or None
    return err, dict(update_fields)


def _merge_terminal_signal_dict(info: dict[str, Any], source_map: Any) -> None:
    if not isinstance(source_map, Mapping):
        return
    for bool_key in (
        "force_abort",
        "unknown_recovered",
        "from_unknown",
        "lease_lost",
        "graceful_shutdown",
        "unverified_shutdown",
        "shutdown_interrupted",
        "clean_failure",
    ):
        if source_map.get(bool_key) is True:
            info[bool_key] = True
    for str_key in ("previous_status", "abort_intensity", "reason", "error_message"):
        raw = source_map.get(str_key)
        if isinstance(raw, str) and raw.strip() and str_key not in info:
            info[str_key] = raw.strip()


def _build_source_job_terminal_info(
    job: JobInstance | None,
    *,
    run_context: Any = None,
    complete_trace: StepTrace | None = None,
    audit_rows: Iterable[AuditLog] = (),
) -> dict[str, Any] | None:
    """Build ``source_job_terminal_info`` aligned with ``_flash_remediation_blocker``."""
    if job is None:
        return None
    info: dict[str, Any] = {"status": str(job.status or "")}
    status_reason = str(getattr(job, "status_reason", None) or "").strip()
    if status_reason:
        info["reason"] = status_reason

    trace_err, trace_update = _extract_run_complete_update(complete_trace)
    if trace_err:
        info["error_message"] = trace_err
    _merge_terminal_signal_dict(info, trace_update)
    _merge_terminal_signal_dict(info, getattr(job, "finishing_guard", None))
    _merge_terminal_signal_dict(info, getattr(job, "report_json", None))

    if effective_abort_force(run_context, job.id, getattr(job, "host_id", None)):
        info["force_abort"] = True
        info["abort_intensity"] = "force"

    disarm_results = getattr(job, "disarm_results", None)
    if isinstance(disarm_results, Mapping):
        for entry in disarm_results.values():
            if not isinstance(entry, Mapping):
                continue
            entry_reason = str(entry.get("reason") or "").strip().lower()
            if "shutdown_" in entry_reason or "graceful_shutdown" in entry_reason:
                info["graceful_shutdown"] = True
            if "lease_lost" in entry_reason:
                info["lease_lost"] = True

    prior_reasons: list[str] = []
    for audit in audit_rows:
        action = str(getattr(audit, "action", "") or "")
        details = getattr(audit, "details", None)
        details_map = details if isinstance(details, Mapping) else {}
        from_status = str(details_map.get("from_status") or "").strip().upper()
        to_status = str(details_map.get("to_status") or "").strip().upper()
        recovered_flag = details_map.get("recovered_from_unknown") is True
        if (
            action
            in (
                "job_running_timeout",
                "patrol_stall_detected",
                "step_trace_stall_detected",
            )
            or from_status == "UNKNOWN"
            or to_status == "UNKNOWN"
            or recovered_flag
        ):
            info["unknown_recovered"] = True
            if (from_status == "UNKNOWN" or recovered_flag) and "previous_status" not in info:
                info["previous_status"] = "UNKNOWN"
        prior_reason = str(details_map.get("prior_status_reason") or "").strip()
        if prior_reason:
            prior_reasons.append(prior_reason.lower())

    reason_candidates = [str(info.get("reason") or "").lower(), *prior_reasons]
    err_lower = str(info.get("error_message") or "").lower()
    if any(
        "unknown" in r
        or r in {"late_completion_recovery", "host_heartbeat_timeout", "lease_expired"}
        for r in reason_candidates
    ):
        info["unknown_recovered"] = True
        info.setdefault("previous_status", "UNKNOWN")
    if (
        any("lease_lost" in r or r == "device_lease_not_held" for r in reason_candidates)
        or "lease_lost" in err_lower
        or err_lower == "device_lease_not_held"
    ):
        info["lease_lost"] = True
    if (
        any(
            "graceful_shutdown" in r
            or r in {"shutdown_atomic_unverified", "shutdown_disarm_window_elapsed"}
            for r in reason_candidates
        )
        or "graceful_shutdown" in err_lower
        or err_lower in {"shutdown_atomic_unverified", "shutdown_disarm_window_elapsed"}
    ):
        info["graceful_shutdown"] = True
    return info


def classify_open_debts_sync(
    db: Session,
    *,
    debts: Iterable[DeviceReturnDebt],
    device: Device | None = None,
) -> dict[int, tuple[str, str | None]]:
    """Batch-classify discharge capability for open debt rows (#4406 U2)."""
    debt_list = list(debts)
    if not debt_list:
        return {}

    devices_by_id: dict[int, Device] = {}
    if device is not None:
        devices_by_id[device.id] = device
    missing_device_ids = sorted({
        int(d.device_id) for d in debt_list if int(d.device_id) not in devices_by_id
    })
    if missing_device_ids:
        for dev in db.execute(
            select(Device).where(Device.id.in_(missing_device_ids))
        ).scalars().all():
            devices_by_id[dev.id] = dev

    job_ids = sorted({
        int(d.source_job_id) for d in debt_list if d.source_job_id is not None
    })
    jobs_by_id: dict[int, JobInstance] = {}
    run_contexts_by_id: dict[int, Any] = {}
    traces_by_job_id: dict[int, StepTrace] = {}
    audits_by_job_id: dict[int, list[AuditLog]] = {}
    if job_ids:
        for job in db.execute(
            select(JobInstance).where(JobInstance.id.in_(job_ids))
        ).scalars().all():
            jobs_by_id[job.id] = job
        run_ids = sorted({
            int(j.plan_run_id) for j in jobs_by_id.values() if j.plan_run_id is not None
        })
        if run_ids:
            for rid, ctx in db.execute(
                select(PlanRun.id, PlanRun.run_context).where(PlanRun.id.in_(run_ids))
            ).all():
                run_contexts_by_id[int(rid)] = ctx
        for tr in db.execute(
            select(StepTrace).where(
                StepTrace.job_id.in_(job_ids),
                StepTrace.step_id == "__job__",
                StepTrace.event_type == "RUN_COMPLETE",
            )
        ).scalars().all():
            traces_by_job_id[int(tr.job_id)] = tr
        for audit in db.execute(
            select(AuditLog).where(
                AuditLog.resource_type.in_(expand_resource_type_filter("job_instance")),
                AuditLog.resource_id.in_([str(jid) for jid in job_ids]),
                AuditLog.action.in_(
                    (
                        "job_terminalized",
                        "job_running_timeout",
                        "patrol_stall_detected",
                        "step_trace_stall_detected",
                    )
                ),
            )
        ).scalars().all():
            if audit.resource_id is not None and str(audit.resource_id).isdigit():
                audits_by_job_id.setdefault(int(audit.resource_id), []).append(audit)

    terminal_info_by_job_id: dict[int, dict[str, Any] | None] = {
        jid: _build_source_job_terminal_info(
            job,
            run_context=run_contexts_by_id.get(job.plan_run_id) if job.plan_run_id else None,
            complete_trace=traces_by_job_id.get(jid),
            audit_rows=audits_by_job_id.get(jid, ()),
        )
        for jid, job in jobs_by_id.items()
    }

    classified: dict[int, tuple[str, str | None]] = {}
    for debt in debt_list:
        dev = devices_by_id.get(int(debt.device_id))
        t_info = (
            terminal_info_by_job_id.get(int(debt.source_job_id))
            if debt.source_job_id is not None
            else None
        )
        classified[debt.id] = classify_debt_discharge_capability(
            debt.family,
            platform=dev.platform if dev is not None else None,
            model=dev.model if dev is not None else None,
            cause=debt.cause,
            source_job_terminal_info=t_info,
            remediation_enabled=False,
        )
    return classified


def refresh_device_return_debt_gauges(db: Session) -> None:
    """Fact producer for ``stp_device_return_debt_*`` (D7.2 / #3723 / #4406 U2).

    Called from ``/metrics`` scrape — queries open debt rows and writes gauges.
    """
    try:
        rows = list(
            db.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.state == DEBT_STATE_OPEN
                )
            ).scalars().all()
        )
        capabilities = classify_open_debts_sync(db, debts=rows)
    except Exception:
        logger.warning("device_return_debt_gauge_refresh_failed", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
        return

    counts: dict[str, int] = {family: 0 for family in OBLIGATION_FAMILIES}
    unknown_count = 0
    stalled_counts: dict[tuple[str, str], int] = {}
    oldest: datetime | None = None
    for row in rows:
        if row.family in counts:
            counts[row.family] += 1
        else:
            unknown_count += 1
        cap, reason = capabilities.get(row.id, (None, None))
        if cap != DISCHARGE_CAPABILITY_AUTO_DISCHARGE:
            stalled_key = (
                str(row.family or "unknown"),
                str(reason or cap or "unknown"),
            )
            stalled_counts[stalled_key] = stalled_counts.get(stalled_key, 0) + 1
        created = row.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if oldest is None or created < oldest:
                oldest = created
    for family, count in counts.items():
        set_device_return_debt_open(family, count)
    set_device_return_debt_open("unknown", unknown_count)
    for (family, reason), count in stalled_counts.items():
        set_device_return_debt_stalled(family, reason, count)
    clear_stale_device_return_debt_stalled(set(stalled_counts))
    if oldest is None:
        set_device_return_debt_oldest_seconds(0.0)
    else:
        age = max(0.0, (_now() - oldest).total_seconds())
        set_device_return_debt_oldest_seconds(age)


# B6 U8: DB adapters for the shared pure policies. No consumer imports
# agent_completion (C5); AsyncSession callers use run_sync for identical reads.
def manifest_package_sha(script_name: str, version: str) -> str | None:
    """Resolve append-only identity, including retired historical versions."""

    try:
        doc = json.loads((Path(__file__).resolve().parents[2] / "tool_manifest.json").read_text())
        versions = doc["tools"][script_name]["versions"]
        return next((v.get("package_sha256") for v in versions if v.get("version") == version), None)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _u8_timestamp(value: Any) -> float | None:
    if not isinstance(value, datetime):
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def guard_owner_valid(db: Session, job: JobInstance, now: datetime, guard: Mapping[str, Any]) -> bool:

    # Columns bypass the ORM identity map: each invocation sees latest committed
    # facts under READ COMMITTED after acquiring the job row lock.
    row = db.execute(select(
        DeviceLease.job_id, DeviceLease.fencing_token, DeviceLease.agent_instance_id,
        DeviceLease.host_id, DeviceLease.lease_type, DeviceLease.expires_at,
        Host.last_heartbeat, Host.boot_id, Host.last_agent_instance_id,
        Device.host_id.label("device_host_id"),
    ).select_from(DeviceLease).join(Host, Host.id == DeviceLease.host_id)
      .join(Device, Device.id == DeviceLease.device_id).where(
        DeviceLease.device_id == job.device_id,
        DeviceLease.status == LeaseStatus.ACTIVE.value,
    )).first()
    stamp = now.timestamp()
    return bool(row and row.boot_id and row.last_agent_instance_id
                and row.job_id == job.id and row.lease_type == LeaseType.JOB.value
                and row.host_id == job.host_id == row.device_host_id
                and row.fencing_token == guard.get("fencing_token")
                and row.agent_instance_id == guard.get("agent_instance_id") == row.last_agent_instance_id
                and row.boot_id == guard.get("boot_id")
                and _u8_timestamp(row.expires_at) is not None and _u8_timestamp(row.expires_at) > stamp
                and _u8_timestamp(row.last_heartbeat) is not None
                and 0 <= stamp - _u8_timestamp(row.last_heartbeat) < HOST_HEARTBEAT_TIMEOUT_SECONDS)


def job_guard_deadline(db: Session, job: JobInstance, now: datetime, *, read_only: bool = False) -> datetime | None:
    """统一 FinishingGuard 入口（ADR-0065 / B12 U1 / #4206 v1.1）。

    双列 A 类权威由 ``coerce_job_finishing_guard`` 裁定：任一列
    ``clock_regressed`` 即不可逆失效；否则按单调 ``seq``/新鲜度取最新收据。
    候选预筛与行锁 CAS 复读共用本函数。
    """
    if job.status != "RUNNING":
        return None
    finishing = getattr(job, "finishing_guard", None)
    legacy = getattr(job, "disarm_guard", None)
    guard = coerce_job_finishing_guard(finishing, legacy)
    if guard is None:
        return None
    stamp_now = now.timestamp()
    last_server = guard.get("last_server_at", stamp_now)
    if type(last_server) not in (int, float):
        last_server = stamp_now

    def _persist_regression(source: Mapping) -> None:
        invalidated = mark_clock_regressed(source)
        # A 类吸收态：两列都落失效，避免另一列仍被读成有效。
        if finishing_kind_of(source) == FINISHING_KIND_TEARDOWN_DISARM:
            job.finishing_guard = invalidated
            wire = as_teardown_disarm_wire(invalidated)
            if isinstance(legacy, Mapping):
                job.disarm_guard = {
                    **legacy,
                    **wire,
                    "reason": "clock_regressed",
                    "guard_invalidated_reason": "clock_regressed",
                }
            else:
                job.disarm_guard = wire
        else:
            job.finishing_guard = invalidated

    if stamp_now < float(last_server):
        if not read_only:
            _persist_regression(guard)
        return None
    if is_clock_regressed(guard):
        if not read_only and finishing_kind_of(guard) == FINISHING_KIND_TEARDOWN_DISARM:
            # Propagate absorbing fail to both columns when only one was marked.
            _persist_regression(guard)
        return None
    owner_payload = guard
    if finishing_kind_of(guard) == FINISHING_KIND_TEARDOWN_DISARM and isinstance(legacy, Mapping):
        # Ownership tokens still live on the B6 wire column for teardown.
        owner_payload = legacy
    stamp = finishing_guard_deadline(
        guard,
        now=stamp_now,
        owner_valid=guard_owner_valid(db, job, now, owner_payload),
        execution_heartbeat_at=_u8_timestamp(job.last_execution_heartbeat_at),
        execution_heartbeat_timeout_seconds=running_heartbeat_timeout_seconds(job),
    )
    return datetime.fromtimestamp(stamp, timezone.utc) if stamp is not None else None


def accept_job_disarm_evidence(
    db: Session, job: JobInstance, evidence: Mapping[str, Any], *,
    host_id: str, agent_instance_id: str, now: datetime, via_coordinator: bool,
) -> dict | None:

    if job.status != "RUNNING" or job.host_id != host_id:
        return None
    if evidence.get("protocol") != 1 or evidence.get("phase") not in ("queue", "execute"):
        return None
    if type(evidence.get("seq")) is not int or evidence["seq"] < 0:
        return None
    guard = job.disarm_guard
    if guard is None:
        host_row = db.execute(select(Host.boot_id).where(Host.id == host_id)).first()
        context = db.execute(select(PlanRun.run_context).where(PlanRun.id == job.plan_run_id)).scalar_one_or_none()
        abort_at, _ = abort_reap_clock(context, job.id, host_id)
        lifecycle = (job.pipeline_def or {}).get("lifecycle") or {}
        steps = lifecycle.get("teardown") or []
        if isinstance(steps, dict):
            steps = steps.get("steps") or []
        if evidence.get("disarm_only") is True:
            # manual_exit path: selected obligations are frozen as a whole.
            footprint = [family_for_footprint_script(script_name_from_step(s))
                         for s in lifecycle.get("init", []) if isinstance(s, dict)]
            steps = select_disarm_steps(steps, [f for f in footprint if f])
        resolved = [{**s, "package_sha256": manifest_package_sha(
            script_name_from_step(s), str(s.get("version") or ""))} for s in steps if isinstance(s, dict)]
        guard = freeze_disarm_guard(
            resolved, now=now.timestamp(), abort_at=_u8_timestamp(abort_at),
            fencing_token=str(evidence.get("fencing_token") or ""), agent_instance_id=agent_instance_id,
        )
        guard["boot_id"] = host_row[0] if host_row else None
    # A same-boot recovery may rotate the valid lease token. Rebind ownership,
    # retaining every frozen deadline, consumed queue second and sequence.
    rebound = {**guard, "fencing_token": str(evidence.get("fencing_token") or ""),
               "agent_instance_id": agent_instance_id}
    if not guard_owner_valid(db, job, now, rebound):
        return None
    guard = rebound
    # No protection budget can be recreated after restart or token rotation.
    guard = receive_disarm_evidence(guard, evidence, now=now.timestamp(), via_coordinator=via_coordinator)
    if guard.get("phase") is None:
        return None
    job.disarm_guard = guard
    flag_modified(job, "updated_at")  # stage evidence is not business progress
    if guard.get("phase") == "execute" and guard.get("progress_seen_at") == now.timestamp():
        # A newly accepted real script PROGRESS also proves the executor is
        # alive. A coordinator heartbeat carrying only an old marker does not.
        job.last_execution_heartbeat_at = now
        job.last_progress_at = now
    return guard


def evaluate_probe_entry(
    device: Device, family: str, entry: Mapping[str, Any], *,
    token_valid: bool, job: JobInstance | None = None,
) -> dict[str, Any]:

    evidence = entry.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    script = str(evidence.get("script_name") or "")
    version = str(evidence.get("script_version") or "")
    if job is not None:
        stages = (job.pipeline_def or {}).get("lifecycle") or {}
        steps = stages.get("teardown") or []
        if isinstance(steps, dict):
            steps = steps.get("steps") or []
        step = next((s for s in steps if isinstance(s, dict)
                     and str(s.get("step_id") or script_name_from_step(s)) == entry.get("step_id")), {})
        script, version = script_name_from_step(step), step_version_of(step)
    return probe_result_policy(
        family, entry, platform=device.platform, model=device.model,
        script_name=script, script_version=version,
        package_sha256=manifest_package_sha(script, version), token_valid=token_valid,
    )


def _probe_audit_details(family: str, entry: Mapping, policy: Mapping, *, entry_point: str,
                         replacement_result: str | None, report_identity: str | None = None) -> dict:
    reports = policy.get("report_ref") or [c.get("report_ref") for c in policy.get("expected", []) if c.get("report_ref")]
    details = {"entry_point": entry_point, "family": family, "reported_result": entry.get("result"),
               "replacement_result": replacement_result,
               "reason": policy.get("reason") or "raw_result_mismatch", "report_ref": reports,
               "raw": dict(entry), "expected": policy.get("expected"), "observed": policy.get("observed")}
    details["report_identity"] = report_identity
    details["report_digest"] = hashlib.sha256(json.dumps(details, sort_keys=True, default=str).encode()).hexdigest()
    return details


def audit_unverified_probe(db: Session, *, resource_id: int, family: str, entry: Mapping, policy: Mapping,
                           entry_point: str, replacement_result: str | None = None,
                           resource_type: str = "device", report_identity: str | None = None) -> None:
    """v1.7.12: one diagnostic row per item; same read-only replay adds none.

    Use the existing audit writer's synchronous equivalent for sync services.
    Independent transaction survives the caller's business rollback on 422.
    Callers serialize on the existing job/device lock before this operation.
    """
    details = _probe_audit_details(family, entry, policy, entry_point=entry_point, replacement_result=replacement_result, report_identity=report_identity)
    # #2778/#2879：写侧 resource_type 必须是规范字面量；#2872：读侧筛选用 expand。
    # discharge/init → device；complete/late → job_instance（与 resource_id 对齐）。
    with Session(bind=db.get_bind()) as diagnostic:
        if resource_type == "job_instance":
            duplicate = diagnostic.execute(select(AuditLog.id).where(
                AuditLog.action == "unverified_probe_result",
                AuditLog.resource_type.in_(expand_resource_type_filter("job_instance")),
                AuditLog.resource_id == str(resource_id),
                AuditLog.details["report_digest"].as_string() == details["report_digest"],
            )).first()
            if not duplicate:
                record_audit(diagnostic, action="unverified_probe_result", resource_type="job_instance",
                             resource_id=resource_id, username="agent", details=details, strict=True)
                diagnostic.commit()
        else:
            duplicate = diagnostic.execute(select(AuditLog.id).where(
                AuditLog.action == "unverified_probe_result",
                AuditLog.resource_type.in_(expand_resource_type_filter("device")),
                AuditLog.resource_id == str(resource_id),
                AuditLog.details["report_digest"].as_string() == details["report_digest"],
            )).first()
            if not duplicate:
                record_audit(diagnostic, action="unverified_probe_result", resource_type="device",
                             resource_id=resource_id, username="agent", details=details, strict=True)
                diagnostic.commit()


async def audit_unverified_probe_async(db: AsyncSession, *, resource_id: int, family: str, entry: Mapping,
                                       policy: Mapping, entry_point: str, resource_type: str = "device") -> None:
    """Async entry uses record_audit_async; same audit/count and replay key."""
    details = _probe_audit_details(family, entry, policy, entry_point=entry_point, replacement_result=None)
    async with AsyncSession(bind=db.bind) as diagnostic:
        if resource_type == "job_instance":
            duplicate = (await diagnostic.execute(select(AuditLog.id).where(
                AuditLog.action == "unverified_probe_result",
                AuditLog.resource_type.in_(expand_resource_type_filter("job_instance")),
                AuditLog.resource_id == str(resource_id),
                AuditLog.details["report_digest"].as_string() == details["report_digest"],
            ))).first()
            if not duplicate:
                await record_audit_async(diagnostic, action="unverified_probe_result", resource_type="job_instance",
                                         resource_id=resource_id, username="agent", details=details)
                await diagnostic.commit()
        else:
            duplicate = (await diagnostic.execute(select(AuditLog.id).where(
                AuditLog.action == "unverified_probe_result",
                AuditLog.resource_type.in_(expand_resource_type_filter("device")),
                AuditLog.resource_id == str(resource_id),
                AuditLog.details["report_digest"].as_string() == details["report_digest"],
            ))).first()
            if not duplicate:
                await record_audit_async(diagnostic, action="unverified_probe_result", resource_type="device",
                                         resource_id=resource_id, username="agent", details=details)
                await diagnostic.commit()


def apply_init_check_sync(
    db: Session, *, job_id: int, fencing_token: str,
    family_results: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """I5: Job → Device → Lease; init never writes terminal job results."""
    job = db.execute(select(JobInstance).where(JobInstance.id == job_id).with_for_update()
                     .execution_options(populate_existing=True)).scalars().first()
    if job is None or job.status != "RUNNING":
        return {"ok": False, "code": "JOB_TOKEN_INVALID"}
    device = _lock_device_sync(db, job.device_id)
    if device is None:
        return {"ok": False, "code": "JOB_TOKEN_INVALID"}
    lease = db.execute(select(DeviceLease).where(
        DeviceLease.device_id == device.id, DeviceLease.status == LeaseStatus.ACTIVE.value,
    ).with_for_update().execution_options(populate_existing=True)).scalars().first()
    now = _now()
    if (lease is None or lease.lease_type != LeaseType.JOB.value or lease.job_id != job.id
            or lease.fencing_token != fencing_token or lease.host_id != job.host_id
            or device.host_id != job.host_id or lease.expires_at <= now or device.retired_at is not None):
        return {"ok": False, "code": "JOB_TOKEN_INVALID"}
    accepted: list[str] = []
    rejected: list[dict] = []
    changed = False
    identity = f"init-job:{job.id}:" + hashlib.sha256(fencing_token.encode()).hexdigest()
    for family, entry in family_results.items():
        decision = check_init_probe_result(db, device, family, entry, token_valid=True, report_identity=identity)
        if decision["status_code"] == 422:
            rejected.append(decision)
            continue
        result = str(entry["result"])
        if result in _DEBT_CAUSES:
            replayed_debt = db.execute(select(DeviceReturnDebt.id).where(
                DeviceReturnDebt.device_id == device.id, DeviceReturnDebt.family == family,
                DeviceReturnDebt.source_kind == _SOURCE_KIND_JOB, DeviceReturnDebt.source_job_id == job.id,
                DeviceReturnDebt.source_fencing_token == fencing_token, DeviceReturnDebt.state == DEBT_STATE_CLOSED,
                DeviceReturnDebt.cause == "init_check:" + result, DeviceReturnDebt.evidence == dict(entry),
            )).scalars().first()
            if replayed_debt is not None:
                accepted.append(family)
                continue
        state = map_disarm_result_to_family_state(result, onboarded=_family_onboarded(family))
        changed = True
        _set_family_return_state(device, family, state=state, source=RETURN_SOURCE_INIT_CHECK,
                                 now=now, extra={"job_id": job.id, "disarm_result": result})
        if result == DISARM_RESULT_CONFIRMED:
            _close_family_debts_sync(db, device_id=device.id, families=[family],
                                     closed_reason=DEBT_CLOSE_DISCHARGED, now=now)
        elif state == FAMILY_RETURN_DEBT:
            _upsert_open_debt_sync(db, device_id=device.id, family=family,
                source_kind=_SOURCE_KIND_JOB, source_job_id=job.id, source_fencing_token=fencing_token,
                cause="init_check:" + result, evidence=entry, now=now)
        accepted.append(family)
    if changed:
        db.flush()
        _recompute_return_state_from_open_debts(device, _open_debts_sync(db, device.id), now=now)
    return {"ok": True, "accepted_families": accepted, "rejected_families": rejected,
            "open_debt_count": len(_open_debts_sync(db, device.id))}


def check_init_probe_result(db: Session, device: Device, family: str, entry: Mapping, *,
                            token_valid: bool, report_identity: str | None = None) -> dict:
    """Shared init behavior only; U4 supplies the real token-protected caller."""
    if not token_valid:
        return {"status_code": 409, "code": "DEBT_TOKEN_INVALID"}
    policy = evaluate_probe_entry(device, family, entry, token_valid=token_valid)
    decision = probe_entry_response(family, entry, policy, entry_point="init_check")
    if decision["status_code"] == 422:
        audit_unverified_probe(db, resource_id=device.id, family=family, entry=entry, policy=policy,
                               entry_point="init_check", report_identity=report_identity)
    return decision


def verify_job_results(
    db: Session, job: JobInstance, reported: Mapping[str, Mapping[str, Any]],
    derived: Mapping[str, Mapping[str, Any]], *, token_valid: bool,
) -> dict[str, dict]:

    results = {f: dict(e) for f, e in derived.items()}
    if not reported:
        return results
    device = db.execute(select(Device).where(Device.id == job.device_id)
                        .execution_options(populate_existing=True)).scalars().one()
    for family, entry in reported.items():
        if family not in FAMILY_STEPS:
            continue
        current = dict(entry)
        if current.get("exit_code") in PLATFORM_INTERRUPTED_EXIT_CODES:
            current["result"] = DISARM_RESULT_INCOMPLETE
        else:
            policy = evaluate_probe_entry(device, family, current, token_valid=token_valid, job=job)
            if probe_entry_response(family, current, policy, entry_point="complete")["use_trace"]:
                replacement = dict(derived.get(family) or {"result": DISARM_RESULT_NOT_EXECUTED})
                audit_unverified_probe(db, resource_id=job.id, family=family, entry=current, policy=policy,
                                       entry_point="complete", replacement_result=replacement["result"], resource_type="job_instance")
                current = replacement
            elif policy["trusted"]:
                current["result"] = policy["result"]
            # Non-privileged values carry evidence but do not close a debt.
        results[family] = current
    return results
