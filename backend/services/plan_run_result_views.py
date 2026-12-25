"""PlanRun DLE / 用例结果读侧装配（#1520：log-events + test-case-results）。

查询已在 ``device_log_event`` / ``case_result_ingest``；本模块只做 Out 装配。
"""

from __future__ import annotations

from typing import Any, Optional

from sqlalchemy.orm import Session

from backend.agent.contracts.uniview_info import (
    UNIVIEW_INFO_FILENAME,
    UNIVIEW_INFO_LEGACY_FILENAME,
    summarize_unievent_info_text,
)
from backend.api.schemas.case_result import (
    TestCaseResultOut,
    TestCaseResultSummary,
    TestCaseResultsPayload,
)
from backend.api.schemas.plan_run import PlanRunLogEventOut, PlanRunLogEventsOut
from backend.core.artifact_paths import (
    ArtifactPathError,
    get_local_artifact_roots,
    resolve_local_artifact_path,
)
from backend.models.job import JobInstance
from backend.services import issue_fact_store as facts
from backend.services.case_result_ingest import list_plan_run_test_case_results
from backend.services.device_log_event import (
    list_plan_run_device_log_event_platforms,
    list_plan_run_device_log_events,
)
from backend.services.plan_run_read_common import iso


def _read_dle_uniview_summary(
    event_type: Optional[str],
    remote_path: Optional[str],
    cache: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """#4469：仅对白名单存储根内的 UNIVIEW DLE 目录只读解析 unievent_info 精简摘要。"""
    if str(event_type or "").strip().upper() != "UNIVIEW":
        return {}
    raw_path = (remote_path or "").strip()
    if not raw_path:
        return {}
    if raw_path in cache:
        return cache[raw_path]

    parsed: dict[str, Any] = {}
    try:
        resolved = resolve_local_artifact_path(raw_path, must_exist=False)
        # #4609-2：路径不存在时不得上浮到父目录（白名单根未挂载时会越出 allowlist
        # 一级）；entry_dir 亦须复检仍在白名单存储根内。
        if resolved.exists():
            entry_dir = resolved if resolved.is_dir() else resolved.parent
            allowed_roots = get_local_artifact_roots()
            if (
                entry_dir.is_dir()
                and any(entry_dir.is_relative_to(root) for root in allowed_roots)
            ):
                for name in (UNIVIEW_INFO_FILENAME, UNIVIEW_INFO_LEGACY_FILENAME):
                    info_path = entry_dir / name
                    if not info_path.is_file():
                        continue
                    text_content = info_path.read_text(encoding="utf-8", errors="replace")
                    parsed = summarize_unievent_info_text(text_content)
                    break
    except (ArtifactPathError, OSError):
        parsed = {}

    cache[raw_path] = parsed
    return parsed


def build_plan_run_log_events(
    db: Session,
    run_id: int,
    *,
    skip: int = 0,
    limit: int = 100,
    state: Optional[str] = None,
    platform: Optional[str] = None,
) -> PlanRunLogEventsOut:
    rows, total = list_plan_run_device_log_events(
        db,
        run_id,
        skip=skip,
        limit=limit,
        state=state,
        platform=platform,
    )
    verified = facts.list_verified_publication_dle_ids(
        db, plan_run_id=run_id, dle_ids=[row.id for row in rows],
    )
    summary_cache: dict[str, dict[str, Any]] = {}
    items = []
    for row in rows:
        uv_summary = _read_dle_uniview_summary(row.event_type, row.remote_path, summary_cache)
        items.append(
            PlanRunLogEventOut(
                id=str(row.id),
                serial=row.serial,
                platform=row.platform,
                event_type=row.event_type,
                event_subtype=row.event_subtype,
                state=row.state,
                local_path=row.local_path,
                remote_path=row.remote_path,
                detected_at=iso(row.detected_at) or "",
                device_timestamp=iso(row.device_timestamp),
                job_id=row.job_id,
                host_id=row.host_id,
                signal_seq_no=row.signal_seq_no,
                delivery_evidence=str(row.id) in verified,
                event_summary=uv_summary.get("event_summary"),
                pwroff_reason=uv_summary.get("pwroff_reason"),
                reboot_reason=uv_summary.get("reboot_reason"),
                kick_datetime=uv_summary.get("kick_datetime"),
                hint_category=uv_summary.get("hint_category"),
            )
        )
    return PlanRunLogEventsOut(
        plan_run_id=run_id,
        total=total,
        items=items,
        # #2288：平台全集单独取——不受本次 `platform`/`limit` 影响。
        platforms=list_plan_run_device_log_event_platforms(db, run_id, state=state),
    )


def build_plan_run_test_case_results(
    db: Session,
    run_id: int,
    *,
    skip: int = 0,
    limit: int = 500,
    status: Optional[str] = None,
) -> TestCaseResultsPayload:
    rows, total, summary_counts = list_plan_run_test_case_results(
        db, run_id, status=status, skip=skip, limit=limit,
    )
    job_ids = {row.job_id for row in rows}
    jobs_by_id: dict[int, JobInstance] = {}
    if job_ids:
        jobs_by_id = {
            j.id: j
            for j in db.query(JobInstance).filter(JobInstance.id.in_(job_ids)).all()
        }
    items = []
    for row in rows:
        job = jobs_by_id.get(row.job_id)
        items.append(TestCaseResultOut(
            id=row.id,
            plan_run_id=row.plan_run_id,
            job_id=row.job_id,
            suite_id=row.suite_id,
            case_id=row.case_id,
            case_name=row.case_name,
            status=row.status,
            detail=row.detail,
            artifact_uri=row.artifact_uri,
            run_dir=row.run_dir,
            created_at=row.created_at,
            device_id=job.device_id if job else None,
            host_id=str(job.host_id) if job and job.host_id is not None else None,
        ))
    return TestCaseResultsPayload(
        items=items,
        total=total,
        summary=TestCaseResultSummary(**summary_counts),
    )
