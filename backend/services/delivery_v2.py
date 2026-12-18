"""V2 根任务树三维结束投影与双平台统一 JIRA 交付引擎（A 段冻结预览，ADR-0077 D1/D2）。

职责边界：
- 只读三维投影：以 root_plan_run_id 展开主/子 PlanRun，输出执行态
  （RUNNING / FINISHING / SETTLED）、日志收敛态（COLLECTING / CONVERGING /
  CONVERGED / CONVERGED_WITH_GAPS）与交付态（NOT_READY / READY /
  PENDING_EXPORT / EXPORTED），绝不改写 PlanRun.status（ADR-0048 三态定义不变）；
- 强门禁：执行未定型或日志未收敛（或存在显性缺口）时，无显式
  confirm_known_gaps=true 必须硬拒绝冻结预览（#4395），确认后缺口清单原样写入
  manifest.json 与复核工作簿封面，不得包装为无问题（#3316）；
- 双平台统一 JIRA 交付引擎：入口统一为 root_plan_run_id（同时兼容单个
  plan_run_id 自动解析所属根树），取消手工 plan_run_ids <= 20 限制（#4299）；
  直接读取 PostgreSQL 实时去重事实表 v2_log_occurrence 与长期事实表，按
  平台 x software build_version 拆分交付切片，不跨 Build 混并统计；
- A 段冻结预览包恒标 PENDING_EXPORT，落盘受控目录 _meta/handoff/<package_id>/：
  不可变 manifest.json（含 manifest_sha256）、标准 15 列预览 .xls（Path 列写显式
  PENDING_EXPORT:// 占位）与多页签人工复核工作簿；
- 全部数据库访问严格异步（AsyncSession；零同步 SessionLocal / Depends(get_db)），
  遵循 ADR-0074 D2 与 check_sync_db_ratchet.py；不导入 fastapi/starlette（C2 分层）。
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Any, Mapping, Optional, Sequence
import uuid

from sqlalchemy import case, distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
import xlwt

from backend.core.storage_root import resolve_shared_storage_root
from backend.models.delivery_v2 import V2DeliveryPackage
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan_run import PlanRun, PlanRunHost
from backend.services.audit_writer import record_audit_async
from backend.services.jira_handoff_identity import (
    FORM_COLUMNS,
    classify_issue_baseline,
    safe_xls_cell,
)

logger = logging.getLogger(__name__)

# ── 三维投影状态枚举（ADR-0077 D1）────────────────────────────────────────────

EXECUTION_STATE_RUNNING = "RUNNING"
EXECUTION_STATE_FINISHING = "FINISHING"
EXECUTION_STATE_SETTLED = "SETTLED"

LOG_STATE_COLLECTING = "COLLECTING"
LOG_STATE_CONVERGING = "CONVERGING"
LOG_STATE_CONVERGED = "CONVERGED"
LOG_STATE_CONVERGED_WITH_GAPS = "CONVERGED_WITH_GAPS"

DELIVERY_STATE_NOT_READY = "NOT_READY"
DELIVERY_STATE_READY = "READY"
DELIVERY_STATE_PENDING_EXPORT = "PENDING_EXPORT"
DELIVERY_STATE_EXPORTED = "EXPORTED"

PACKAGE_STATUS_PENDING_EXPORT = "PENDING_EXPORT"
PACKAGE_STATUS_EXPORTED = "EXPORTED"

V2_DELIVERY_MANIFEST_SCHEMA = "stp.v2_delivery_manifest"
V2_DELIVERY_MANIFEST_SCHEMA_VERSION = "1.0"

_PACKAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$")
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PENDING_EXPORT_PATH_PREFIX = "PENDING_EXPORT://"
_FILE_READ_NOFOLLOW_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
_MAX_XLS_TEXT_LEN = 32000

_TERMINAL_JOB_STATUSES = frozenset({
    JobStatus.COMPLETED.value,
    JobStatus.FAILED.value,
    JobStatus.ABORTED.value,
})
_TERMINAL_RUN_STATUSES = frozenset({
    PlanRunStatus.SUCCESS.value,
    PlanRunStatus.PARTIAL_SUCCESS.value,
    PlanRunStatus.FAILED.value,
})
_SUPPORTED_DELIVERY_PLATFORMS = frozenset({"mtk", "unisoc"})
_UPLOAD_STATE_GRANTED = "GRANTED"
_UPLOAD_STATE_VERIFIED = "VERIFIED"

_RISK_LABEL_TO_RANK = {"S": 3, "A": 2, "B": 1, "UNKNOWN": 0}
_IN_PROGRESS_GAP_CODES = frozenset({
    "stream_watermark_behind",
    "stream_count_mismatch",
    "representative_upload_pending",
})
_SUPPORTED_ARTIFACT_KINDS = {
    "manifest": "manifest",
    "preview_xls": "preview_xls",
    "review_workbook": "review_workbook",
}
_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


class DeliveryV2Error(Exception):
    """V2 交付引擎结构化异常；路由层翻译为统一 HTTP 错误响应。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.payload = payload


# ── 基础工具 ──────────────────────────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    value = _as_utc(dt)
    return value.isoformat() if value is not None else None


def _fmt_time(dt: Optional[datetime]) -> str:
    value = _as_utc(dt)
    if value is None:
        return ""
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _status_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _normalize_platform(raw: Any) -> str:
    return str(raw or "").strip().lower() or "unspecified"


def _risk_label_to_rank(label: Any) -> int:
    return _RISK_LABEL_TO_RANK.get(str(label or "UNKNOWN").strip().upper(), 0)


def _rank_to_risk_label(rank: Any) -> str:
    mapping = {3: "S", 2: "A", 1: "B", 0: "UNKNOWN"}
    return mapping.get(int(rank or 0), "UNKNOWN")


def _safe_segment(raw: Any, fallback: str, *, max_len: int = 120) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(raw or "").strip()).strip("._-")
    if not cleaned or cleaned in (".", ".."):
        cleaned = fallback
    return cleaned[:max_len]


def _build_release_slug(build_version: str) -> str:
    base = _safe_segment(build_version, "missing_build", max_len=72)
    digest = hashlib.sha256(str(build_version or "").encode("utf-8")).hexdigest()
    return f"{base}_{digest[:8]}"


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return (text + "\n").encode("utf-8")


def compute_manifest_sha256(manifest_without_digest: Mapping[str, Any]) -> str:
    """对去除 manifest_sha256 字段的规范化 manifest 载荷求 sha256。"""
    clean = {k: v for k, v in manifest_without_digest.items() if k != "manifest_sha256"}
    return hashlib.sha256(_canonical_json_bytes(clean)).hexdigest()


def _gap(
    code: str,
    scope: str,
    detail: str,
    **extra: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "scope": scope, "detail": detail}
    entry.update(extra)
    return entry


