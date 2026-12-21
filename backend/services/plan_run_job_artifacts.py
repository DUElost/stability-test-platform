"""PlanRun Job 产物列表（#1520 垂直切片：GET .../jobs/{id}/artifacts）。

下载仍走 ``job_artifact_download.build_artifact_download_response``（路由薄壳）。
"""

from __future__ import annotations

import re

from backend.services.errors import NotFound
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.api.schemas.plan_run import PlanRunJobArtifactOut
from backend.models.job import JobArtifact, JobInstance
from backend.services.plan_run_read_common import iso

_LEADING_TS_PREFIX_RE = re.compile(r"^(?:\d+_)+")
_AEE_ARTIFACT_TYPES = frozenset({"aee_crash", "vendor_aee_crash"})
_VALID_AEE_ARTIFACT_PREFIXES = ("db.", "bugreport")


def is_non_issue_aee_artifact_filename(filename: str | None) -> bool:
    """判断 AEE 产物文件名是否非真实崩溃条目（历史遗留的伴生/日志噪声文件）。

    真实 AEE 崩溃条目（剥离前导时间戳前缀后）统一以 ``db.`` 开头，同时放行
    ``bugreport*``；其余伴生文件（如 ``slog``、``slog_bak``、``aee.lck``、
    ``db_history``、``file_tree.txt``、``SWT_JBT_TRACES`` 等）一律过滤。
    """
    if not filename:
        return False
    base = filename.rsplit("/", 1)[-1].strip()
    if not base:
        return False
    normalized = _LEADING_TS_PREFIX_RE.sub("", base).lower()
    if not normalized:
        return False
    return not normalized.startswith(_VALID_AEE_ARTIFACT_PREFIXES)


def list_plan_run_job_artifacts(
    db: Session,
    run_id: int,
    job_id: int,
) -> list[PlanRunJobArtifactOut]:
    job = db.get(JobInstance, job_id)
    if job is None or job.plan_run_id != run_id:
        raise NotFound("job not found in this plan run")

    artifacts = db.execute(
        select(JobArtifact).where(JobArtifact.job_id == job_id)
    ).scalars().all()
    results: list[PlanRunJobArtifactOut] = []
    for a in artifacts:
        filename = a.storage_uri.rsplit("/", 1)[-1] if a.storage_uri else None
        if a.artifact_type in _AEE_ARTIFACT_TYPES and is_non_issue_aee_artifact_filename(
            filename
        ):
            continue
        results.append(
            PlanRunJobArtifactOut(
                id=a.id,
                job_id=a.job_id,
                filename=filename,
                artifact_type=a.artifact_type,
                size_bytes=a.size_bytes,
                checksum=a.checksum,
                created_at=iso(a.created_at),
            )
        )
    return results