def _xls_cell(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_XLS_TEXT_LEN:
        value = value[:_MAX_XLS_TEXT_LEN]
    return safe_xls_cell(value)


def _atomic_write_bytes(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="wb",
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    )
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return hashlib.sha256(data).hexdigest()


# ── 根任务树解析 ──────────────────────────────────────────────────────────────


async def _load_root_and_tree(
    session: AsyncSession,
    *,
    root_plan_run_id: Optional[int],
    plan_run_id: Optional[int],
) -> tuple[PlanRun, list[PlanRun]]:
    if (root_plan_run_id is None) == (plan_run_id is None):
        raise DeliveryV2Error(
            400,
            "delivery_scope_invalid",
            "exactly one of root_plan_run_id or plan_run_id is required",
        )
    if plan_run_id is not None:
        anchor = await session.get(PlanRun, int(plan_run_id))
        if anchor is None:
            raise DeliveryV2Error(
                404,
                "delivery_plan_run_not_found",
                f"PlanRun {plan_run_id} not found",
            )
        root_id = int(anchor.root_plan_run_id or anchor.id)
    else:
        candidate = await session.get(PlanRun, int(root_plan_run_id))  # type: ignore[arg-type]
        if candidate is None:
            raise DeliveryV2Error(
                404,
                "delivery_plan_run_not_found",
                f"PlanRun {root_plan_run_id} not found",
            )
        root_id = int(candidate.root_plan_run_id or candidate.id)

    root = await session.get(PlanRun, root_id)
    if root is None:
        raise DeliveryV2Error(
            404,
            "delivery_root_plan_run_not_found",
            f"root PlanRun {root_id} not found",
        )
    res = await session.execute(
        select(PlanRun)
        .where(or_(PlanRun.id == root_id, PlanRun.root_plan_run_id == root_id))
        .order_by(PlanRun.id.asc())
    )
    rows = list(res.scalars().all())
    by_id = {int(r.id): r for r in rows}
    by_id.setdefault(int(root.id), root)
    tree = list(by_id.values())

    by_parent: dict[Optional[int], list[PlanRun]] = {}
    for run in tree:
        by_parent.setdefault(run.parent_plan_run_id, []).append(run)
    for kids in by_parent.values():
        kids.sort(key=lambda r: (r.chain_index or 0, r.id))
    ordered: list[PlanRun] = []
    stack = list(by_parent.get(None, [])) or [root]
    seen: set[int] = set()
    while stack:
        node = stack.pop(0)
        if int(node.id) in seen:
            continue
        seen.add(int(node.id))
        ordered.append(node)
        stack.extend(by_parent.get(node.id, []))
    for run in sorted(tree, key=lambda r: int(r.id)):
        if int(run.id) not in seen:
            ordered.append(run)
    return root, ordered


# ── 只读三维投影 ──────────────────────────────────────────────────────────────


def _package_summary(row: V2DeliveryPackage) -> dict[str, Any]:
    return {
        "package_id": row.package_id,
        "root_plan_run_id": int(row.root_plan_run_id),
        "status": row.status,
        "execution_state": row.execution_state,
        "log_convergence_state": row.log_convergence_state,
        "confirm_known_gaps": bool(row.confirm_known_gaps),
        "gap_count": len(row.gaps_json or []),
        "slice_count": int(row.slice_count or 0),
        "issue_count_total": int(row.issue_count_total or 0),
        "manifest_sha256": row.manifest_sha256,
        "created_at": _iso(row.created_at),
        "created_by": row.created_by,
        "exported_at": _iso(row.exported_at),
    }


async def _collect_projection(
    session: AsyncSession,
    root: PlanRun,
    runs: Sequence[PlanRun],
    *,
    now: datetime,
) -> dict[str, Any]:
    root_id = int(root.id)
    run_ids = [int(r.id) for r in runs]

    # 1) 作业事实（含设备串号与所属主机）
    job_res = await session.execute(
        select(
            JobInstance.id,
            JobInstance.plan_run_id,
            JobInstance.host_id,
            JobInstance.status,
            JobInstance.device_id,
            Device.serial.label("serial"),
            Device.host_id.label("device_host_id"),
        )
        .outerjoin(Device, Device.id == JobInstance.device_id)
        .where(JobInstance.plan_run_id.in_(run_ids))
        .order_by(JobInstance.id.asc())
    )
    job_rows = [dict(r) for r in job_res.mappings().all()]
    job_ids = [int(r["id"]) for r in job_rows]
    job_by_id = {int(r["id"]): r for r in job_rows}

    def _job_host(row: Mapping[str, Any]) -> str:
        return str(row.get("host_id") or row.get("device_host_id") or "").strip()

    # 2) 期望主机（PlanRunHost 派发快照 + 实际 Job 主机）
    expected_hosts: set[str] = set()
    for row in job_rows:
        host = _job_host(row)
        if host:
            expected_hosts.add(host)
    if run_ids:
        host_res = await session.execute(
            select(PlanRunHost.host_id).where(PlanRunHost.plan_run_id.in_(run_ids))
        )
        for host in host_res.scalars().all():
            cleaned = str(host or "").strip()
            if cleaned:
                expected_hosts.add(cleaned)

    # 3) V2 日志流状态行
    state_conditions = [V2JobStreamState.plan_run_id.in_(run_ids)]
    if job_ids:
        state_conditions.append(V2JobStreamState.job_id.in_(job_ids))
    state_res = await session.execute(
        select(V2JobStreamState).where(or_(*state_conditions))
    )
    states = list(state_res.scalars().all())
    states_by_job: dict[int, V2JobStreamState] = {}
    job_id_set = set(job_ids)
    for st in states:
        jid = int(st.job_id)
        if jid in job_id_set:
            states_by_job[jid] = st

    # 4) 实时去重事实聚合（平台 x Build x 问题签名）
    occ_scope = or_(
        V2LogOccurrence.root_plan_run_id == root_id,
        V2LogOccurrence.plan_run_id.in_(run_ids),
    )
    risk_case = case(
        (func.upper(V2LogOccurrence.risk_level) == "S", 3),
        (func.upper(V2LogOccurrence.risk_level) == "A", 2),
        (func.upper(V2LogOccurrence.risk_level) == "B", 1),
        else_=0,
    )
    verified_flag = case(
        (V2LogOccurrence.upload_state == _UPLOAD_STATE_VERIFIED, 1),
        else_=0,
    )
    granted_rep_flag = case(
        (
            (V2LogOccurrence.is_representative.is_(True))
            & (V2LogOccurrence.upload_state == _UPLOAD_STATE_GRANTED),
            1,
        ),
        else_=0,
    )
    missing_build_flag = case(
        (
            or_(
                V2LogOccurrence.build_version_missing.is_(True),
                func.coalesce(V2LogOccurrence.build_version, "") == "",
            ),
            1,
        ),
        else_=0,
    )
    group_res = await session.execute(
        select(
            V2LogOccurrence.platform.label("platform"),
            V2LogOccurrence.build_version.label("build_version"),
            V2LogOccurrence.issue_signature_id.label("issue_signature_id"),
            func.count().label("occurrence_count"),
            func.count(distinct(V2LogOccurrence.device_serial)).label("device_count"),
            func.max(risk_case).label("max_risk_rank"),
            func.sum(verified_flag).label("verified_count"),
            func.sum(granted_rep_flag).label("granted_rep_count"),
            func.max(missing_build_flag).label("build_missing_flag"),
        )
        .where(occ_scope)
        .group_by(
            V2LogOccurrence.platform,
            V2LogOccurrence.build_version,
            V2LogOccurrence.issue_signature_id,
        )
    )
    group_rows = [dict(r) for r in group_res.mappings().all()]

    slice_res = await session.execute(
        select(
            V2LogOccurrence.platform.label("platform"),
            V2LogOccurrence.build_version.label("build_version"),
            func.count().label("occurrence_count"),
            func.count(distinct(V2LogOccurrence.device_serial)).label("device_count"),
            func.count(distinct(V2LogOccurrence.issue_signature_id)).label("issue_count"),
            func.max(missing_build_flag).label("build_missing_flag"),
        )
        .where(occ_scope)
        .group_by(V2LogOccurrence.platform, V2LogOccurrence.build_version)
    )
    slice_rows = [dict(r) for r in slice_res.mappings().all()]

    # ── 执行态与执行缺口 ───────────────────────────────────────────────────────
    execution_gaps: list[dict[str, Any]] = []
    active_job_ids: list[int] = []
    pending_effect_run_ids: list[int] = []
    runs_terminal = 0
    for run in runs:
        run_status = _status_value(run.status)
        if run_status in _TERMINAL_RUN_STATUSES:
            runs_terminal += 1
            if run.terminal_effects_state == "pending":
                pending_effect_run_ids.append(int(run.id))
                execution_gaps.append(_gap(
                    "terminal_effects_pending",
                    f"plan_run:{int(run.id)}",
                    "terminal effects state is pending",
                    plan_run_id=int(run.id),
                ))
        else:
            execution_gaps.append(_gap(
                "run_not_terminal",
                f"plan_run:{int(run.id)}",
                f"status={run_status}",
                plan_run_id=int(run.id),
                status=run_status,
            ))

    terminal_job_rows: list[dict[str, Any]] = []
    for row in job_rows:
        status = _status_value(row["status"])
        if status in _TERMINAL_JOB_STATUSES:
            terminal_job_rows.append(row)
        else:
            active_job_ids.append(int(row["id"]))
    if active_job_ids:
        sample = active_job_ids[:50]
        execution_gaps.append(_gap(
            "jobs_not_terminal",
            f"root_plan_run:{root_id}",
            f"{len(active_job_ids)} job(s) not terminal"
            + (f" (sample: {sample})" if active_job_ids else ""),
            count=len(active_job_ids),
            job_ids=sample,
            job_ids_truncated=len(active_job_ids) > 50,
        ))

    has_active_runs = any(
        _status_value(run.status) not in _TERMINAL_RUN_STATUSES for run in runs
    )
    has_active_jobs = bool(active_job_ids)
    if has_active_runs or has_active_jobs:
        execution_state = EXECUTION_STATE_RUNNING
    elif pending_effect_run_ids:
        execution_state = EXECUTION_STATE_FINISHING
    else:
        execution_state = EXECUTION_STATE_SETTLED

    # ── 日志收敛态与日志缺口 ───────────────────────────────────────────────────
    log_gaps: list[dict[str, Any]] = []
    in_progress_log = False

    hosts_with_state: set[str] = set()
    for jid, st in states_by_job.items():
        host = str(st.host_id or "").strip()
        if not host:
            job_row = job_by_id.get(jid)
            host = _job_host(job_row) if job_row else ""
        if host:
            hosts_with_state.add(host)
    missing_hosts = sorted(h for h in expected_hosts if h not in hosts_with_state)
    for host in missing_hosts:
        log_gaps.append(_gap(
            "host_not_collected",
            f"host:{host}",
            "expected host has no V2 log stream state",
            host_id=host,
        ))

    jobs_with_stream_state = 0
    stream_converged_jobs = 0
    for row in terminal_job_rows:
        jid = int(row["id"])
        host = _job_host(row)
        serial = str(row.get("serial") or "").strip()
        st = states_by_job.get(jid)
        if st is None:
            log_gaps.append(_gap(
                "stream_state_missing",
                f"job:{jid}",
                f"host={host} serial={serial}",
                job_id=jid,
                host_id=host,
                device_serial=serial,
            ))
            continue
        jobs_with_stream_state += 1
        aligned = True
        final_seq = st.log_stream_final_seq
        if final_seq is None:
            log_gaps.append(_gap(
                "log_stream_final_seq_missing",
                f"job:{jid}",
                "terminal job has not declared log_stream_final_seq",
                job_id=jid,
            ))
            aligned = False
        else:
            if st.log_stream_complete is not True:
                log_gaps.append(_gap(
                    "log_stream_incomplete",
                    f"job:{jid}",
                    "log_stream_complete is not true at terminal boundary",
                    job_id=jid,
                ))
                aligned = False
            max_seq = int(st.max_received_seq or 0)
            final_seq_int = int(final_seq)
            if max_seq < final_seq_int:
                log_gaps.append(_gap(
                    "stream_watermark_behind",
                    f"job:{jid}",
                    f"max_received_seq={max_seq} < log_stream_final_seq={final_seq_int}",
                    job_id=jid,
                ))
                in_progress_log = True
                aligned = False
            received_count = int(st.received_occurrence_count or 0)
            expected_count = int(st.log_occurrence_count or 0)
            if received_count != expected_count:
                log_gaps.append(_gap(
                    "stream_count_mismatch",
                    f"job:{jid}",
                    f"received_occurrence_count={received_count} != log_occurrence_count={expected_count}",
                    job_id=jid,
                ))
                in_progress_log = True
                aligned = False
        health_status = str(st.collector_health_status or "").strip().upper()
        alert_active = bool(st.health_alert_active)
        if alert_active or health_status != "OK":
            log_gaps.append(_gap(
                "collector_health_unresolved",
                f"job:{jid}",
                f"collector_health_status={health_status or 'UNSPECIFIED'} alert_active={alert_active}",
                job_id=jid,
                status=health_status or "UNSPECIFIED",
                alert_active=alert_active,
            ))
            aligned = False
        if aligned:
            stream_converged_jobs += 1

    group_total = len(group_rows)
    verified_groups = 0
    pending_groups = 0
    missing_groups = 0
    sorted_groups = sorted(
        group_rows,
        key=lambda r: (
            _normalize_platform(r.get("platform")),
            str(r.get("build_version") or ""),
            int(r.get("issue_signature_id") or 0),
        ),
    )
    for row in sorted_groups:
        platform_norm = _normalize_platform(row.get("platform"))
        build = str(row.get("build_version") or "")
        sig_id = int(row.get("issue_signature_id") or 0)
        verified_count = int(row.get("verified_count") or 0)
        granted_count = int(row.get("granted_rep_count") or 0)
        if verified_count > 0:
            verified_groups += 1
            continue
        scope = f"group:{platform_norm}:{build or '<missing>'}:{sig_id}"
        if granted_count > 0:
            pending_groups += 1
            in_progress_log = True
            log_gaps.append(_gap(
                "representative_upload_pending",
                scope,
                "representative upload grant active but not yet verified",
                platform=platform_norm,
                build_version=build,
                issue_signature_id=sig_id,
            ))
        else:
            missing_groups += 1
            log_gaps.append(_gap(
                "representative_not_verified",
                scope,
                "no verified representative evidence for issue group",
                platform=platform_norm,
                build_version=build,
                issue_signature_id=sig_id,
            ))

    sorted_slices = sorted(
        slice_rows,
        key=lambda r: (
            _normalize_platform(r.get("platform")),
            str(r.get("build_version") or ""),
        ),
    )
    total_occurrences = 0
    build_missing_occurrences = 0
    slices_summary: list[dict[str, Any]] = []
    for row in sorted_slices:
        platform_norm = _normalize_platform(row.get("platform"))
        build = str(row.get("build_version") or "")
        occ_count = int(row.get("occurrence_count") or 0)
        total_occurrences += occ_count
        missing_flag = int(row.get("build_missing_flag") or 0) > 0
        if missing_flag:
            build_missing_occurrences += occ_count
            log_gaps.append(_gap(
                "build_version_missing",
                f"slice:{platform_norm}:{build or '<missing>'}",
                f"{occ_count} occurrence(s) lack a validated build_version",
                platform=platform_norm,
                build_version="",
                occurrence_count=occ_count,
            ))
        if platform_norm not in _SUPPORTED_DELIVERY_PLATFORMS:
            log_gaps.append(_gap(
                "unsupported_platform",
                f"slice:{platform_norm}:{build or '<missing>'}",
                f"platform={platform_norm} is not one of mtk/unisoc",
                platform=platform_norm,
                occurrence_count=occ_count,
            ))
        slices_summary.append({
            "platform": platform_norm,
            "build_version": build,
            "build_version_missing": missing_flag,
            "issue_count": int(row.get("issue_count") or 0),
            "occurrence_count": occ_count,
            "device_count": int(row.get("device_count") or 0),
        })

    if has_active_runs or has_active_jobs:
        log_convergence_state = LOG_STATE_COLLECTING
    elif in_progress_log:
        log_convergence_state = LOG_STATE_CONVERGING
    elif log_gaps:
        log_convergence_state = LOG_STATE_CONVERGED_WITH_GAPS
    else:
        log_convergence_state = LOG_STATE_CONVERGED

    all_gaps = sorted(
        execution_gaps + log_gaps,
        key=lambda g: (str(g.get("code", "")), str(g.get("scope", "")), str(g.get("detail", ""))),
    )

    # ── 交付态（最近冻结包优先）────────────────────────────────────────────────
    pkg_res = await session.execute(
        select(V2DeliveryPackage)
        .where(V2DeliveryPackage.root_plan_run_id == root_id)
        .order_by(V2DeliveryPackage.id.desc())
        .limit(1)
    )
    latest_row = pkg_res.scalar_one_or_none()
    if latest_row is not None:
        latest_package = _package_summary(latest_row)
        if latest_row.status == PACKAGE_STATUS_EXPORTED:
            delivery_state = DELIVERY_STATE_EXPORTED
        elif latest_row.status == PACKAGE_STATUS_PENDING_EXPORT:
            delivery_state = DELIVERY_STATE_PENDING_EXPORT
        elif execution_state == EXECUTION_STATE_SETTLED and log_convergence_state in (
            LOG_STATE_CONVERGED, LOG_STATE_CONVERGED_WITH_GAPS,
        ):
            delivery_state = DELIVERY_STATE_READY
        else:
            delivery_state = DELIVERY_STATE_NOT_READY
    else:
        latest_package = None
        if execution_state == EXECUTION_STATE_SETTLED and log_convergence_state in (
            LOG_STATE_CONVERGED, LOG_STATE_CONVERGED_WITH_GAPS,
        ):
            delivery_state = DELIVERY_STATE_READY
        else:
            delivery_state = DELIVERY_STATE_NOT_READY

    requires_gap_confirmation = bool(
        all_gaps
        or execution_state != EXECUTION_STATE_SETTLED
        or log_convergence_state != LOG_STATE_CONVERGED
    )

    return {
        "root_plan_run_id": root_id,
        "plan_run_ids": [int(r.id) for r in runs],
        "generated_at": _iso(now),
        "execution_state": execution_state,
        "log_convergence_state": log_convergence_state,
        "delivery_state": delivery_state,
        "requires_gap_confirmation": requires_gap_confirmation,
        "gaps": all_gaps,
        "execution": {
            "runs_total": len(runs),
            "runs_terminal": runs_terminal,
            "pending_effects_run_ids": sorted(pending_effect_run_ids),
            "runs": [
                {
                    "plan_run_id": int(r.id),
                    "status": _status_value(r.status),
                    "chain_role": str(r.chain_role or "root"),
                    "parent_plan_run_id": r.parent_plan_run_id,
                    "terminal_effects_state": r.terminal_effects_state,
                    "ended_at": _iso(r.ended_at),
                }
                for r in runs
            ],
            "jobs_total": len(job_rows),
            "jobs_terminal": len(terminal_job_rows),
            "jobs_active": len(active_job_ids),
            "active_job_ids": active_job_ids,
        },
        "log_convergence": {
            "expected_hosts": sorted(expected_hosts),
            "hosts_with_log_state": sorted(hosts_with_state),
            "missing_hosts": missing_hosts,
            "jobs_total": len(job_rows),
            "jobs_with_stream_state": jobs_with_stream_state,
            "stream_converged_jobs": stream_converged_jobs,
            "issue_groups_total": group_total,
            "representative_groups_verified": verified_groups,
            "representative_groups_pending": pending_groups,
            "representative_groups_missing": missing_groups,
            "occurrence_count": total_occurrences,
            "build_version_missing_occurrence_count": build_missing_occurrences,
            "slices": slices_summary,
        },
        "latest_package": latest_package,
    }


async def build_root_tree_projection(
    session: AsyncSession,
    *,
    root_plan_run_id: Optional[int] = None,
    plan_run_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """只读构建 root_plan_run_id 根任务树三维结束投影（零写副作用）。"""
    root, runs = await _load_root_and_tree(
        session, root_plan_run_id=root_plan_run_id, plan_run_id=plan_run_id,
    )
    return await _collect_projection(session, root, runs, now=now or _utcnow())


# ── 受控存储根与安全文件读写 ──────────────────────────────────────────────────


def _assert_no_symlink_in_ancestors(path: Path, *, label: str) -> None:
    cur = path
    while True:
        try:
            if cur.is_symlink():
                raise DeliveryV2Error(
                    400,
                    "delivery_symlink_rejected",
                    f"{label} must not be or traverse a symlink: {cur}",
                )
        except OSError as exc:
            raise DeliveryV2Error(
                500, "delivery_storage_io_error", f"failed to inspect {label}: {exc}",
            ) from exc
        if cur.parent == cur:
            break
        cur = cur.parent


def _resolve_delivery_base_dir(storage_root: Optional[str] = None) -> Path:
    raw_root = (storage_root or "").strip() or resolve_shared_storage_root()
    if not raw_root:
        raise DeliveryV2Error(
            503,
            "delivery_storage_unconfigured",
            "shared storage root (STP_AEE_NFS_ROOT) is not configured",
        )
    anchor = Path(raw_root)
    if not anchor.is_absolute() or ".." in anchor.parts:
        raise DeliveryV2Error(
            400,
            "delivery_invalid_root",
            "shared storage root must be a normalized absolute path",
        )
    _assert_no_symlink_in_ancestors(anchor, label="controlled storage root")
    if anchor.exists() and not anchor.is_dir():
        raise DeliveryV2Error(
            400, "delivery_invalid_root", "controlled storage root is not a directory",
        )
    cur = anchor
    for seg in ("_meta", "handoff"):
        cur = cur / seg
        try:
            if cur.is_symlink():
                raise DeliveryV2Error(
                    400,
                    "delivery_symlink_rejected",
                    f"delivery root component must not be a symlink: {cur}",
                )
            if cur.exists() and not cur.is_dir():
                raise DeliveryV2Error(
                    400,
                    "delivery_invalid_root",
                    f"delivery root component is not a directory: {cur}",
                )
        except OSError as exc:
            raise DeliveryV2Error(
                500, "delivery_storage_io_error", f"failed to inspect delivery dir: {exc}",
            ) from exc
    if cur.exists():
        try:
            resolved_anchor = anchor.resolve(strict=True)
            resolved_base = cur.resolve(strict=True)
        except OSError as exc:
            raise DeliveryV2Error(
                500, "delivery_storage_io_error", f"failed to resolve delivery dir: {exc}",
            ) from exc
        if resolved_base != resolved_anchor / "_meta" / "handoff":
            raise DeliveryV2Error(
                400,
                "delivery_symlink_rejected",
                "delivery directory resolved away from controlled storage root",
            )
    return cur


def _read_regular_file_text_nofollow(path: Path) -> str:
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise DeliveryV2Error(
            404, "delivery_package_not_found", "delivery manifest not found",
        ) from exc
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"cannot stat manifest: {exc}",
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise DeliveryV2Error(
            400, "delivery_symlink_rejected", "delivery manifest must not be a symlink",
        )
    if not stat.S_ISREG(st.st_mode):
        raise DeliveryV2Error(
            400, "delivery_not_regular_file", "delivery manifest must be a regular file",
        )
    try:
        fd = os.open(str(path), _FILE_READ_NOFOLLOW_FLAGS)
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"cannot open manifest: {exc}",
        ) from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise DeliveryV2Error(
                400, "delivery_not_regular_file", "delivery manifest must be a regular file",
            )
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return fh.read()
    except DeliveryV2Error:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", f"failed to read manifest: {exc}",
        ) from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _validate_package_id(package_id: str) -> str:
    cleaned = (package_id or "").strip()
    if not _PACKAGE_ID_RE.match(cleaned):
        raise DeliveryV2Error(
            400, "delivery_invalid_package_id", f"invalid package_id: {package_id!r}",
        )
    return cleaned


def _bundle_dir_untainted(base_dir: Path, package_id: str) -> Path:
    if not base_dir.exists():
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {package_id}",
        )
    if base_dir.is_symlink() or not base_dir.is_dir():
        raise DeliveryV2Error(
            400, "delivery_symlink_rejected", "delivery root must be a plain directory",
        )
    try:
        entries = list(base_dir.iterdir())
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"failed to list delivery dir: {exc}",
        ) from exc
    for child in entries:
        if child.name != package_id:
            continue
        try:
            child_stat = os.lstat(child)
        except OSError as exc:
            raise DeliveryV2Error(
                500, "delivery_storage_io_error", f"failed to stat package dir: {exc}",
            ) from exc
        if stat.S_ISLNK(child_stat.st_mode):
            raise DeliveryV2Error(
                400, "delivery_symlink_rejected", "delivery package dir must not be a symlink",
            )
        if not stat.S_ISDIR(child_stat.st_mode):
            raise DeliveryV2Error(
                400, "delivery_invalid_root", "delivery package entry is not a directory",
            )
        return child
    raise DeliveryV2Error(
        404, "delivery_package_not_found", f"delivery package not found: {package_id}",
    )


async def _get_package_row(session: AsyncSession, package_id: str) -> V2DeliveryPackage:
    clean_id = _validate_package_id(package_id)
    res = await session.execute(
        select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == clean_id)
    )
    row = res.scalar_one_or_none()
    if row is None:
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {clean_id}",
        )
    return row


def _load_manifest_strict(
    row: V2DeliveryPackage,
    *,
    storage_root: Optional[str] = None,
) -> tuple[Path, dict[str, Any]]:
    base_dir = _resolve_delivery_base_dir(storage_root)
    bundle_dir = _bundle_dir_untainted(base_dir, row.package_id)
    manifest_path = bundle_dir / "manifest.json"
    raw_text = _read_regular_file_text_nofollow(manifest_path)
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", f"failed to parse manifest: {exc}",
        ) from exc
    if not isinstance(data, dict):
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", "manifest root must be a JSON object",
        )
    if data.get("schema") != V2_DELIVERY_MANIFEST_SCHEMA:
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", "invalid delivery manifest schema",
        )
    if data.get("package_id") != row.package_id:
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", "manifest package_id mismatch",
        )
    if int(data.get("root_plan_run_id") or 0) != int(row.root_plan_run_id):
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", "manifest root_plan_run_id mismatch",
        )
    if not isinstance(data.get("slices"), list) or not isinstance(data.get("gaps"), list):
        raise DeliveryV2Error(
            500, "delivery_manifest_corrupted", "manifest slices/gaps must be lists",
        )
    stored_sha = str(data.get("manifest_sha256") or "")
    recomputed = compute_manifest_sha256(data)
    if stored_sha != recomputed or stored_sha != row.manifest_sha256:
        raise DeliveryV2Error(
            500,
            "delivery_manifest_corrupted",
            "manifest_sha256 mismatch (frozen manifest tampered or corrupted)",
        )
    return bundle_dir, data


# ── XLS 渲染 ──────────────────────────────────────────────────────────────────


_PREVIEW_WIDTHS = (
    1000, 10000, 6000, 7000, 2000, 4000, 7000, 7000,
    30000, 30000, 7000, 5000, 7000, 10000, 8000,
)


def _render_preview_form_xls(
    dest: Path,
    *,
    build_version: str,
    issues: Sequence[Mapping[str, Any]],
) -> str:
    """渲染标准 15 列 JIRA 待提单预览 .xls（Path 列恒为 PENDING_EXPORT:// 占位）。"""
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("aeeexp", cell_overwrite_ok=True)
    for col_idx, width in enumerate(_PREVIEW_WIDTHS):
        ws.col(col_idx).width = width
    st_hdr = xlwt.easyxf("font: height 200, name Times New Roman, color-index blue, bold on")
    st_body = xlwt.easyxf("font: name calibri")

    for col_idx, col_name in enumerate(FORM_COLUMNS):
        ws.write(0, col_idx, col_name, st_hdr)

    for row_idx, item in enumerate(issues, start=1):
        ff = item["form_fields"]
        values: list[Any] = [
            row_idx - 1,
            item["preview_path"],
            build_version or "",
            ff.get("ExpTime", ""),
            ff.get("ExpClass", ""),
            ff.get("ExpType", ""),
            ff.get("CurProcess", ""),
            ff.get("Package", ""),
            ff.get("Detail", ""),
            ff.get("CausedBy", ""),
            ff.get("extraTag", ""),
            int(item["count"]),
            ff.get("Activity", ""),
            int(item["device_count"]),
            ff.get("Rom_Ram", ""),
        ]
        for col_idx, value in enumerate(values):
            ws.write(row_idx, col_idx, _xls_cell(value), st_body)

    with tempfile.NamedTemporaryFile(dir=str(dest.parent), suffix=".xls", delete=False) as fh:
        tmp_path = Path(fh.name)
    try:
        wb.save(str(tmp_path))
        data = tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)
    return _atomic_write_bytes(dest, data)


def _render_review_workbook_xls(
    dest: Path,
    *,
    package_id: str,
    platform: str,
    build_version: str,
    build_version_missing: bool,
    confirm_known_gaps: bool,
    projection: Mapping[str, Any],
    issues: Sequence[Mapping[str, Any]],
    slice_rows: Sequence[V2LogOccurrence],
    created_at: datetime,
) -> str:
    """渲染多页签人工复核工作簿（封面含缺口清单原样条目与口径说明）。"""
    wb = xlwt.Workbook(encoding="utf-8")

    # Sheet 1: 概览 + 缺口清单封面
    ws1 = wb.add_sheet("概览", cell_overwrite_ok=True)
    risk_counter = Counter(str(item["risk_level"]) for item in issues)
    baseline_counter = Counter(str(item["baseline_class"]) for item in issues)
    device_count = len({str(r.device_serial) for r in slice_rows if r.device_serial})
    overview_rows = [
        ("字段", "值"),
        ("交付包 ID", package_id),
        ("交付状态", f"{PACKAGE_STATUS_PENDING_EXPORT}（待阶段 B 导出与校验，不可直接提单）"),
        ("根 PlanRun ID", str(projection.get("root_plan_run_id", ""))),
        ("平台", platform),
        ("Build", build_version if build_version else "（缺失，已显式登记缺口）"),
        ("执行态", str(projection.get("execution_state", ""))),
        ("日志收敛态", str(projection.get("log_convergence_state", ""))),
        ("确认带已知缺口冻结", "是" if confirm_known_gaps else "否"),
        ("缺口数量", str(len(projection.get("gaps") or []))),
        ("创建时间(UTC)", _as_utc(created_at).isoformat() if created_at else ""),
        ("问题数", str(len(issues))),
        ("发生数", str(len(slice_rows))),
        ("设备数", str(device_count)),
        ("风险分布", json.dumps(dict(sorted(risk_counter.items())), ensure_ascii=False)),
        ("基线分布", json.dumps(dict(sorted(baseline_counter.items())), ensure_ascii=False)),
        ("来源 PlanRun", ",".join(str(x) for x in (projection.get("plan_run_ids") or []))),
    ]
    for r_idx, (k, v) in enumerate(overview_rows):
        ws1.write(r_idx, 0, _xls_cell(k))
        ws1.write(r_idx, 1, _xls_cell(v))
    cursor = len(overview_rows) + 1
    ws1.write(cursor, 0, _xls_cell("缺口清单（原样写入冻结 manifest）"))
    cursor += 1
    for c_idx, h in enumerate(("代码", "作用域", "详情")):
        ws1.write(cursor, c_idx, _xls_cell(h))
    cursor += 1
    for gap in projection.get("gaps") or []:
        extra = {
            k: v for k, v in gap.items()
            if k not in ("code", "scope", "detail")
        }
        detail = str(gap.get("detail", ""))
        if extra:
            detail = detail + " | " + json.dumps(extra, ensure_ascii=False, sort_keys=True)
        vals = [gap.get("code", ""), gap.get("scope", ""), detail]
        for c_idx, v in enumerate(vals):
            ws1.write(cursor, c_idx, _xls_cell(v))
        cursor += 1

    # Sheet 2: 问题汇总
    ws2 = wb.add_sheet("问题汇总", cell_overwrite_ok=True)
    s2_headers = [
        "序号", "风险", "本次/基线", "Count", "DeviceCount", "问题签名",
        "代表串号", "代表证据状态", "预览Path(待导出)",
    ]
    for c_idx, h in enumerate(s2_headers):
        ws2.write(0, c_idx, _xls_cell(h))
    for r_idx, item in enumerate(issues, start=1):
        rep = item["representative"]
        vals = [
            int(item["issue_index"]),
            item["risk_level"],
            item["baseline_class"],
            int(item["count"]),
            int(item["device_count"]),
            item.get("issue_signature", ""),
            rep.get("serial", ""),
            rep.get("upload_state", ""),
            item["preview_path"],
        ]
        for c_idx, v in enumerate(vals):
            ws2.write(r_idx, c_idx, _xls_cell(v))

    # Sheet 3: 代表证据清单
    ws3 = wb.add_sheet("代表证据清单", cell_overwrite_ok=True)
    s3_headers = [
        "问题序号", "代表串号", "事件目录名", "occurrence_key",
        "上传状态", "证据层", "对象键", "SHA256", "大小",
    ]
    for c_idx, h in enumerate(s3_headers):
        ws3.write(0, c_idx, _xls_cell(h))
    for r_idx, item in enumerate(issues, start=1):
        rep = item["representative"]
        vals = [
            int(item["issue_index"]),
            rep.get("serial", ""),
            rep.get("entry", ""),
            rep.get("occurrence_key", ""),
            rep.get("upload_state", ""),
            rep.get("evidence_tier", ""),
            rep.get("object_key", ""),
            rep.get("sha256", ""),
            int(rep.get("size_bytes") or 0),
        ]
        for c_idx, v in enumerate(vals):
            ws3.write(r_idx, c_idx, _xls_cell(v))

    # Sheet 4: 全部发生
    ws4 = wb.add_sheet("全部发生", cell_overwrite_ok=True)
    s4_headers = [
        "occurrence_key", "串号", "事件目录名", "发生时间(UTC)", "风险",
        "收集健康", "上传状态", "代表标识", "来源PlanRun", "stream_seq",
    ]
    for c_idx, h in enumerate(s4_headers):
        ws4.write(0, c_idx, _xls_cell(h))
    for r_idx, occ in enumerate(slice_rows, start=1):
        vals = [
            occ.occurrence_key,
            occ.device_serial,
            occ.event_dir_name,
            _fmt_time(occ.occurred_at),
            occ.risk_level,
            occ.collector_health,
            occ.upload_state,
            "是" if occ.is_representative else "否",
            int(occ.plan_run_id),
            int(occ.stream_seq or 0),
        ]
        for c_idx, v in enumerate(vals):
            ws4.write(r_idx, c_idx, _xls_cell(v))

    # Sheet 5: 口径说明
    ws5 = wb.add_sheet("口径说明", cell_overwrite_ok=True)
    notes = [
        ("项目", "说明"),
        ("数据来源", "PostgreSQL 实时去重事实表 v2_log_occurrence + 长期事实表 issue_signature/issue_occurrence（只读聚合）。"),
        ("Count/DeviceCount", "按 occurrence_key 幂等去重后的真实发生次数与不同设备串号数，非逐 Run 简单相加。"),
        ("Build 隔离", "按平台 x build_version 拆分交付切片，不跨 Build 混并统计；缺失 build_version 显式登记缺口，不以 unknown 伪造。"),
        ("Path 占位", "A 段 Path 列恒为 PENDING_EXPORT://... 占位，B 段导出校验后才替换为真实共享路径。"),
        ("基线口径", "单条发生按 occurred_at 与根树最早 PlanRun.started_at 比较归属 current/baseline；基线首见仅标注，不自动剔除。"),
        ("缺口诚实", "执行未定型 / 日志未收敛 / 存在缺口时，必须显式确认携带已知缺口冻结，缺口清单原样写入 manifest 与本封面。"),
    ]
    if build_version_missing:
        notes.append(("本切片缺口", "本切片存在缺失 build_version 的发生记录，已登记 build_version_missing 缺口。"))
    for r_idx, (k, v) in enumerate(notes):
        ws5.write(r_idx, 0, _xls_cell(k))
        ws5.write(r_idx, 1, _xls_cell(v))

    with tempfile.NamedTemporaryFile(dir=str(dest.parent), suffix=".xls", delete=False) as fh:
        tmp_path = Path(fh.name)
    try:
        wb.save(str(tmp_path))
        data = tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)
    return _atomic_write_bytes(dest, data)


# ── A 段冻结预览包创建 ────────────────────────────────────────────────────────


def _baseline_class_for(
    occurred_at: datetime,
    first_started_at: datetime,
) -> str:
    occurred = _as_utc(occurred_at) or _MIN_UTC
    boundary = _as_utc(first_started_at) or _MIN_UTC
    return "current" if occurred >= boundary else "baseline"


def _preview_path_for(
    platform: str,
    build_slug: str,
    rep: V2LogOccurrence,
) -> str:
    serial_seg = _safe_segment(rep.device_serial, "serial", max_len=80)
    entry = rep.event_dir_name or rep.occurrence_key or f"occ-{rep.id}"
    entry_seg = _safe_segment(entry, "entry", max_len=160)
    return f"{_PENDING_EXPORT_PATH_PREFIX}{platform}/{build_slug}/{serial_seg}/{entry_seg}"


def _form_fields_for(rep: V2LogOccurrence, risk_label: str) -> dict[str, str]:
    event_subtype = str(rep.event_subtype or "")
    process_name = str(rep.process_name or "")
    summary_excerpt = str(rep.summary_excerpt or "")
    signature = str(rep.issue_signature or "")
    return {
        "ExpTime": _fmt_time(rep.occurred_at),
        "ExpClass": event_subtype,
        "ExpType": event_subtype,
        "CurProcess": process_name,
        "Package": process_name,
        "Detail": summary_excerpt or signature,
        "CausedBy": signature,
        "extraTag": str(risk_label or "UNKNOWN"),
        "Activity": "",
        "Rom_Ram": "",
    }


def _pick_representative(rows: Sequence[V2LogOccurrence]) -> V2LogOccurrence:
    ordered = sorted(
        rows,
        key=lambda r: (_as_utc(r.occurred_at) or _MIN_UTC, int(r.id)),
    )
    verified = [r for r in ordered if r.upload_state == _UPLOAD_STATE_VERIFIED]
    if verified:
        return verified[0]
    flagged = [r for r in ordered if r.is_representative]
    if flagged:
        return flagged[0]
    return ordered[0]


def _representative_payload(rep: V2LogOccurrence, platform: str, build_version: str) -> dict[str, Any]:
    verified = rep.upload_state == _UPLOAD_STATE_VERIFIED
    object_key = str(rep.upload_object_key or "")
    bucket = str(rep.upload_bucket or "")
    return {
        "occurrence_key": str(rep.occurrence_key or ""),
        "serial": str(rep.device_serial or ""),
        "entry": str(rep.event_dir_name or ""),
        "platform": platform,
        "build_version": build_version,
        "upload_state": str(rep.upload_state or ""),
        "is_representative": bool(rep.is_representative),
        "zstd_verified": bool(rep.zstd_verified),
        "object_key": object_key,
        "sha256": str(rep.upload_sha256 or ""),
        "size_bytes": int(rep.upload_size_bytes or 0),
        "evidence_tier": "evidence" if verified else "none",
        "evidence_location": f"s3://{bucket}/{object_key}" if object_key else "",
    }


async def create_freeze_package(
    session: AsyncSession,
    *,
    root_plan_run_id: Optional[int] = None,
    plan_run_id: Optional[int] = None,
    confirm_known_gaps: bool = False,
    storage_root: Optional[str] = None,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    request: Optional[Any] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """创建 A 段只读冻结预览包（PENDING_EXPORT），强门禁 + 双平台按 Build 切片。"""
    ts = now or _utcnow()
    root, runs = await _load_root_and_tree(
        session, root_plan_run_id=root_plan_run_id, plan_run_id=plan_run_id,
    )
    root_id = int(root.id)
    projection = await _collect_projection(session, root, runs, now=ts)
    if projection["requires_gap_confirmation"] and not confirm_known_gaps:
        raise DeliveryV2Error(
            409,
            "delivery_freeze_requires_gap_confirmation",
            "root tree is not cleanly converged; explicit confirm_known_gaps=true is required",
            payload={
                "root_plan_run_id": root_id,
                "execution_state": projection["execution_state"],
                "log_convergence_state": projection["log_convergence_state"],
                "delivery_state": projection["delivery_state"],
                "gaps": projection["gaps"],
                "projection": projection,
            },
        )

    base_dir = _resolve_delivery_base_dir(storage_root)
    run_ids = [int(r.id) for r in runs]
    occ_res = await session.execute(
        select(V2LogOccurrence)
        .where(or_(
            V2LogOccurrence.root_plan_run_id == root_id,
            V2LogOccurrence.plan_run_id.in_(run_ids),
        ))
        .order_by(
            V2LogOccurrence.platform.asc(),
            V2LogOccurrence.build_version.asc(),
            V2LogOccurrence.issue_signature_id.asc(),
            V2LogOccurrence.occurred_at.asc(),
            V2LogOccurrence.id.asc(),
        )
    )
    all_rows = list(occ_res.scalars().all())
    if not all_rows:
        raise DeliveryV2Error(
            422,
            "delivery_no_occurrences",
            "no V2 log occurrences available for this root plan run tree",
            payload={
                "root_plan_run_id": root_id,
                "execution_state": projection["execution_state"],
                "log_convergence_state": projection["log_convergence_state"],
                "gaps": projection["gaps"],
            },
        )

    started_candidates = [
        _as_utc(r.started_at) for r in runs if _as_utc(r.started_at) is not None
    ]
    first_run_started_at = min(started_candidates) if started_candidates else ts

    ts_compact = _as_utc(ts).strftime("%Y%m%d_%H%M%S")  # type: ignore[union-attr]
    package_id = f"dlv_{ts_compact}_{uuid.uuid4().hex[:8]}"
    package_dir = base_dir / package_id
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        _assert_no_symlink_in_ancestors(base_dir, label="delivery root")
        package_dir.mkdir(parents=False, exist_ok=False)
    except DeliveryV2Error:
        raise
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"failed to create package dir: {exc}",
        ) from exc

    slices_by_key: dict[tuple[str, str], list[V2LogOccurrence]] = {}
    for row in all_rows:
        platform_norm = _normalize_platform(row.platform)
        build_version = str(row.build_version or "")
        slices_by_key.setdefault((platform_norm, build_version), []).append(row)

    manifest_written = False
    manifest_body: dict[str, Any] = {}
    manifest_sha256 = ""
    slices_for_manifest: list[dict[str, Any]] = []
    try:
        for (platform_norm, build_version) in sorted(slices_by_key):
            slice_rows = slices_by_key[(platform_norm, build_version)]
            build_slug = _build_release_slug(build_version)
            slice_key = f"{platform_norm}__{build_slug}"
            build_missing = any(
                bool(r.build_version_missing) or not str(r.build_version or "").strip()
                for r in slice_rows
            )
            grouped: dict[int, list[V2LogOccurrence]] = {}
            for row in slice_rows:
                grouped.setdefault(int(row.issue_signature_id), []).append(row)

            issues: list[dict[str, Any]] = []
            for sig_id, sig_rows in grouped.items():
                rep = _pick_representative(sig_rows)
                baseline_classes = [
                    _baseline_class_for(r.occurred_at, first_run_started_at)
                    for r in sig_rows
                ]
                baseline_class = classify_issue_baseline(baseline_classes)
                max_rank = max(_risk_label_to_rank(r.risk_level) for r in sig_rows)
                risk_label = _rank_to_risk_label(max_rank)
                device_ids = sorted({str(r.device_serial) for r in sig_rows if r.device_serial})
                source_runs = sorted({int(r.plan_run_id) for r in sig_rows})
                occurred_times = [_as_utc(r.occurred_at) or _MIN_UTC for r in sig_rows]
                last_ts = max(occurred_times)
                first_ts = min(occurred_times)
                preview_path = _preview_path_for(platform_norm, build_slug, rep)
                issue_entry = {
                    "issue_index": 0,
                    "issue_signature_id": int(sig_id),
                    "issue_signature": str(rep.issue_signature or ""),
                    "event_subtype": str(rep.event_subtype or ""),
                    "process_name": str(rep.process_name or ""),
                    "risk_level": risk_label,
                    "baseline_class": baseline_class,
                    "count": len(sig_rows),
                    "device_count": len(device_ids),
                    "device_ids": device_ids,
                    "source_runs": source_runs,
                    "occurred_first_at": _iso(first_ts),
                    "occurred_last_at": _iso(last_ts),
                    "preview_path": preview_path,
                    "form_fields": _form_fields_for(rep, risk_label),
                    "representative": _representative_payload(
                        rep, platform_norm, build_version,
                    ),
                    "member_occurrence_keys": [str(r.occurrence_key) for r in sig_rows],
                    "_sort_last_ts": last_ts.timestamp(),
                }
                issues.append(issue_entry)

            issues.sort(
                key=lambda item: (
                    -_risk_label_to_rank(item["risk_level"]),
                    -int(item["count"]),
                    -float(item["_sort_last_ts"]),
                    int(item["issue_signature_id"]),
                )
            )
            for idx, item in enumerate(issues, start=1):
                item["issue_index"] = idx
                item.pop("_sort_last_ts", None)

            slice_dir = package_dir / "builds" / slice_key
            slice_dir.mkdir(parents=True, exist_ok=True)
            platform_suffix = "SPRD" if platform_norm == "unisoc" else "SH"
            preview_filename = (
                f"preview_Result_None_None_MonkeyAEE_{platform_suffix}_{build_slug}_{ts_compact}.xls"
            )
            review_filename = f"review_workbook_{platform_norm}_{build_slug}.xls"
            preview_rel = f"builds/{slice_key}/{preview_filename}"
            review_rel = f"builds/{slice_key}/{review_filename}"

            preview_sha = _render_preview_form_xls(
                package_dir / preview_rel,
                build_version=build_version,
                issues=issues,
            )
            review_sha = _render_review_workbook_xls(
                package_dir / review_rel,
                package_id=package_id,
                platform=platform_norm,
                build_version=build_version,
                build_version_missing=build_missing,
                confirm_known_gaps=bool(confirm_known_gaps),
                projection=projection,
                issues=issues,
                slice_rows=slice_rows,
                created_at=ts,
            )

            risk_dist = Counter(str(item["risk_level"]) for item in issues)
            baseline_dist = Counter(str(item["baseline_class"]) for item in issues)
            slice_entry = {
                "slice_key": slice_key,
                "platform": platform_norm,
                "build_version": build_version,
                "build_version_missing": build_missing,
                "build_slug": build_slug,
                "issue_count": len(issues),
                "device_count": len({str(r.device_serial) for r in slice_rows if r.device_serial}),
                "occurrence_count": len(slice_rows),
                "risk_distribution": dict(sorted(risk_dist.items())),
                "baseline_distribution": dict(sorted(baseline_dist.items())),
                "artifacts": {
                    "preview_xls": {
                        "rel_path": preview_rel,
                        "filename": preview_filename,
                        "sha256": preview_sha,
                        "size_bytes": (package_dir / preview_rel).stat().st_size,
                    },
                    "review_workbook": {
                        "rel_path": review_rel,
                        "filename": review_filename,
                        "sha256": review_sha,
                        "size_bytes": (package_dir / review_rel).stat().st_size,
                    },
                },
                "issues": issues,
            }
            slices_for_manifest.append(slice_entry)

        manifest_body = {
            "schema": V2_DELIVERY_MANIFEST_SCHEMA,
            "schema_version": V2_DELIVERY_MANIFEST_SCHEMA_VERSION,
            "package_id": package_id,
            "status": PACKAGE_STATUS_PENDING_EXPORT,
            "delivery_state": PACKAGE_STATUS_PENDING_EXPORT,
            "root_plan_run_id": root_id,
            "plan_run_ids": [int(r.id) for r in runs],
            "created_at": _iso(ts),
            "created_by": str(username or ""),
            "execution_state": projection["execution_state"],
            "log_convergence_state": projection["log_convergence_state"],
            "confirm_known_gaps": bool(confirm_known_gaps),
            "gaps": projection["gaps"],
            "slices": slices_for_manifest,
        }
        manifest_sha256 = compute_manifest_sha256(manifest_body)
        manifest_body["manifest_sha256"] = manifest_sha256
        _atomic_write_bytes(
            package_dir / "manifest.json",
            _canonical_json_bytes(manifest_body),
        )
        manifest_written = True

        slice_summaries = [
            {k: v for k, v in entry.items() if k != "issues"}
            for entry in slices_for_manifest
        ]
        row = V2DeliveryPackage(
            package_id=package_id,
            root_plan_run_id=root_id,
            plan_run_ids_json=[int(r.id) for r in runs],
            manifest_sha256=manifest_sha256,
            status=PACKAGE_STATUS_PENDING_EXPORT,
            execution_state=projection["execution_state"],
            log_convergence_state=projection["log_convergence_state"],
            confirm_known_gaps=bool(confirm_known_gaps),
            gaps_json=projection["gaps"],
            slice_count=len(slices_for_manifest),
            issue_count_total=sum(int(s["issue_count"]) for s in slice_summaries),
            slices_json=slice_summaries,
            created_by_id=user_id,
            created_by=username,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
        await session.flush()
        await record_audit_async(
            session,
            action="v2_delivery_package_created",
            resource_type="v2_delivery_package",
            resource_id=package_id,
            details={
                "root_plan_run_id": root_id,
                "status": PACKAGE_STATUS_PENDING_EXPORT,
                "execution_state": projection["execution_state"],
                "log_convergence_state": projection["log_convergence_state"],
                "confirm_known_gaps": bool(confirm_known_gaps),
                "gap_count": len(projection["gaps"]),
                "slice_count": len(slice_summaries),
                "issue_count_total": sum(int(s["issue_count"]) for s in slice_summaries),
                "manifest_sha256": manifest_sha256,
            },
            user_id=user_id,
            username=username,
            request=request,
        )
        await session.commit()
    except BaseException:
        try:
            await session.rollback()
        except Exception:  # pragma: no cover - defensive
            pass
        if not manifest_written or package_dir.exists():
            shutil.rmtree(package_dir, ignore_errors=True)
        raise

    return manifest_body


# ── 交付包查询与产物下载 ──────────────────────────────────────────────────────


async def get_freeze_package_detail(
    session: AsyncSession,
    package_id: str,
    *,
    storage_root: Optional[str] = None,
) -> dict[str, Any]:
    """读取单个冻结交付包详情（严格校验 manifest_sha256 与冻结目录完整性）。"""
    row = await _get_package_row(session, package_id)
    _, manifest = _load_manifest_strict(row, storage_root=storage_root)
    detail = dict(manifest)
    detail["status"] = row.status
    detail["delivery_state"] = row.status
    detail["exported_at"] = _iso(row.exported_at)
    return detail


async def list_freeze_packages(
    session: AsyncSession,
    *,
    root_plan_run_id: Optional[int] = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """列出冻结交付包摘要（按创建时间倒序，最多 100 条）。"""
    bounded = max(1, min(int(limit), 100))
    stmt = select(V2DeliveryPackage)
    if root_plan_run_id is not None:
        stmt = stmt.where(V2DeliveryPackage.root_plan_run_id == int(root_plan_run_id))
    stmt = stmt.order_by(
        V2DeliveryPackage.created_at.desc(),
        V2DeliveryPackage.id.desc(),
    ).limit(bounded)
    res = await session.execute(stmt)
    rows = list(res.scalars().all())
    return [
        {
            **_package_summary(row),
            "plan_run_ids": list(row.plan_run_ids_json or []),
            "slices": list(row.slices_json or []),
        }
        for row in rows
    ]


async def resolve_freeze_package_download_file(
    session: AsyncSession,
    package_id: str,
    artifact_kind: str,
    *,
    slice_key: Optional[str] = None,
    storage_root: Optional[str] = None,
) -> tuple[Path, str, str]:
    """按白名单定位冻结包可下载产物（拒绝越根、symlink 与篡改）。"""
    kind = _SUPPORTED_ARTIFACT_KINDS.get((artifact_kind or "").strip())
    if kind is None:
        raise DeliveryV2Error(
            400,
            "delivery_invalid_artifact_kind",
            f"unsupported artifact_kind: {artifact_kind!r}",
        )
    row = await _get_package_row(session, package_id)
    bundle_dir, manifest = _load_manifest_strict(row, storage_root=storage_root)
    try:
        resolved_bundle = bundle_dir.resolve(strict=True)
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"cannot resolve package dir: {exc}",
        ) from exc

    if kind == "manifest":
        target = bundle_dir / "manifest.json"
        try:
            resolved_target = target.resolve(strict=True)
        except OSError as exc:
            raise DeliveryV2Error(
                404, "delivery_manifest_not_found", "delivery manifest not found",
            ) from exc
        if resolved_target != resolved_bundle / "manifest.json":
            raise DeliveryV2Error(
                400, "delivery_symlink_rejected", "manifest path resolved away from package dir",
            )
        return resolved_target, f"{row.package_id}-manifest.json", "application/json"

    if not slice_key:
        raise DeliveryV2Error(
            400, "delivery_slice_required", "slice_key is required for slice artifacts",
        )
    target_slice = next(
        (
            s for s in (manifest.get("slices") or [])
            if isinstance(s, dict) and s.get("slice_key") == slice_key
        ),
        None,
    )
    if target_slice is None:
        raise DeliveryV2Error(
            404, "delivery_slice_not_found", f"delivery slice not found: {slice_key}",
        )
    artifact = (target_slice.get("artifacts") or {}).get(kind)
    if not isinstance(artifact, dict) or not str(artifact.get("rel_path") or "").strip():
        raise DeliveryV2Error(
            404, "delivery_artifact_not_found", f"artifact {kind} not found in slice",
        )
    rel_path = Path(str(artifact["rel_path"]))
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise DeliveryV2Error(
            400, "delivery_manifest_corrupted", "artifact rel_path escapes package dir",
        )
    target = bundle_dir / rel_path
    _assert_no_symlink_in_ancestors(target, label="delivery artifact")
    try:
        target_stat = os.lstat(target)
    except FileNotFoundError as exc:
        raise DeliveryV2Error(
            404, "delivery_artifact_not_found", f"artifact file missing: {rel_path}",
        ) from exc
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"cannot stat artifact: {exc}",
        ) from exc
    if stat.S_ISLNK(target_stat.st_mode):
        raise DeliveryV2Error(
            400, "delivery_symlink_rejected", "artifact file must not be a symlink",
        )
    if not stat.S_ISREG(target_stat.st_mode):
        raise DeliveryV2Error(
            400, "delivery_not_regular_file", "artifact file must be a regular file",
        )
    try:
        resolved_target = target.resolve(strict=True)
        if not resolved_target.is_relative_to(resolved_bundle):
            raise DeliveryV2Error(
                400, "delivery_symlink_rejected", "artifact path escaped package dir",
            )
        data = resolved_target.read_bytes()
    except DeliveryV2Error:
        raise
    except OSError as exc:
        raise DeliveryV2Error(
            500, "delivery_storage_io_error", f"cannot read artifact: {exc}",
        ) from exc
    expected_sha = str(artifact.get("sha256") or "")
    if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
        raise DeliveryV2Error(
            500, "delivery_artifact_corrupted", f"artifact sha256 mismatch: {rel_path}",
        )
    filename = str(artifact.get("filename") or resolved_target.name)
    return resolved_target, filename, "application/vnd.ms-excel"
