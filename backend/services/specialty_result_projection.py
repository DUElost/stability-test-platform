"""专项结果结构化投影与受控产物登记/解析服务（ADR-0079 / #4467）。

首个标杆专项为 ``aging-ddr``：
1. 读取 ``aging_ddr_finish`` 步骤的 ``StepTrace.output`` 与已登记 ``JobArtifact``，
   产出 PlanRun 级聚合摘要与单机明细（同时兼容历史 PlanRun 与新入库任务）；
2. 在 ``reconcile_step_traces`` 入库 ``aging_ddr_finish`` 时，将白名单路径内的
   ``detail_uri`` / ``csv_uri`` 幂等登记至 ``job_artifact``；
3. 为受控下载路由提供严格校验 ``(plan_run_id, job_id)`` 归属与本地存储根白名单的
   路径解析（防路径穿越、不暴露中心存储裸路径给前端拼接）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from backend.api.schemas.specialty_result import (
    AgingDdrDeviceResultOut,
    AgingDdrRunSummaryOut,
)
from backend.core.artifact_paths import ArtifactPathError, resolve_local_artifact_path
from backend.models.host import Device
from backend.models.job import JobArtifact, JobInstance, StepTrace
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.project import Specialty
from backend.services.errors import NotFound
from backend.services.plan_run_offline_policy import extract_frozen_specialty_key

logger = logging.getLogger(__name__)

AGING_DDR_ARTIFACT_TYPE_CSV = "aging_ddr_csv"
AGING_DDR_ARTIFACT_TYPE_JSON = "aging_ddr_detail_json"
AGING_DDR_ARTIFACT_TYPES = frozenset(
    {AGING_DDR_ARTIFACT_TYPE_CSV, AGING_DDR_ARTIFACT_TYPE_JSON}
)


def parse_aging_ddr_finish_output(output: Optional[str]) -> Optional[dict[str, Any]]:
    """安全解析 ``aging_ddr_finish`` 的 ``StepTrace.output`` JSON。

    容忍多行日志尾随 JSON 行的形态；损坏 JSON 或非 dict 一律返回 ``None``。
    """
    if not output or not isinstance(output, str):
        return None
    raw = output.strip()
    if not raw:
        return None
    parsed: Any = None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        for line in reversed(raw.splitlines()):
            cand = line.strip()
            if cand.startswith("{") and cand.endswith("}"):
                try:
                    parsed = json.loads(cand)
                    break
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
    if not isinstance(parsed, dict):
        return None
    metrics = parsed.get("metrics")
    if not isinstance(metrics, dict) and not parsed.get("detail_uri") and not parsed.get("csv_uri"):
        return None
    return parsed


def _opt_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def _opt_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def extract_plan_target_rounds(plan_snapshot: Any) -> Optional[int]:
    """从冻结的 ``plan_snapshot.steps`` 提取 ``aging_ddr_setup`` 的计划轮数。"""
    if not isinstance(plan_snapshot, dict):
        return None
    steps = plan_snapshot.get("steps")
    if not isinstance(steps, list):
        return None
    for step in steps:
        if not isinstance(step, dict):
            continue
        script_name = str(step.get("script_name") or step.get("step_key") or "").strip()
        if script_name != "aging_ddr_setup":
            continue
        params = step.get("params")
        if isinstance(params, dict):
            rounds = _opt_int(params.get("aging_module_pass_count"))
            if rounds is not None and rounds > 0:
                return rounds
    return None


def resolve_plan_run_specialty_key(db: Session, pr: PlanRun) -> Optional[str]:
    """按 ADR-0072 D2.2 解析 PlanRun 规范化 ``specialty_key``（冻结快照优先，活表回退）。"""
    has_frozen, frozen_key = extract_frozen_specialty_key(pr.plan_snapshot)
    if has_frozen:
        return frozen_key
    if pr.plan_id:
        row = db.execute(
            select(Specialty.key)
            .select_from(Plan)
            .join(Specialty, Specialty.id == Plan.specialty_id)
            .where(Plan.id == pr.plan_id)
        ).scalar_one_or_none()
        if isinstance(row, str) and row.strip():
            return row.strip().lower()
    return None


async def resolve_plan_run_specialty_key_async(
    db: AsyncSession, pr: PlanRun
) -> Optional[str]:
    """异步版：按 ADR-0072 D2.2 解析 PlanRun 规范化 ``specialty_key``（冻结快照优先，活表回退）。"""
    has_frozen, frozen_key = extract_frozen_specialty_key(pr.plan_snapshot)
    if has_frozen:
        return frozen_key
    if pr.plan_id:
        res = await db.execute(
            select(Specialty.key)
            .select_from(Plan)
            .join(Specialty, Specialty.id == Plan.specialty_id)
            .where(Plan.id == pr.plan_id)
        )
        row = res.scalar_one_or_none()
        if isinstance(row, str) and row.strip():
            return row.strip().lower()
    return None


async def build_aging_ddr_run_summary(
    db: AsyncSession,
    run_id: int,
) -> AgingDdrRunSummaryOut:
    """只读构建 PlanRun 级 Aging DDR 聚合摘要与单机结果列表（纯异步，遵循 ADR-0074 D2）。"""
    pr = await db.get(PlanRun, run_id)
    if pr is None:
        raise NotFound("plan run not found")

    specialty_key = await resolve_plan_run_specialty_key_async(db, pr) or "aging-ddr"
    target_rounds = extract_plan_target_rounds(pr.plan_snapshot)

    job_rows = (
        await db.execute(
            select(
                JobInstance.id,
                JobInstance.device_id,
                JobInstance.host_id,
                JobInstance.status,
                Device.serial.label("device_serial"),
            )
            .select_from(JobInstance)
            .outerjoin(Device, Device.id == JobInstance.device_id)
            .where(JobInstance.plan_run_id == run_id)
            .order_by(JobInstance.id.asc())
        )
    ).all()

    if not job_rows:
        return AgingDdrRunSummaryOut(
            plan_run_id=run_id,
            specialty_key=specialty_key,
            target_rounds=target_rounds,
        )

    job_ids = [int(r.id) for r in job_rows]

    # 批量读取每个 job 最新一条包含 output 的 aging_ddr_finish StepTrace
    trace_rows = (
        await db.execute(
            select(StepTrace.job_id, StepTrace.output, StepTrace.original_ts, StepTrace.id)
            .where(
                StepTrace.job_id.in_(job_ids),
                StepTrace.step_id == "aging_ddr_finish",
                StepTrace.output.is_not(None),
            )
            .order_by(StepTrace.original_ts.desc().nulls_last(), StepTrace.id.desc())
        )
    ).all()

    finish_by_job: dict[int, dict[str, Any]] = {}
    for tr in trace_rows:
        jid = int(tr.job_id)
        if jid in finish_by_job:
            continue
        parsed = parse_aging_ddr_finish_output(tr.output)
        if parsed is not None:
            finish_by_job[jid] = parsed

    # 批量读取已登记的 Aging DDR JobArtifact
    art_rows = (
        await db.execute(
            select(JobArtifact.id, JobArtifact.job_id, JobArtifact.artifact_type, JobArtifact.size_bytes)
            .where(
                JobArtifact.job_id.in_(job_ids),
                JobArtifact.artifact_type.in_(tuple(AGING_DDR_ARTIFACT_TYPES)),
            )
            .order_by(JobArtifact.id.desc())
        )
    ).all()

    artifacts_by_job: dict[int, dict[str, tuple[int, Optional[int]]]] = {}
    for ar in art_rows:
        bucket = artifacts_by_job.setdefault(int(ar.job_id), {})
        if ar.artifact_type not in bucket:
            bucket[ar.artifact_type] = (
                int(ar.id),
                int(ar.size_bytes) if ar.size_bytes is not None else None,
            )

    pass_count = 0
    fail_count = 0
    incomplete_count = 0
    no_result_count = 0
    full_rounds_completed_count = 0
    csv_available_count = 0
    json_available_count = 0
    round_distribution: dict[str, int] = {}
    devices: list[AgingDdrDeviceResultOut] = []

    for jr in job_rows:
        jid = int(jr.id)
        parsed = finish_by_job.get(jid)
        metrics = parsed.get("metrics") if isinstance(parsed, dict) and isinstance(parsed.get("metrics"), dict) else {}
        job_arts = artifacts_by_job.get(jid, {})

        csv_art = job_arts.get(AGING_DDR_ARTIFACT_TYPE_CSV)
        json_art = job_arts.get(AGING_DDR_ARTIFACT_TYPE_JSON)
        csv_uri = _opt_str(parsed.get("csv_uri")) if isinstance(parsed, dict) else None
        detail_uri = _opt_str(parsed.get("detail_uri")) if isinstance(parsed, dict) else None

        final_status_raw = _opt_str(metrics.get("final_status"))
        final_status = final_status_raw.upper() if final_status_raw else None
        report_result_raw = _opt_str(metrics.get("report_result"))
        report_result = report_result_raw.upper() if report_result_raw else None

        cur_pass = _opt_int(metrics.get("current_module_pass"))
        mod_count = _opt_int(metrics.get("module_pass_count")) or target_rounds
        if target_rounds is None and mod_count is not None:
            target_rounds = mod_count

        csv_bytes = _opt_int(metrics.get("csv_bytes"))
        if csv_bytes is None and csv_art is not None:
            csv_bytes = csv_art[1]

        has_csv = bool(csv_art is not None or csv_uri)
        has_detail_json = bool(json_art is not None or detail_uri)
        if has_csv:
            csv_available_count += 1
        if has_detail_json:
            json_available_count += 1

        if final_status == "PASS":
            pass_count += 1
        elif final_status == "FAIL":
            fail_count += 1
        elif final_status == "INCOMPLETE":
            incomplete_count += 1
        else:
            no_result_count += 1

        if cur_pass is not None and mod_count is not None and mod_count > 0:
            bucket_label = f"{cur_pass}/{mod_count}"
            if cur_pass >= mod_count:
                full_rounds_completed_count += 1
        elif cur_pass is not None:
            bucket_label = str(cur_pass)
        else:
            bucket_label = "未上报"
        round_distribution[bucket_label] = round_distribution.get(bucket_label, 0) + 1

        devices.append(
            AgingDdrDeviceResultOut(
                job_id=jid,
                device_id=int(jr.device_id),
                device_serial=jr.device_serial,
                host_id=jr.host_id,
                job_status=str(jr.status),
                final_status=final_status,
                report_result=report_result,
                pipeline_status=_opt_str(metrics.get("pipeline_status")),
                stage_status=_opt_str(metrics.get("stage_status")),
                current_module_pass=cur_pass,
                module_pass_count=mod_count,
                current_reboot_count=_opt_int(metrics.get("current_reboot_count")),
                ddr_test_flag=_opt_str(metrics.get("ddr_test_flag")),
                last_error=_opt_str(metrics.get("last_error")),
                csv_filename=_opt_str(metrics.get("csv_filename")),
                csv_bytes=csv_bytes,
                has_detail_json=has_detail_json,
                has_csv=has_csv,
                detail_artifact_id=json_art[0] if json_art is not None else None,
                csv_artifact_id=csv_art[0] if csv_art is not None else None,
                source="step_trace" if parsed is not None else "none",
            )
        )

    return AgingDdrRunSummaryOut(
        plan_run_id=run_id,
        specialty_key=specialty_key,
        total_devices=len(devices),
        pass_count=pass_count,
        fail_count=fail_count,
        incomplete_count=incomplete_count,
        no_result_count=no_result_count,
        target_rounds=target_rounds,
        full_rounds_completed_count=full_rounds_completed_count,
        csv_available_count=csv_available_count,
        json_available_count=json_available_count,
        round_distribution=round_distribution,
        devices=devices,
    )


async def resolve_aging_ddr_artifact_download_uri(
    db: AsyncSession,
    *,
    run_id: int,
    job_id: int,
    kind: Literal["csv", "json"],
) -> tuple[str, str]:
    """校验 ``(run_id, job_id)`` 归属并返回 ``(storage_uri, media_type)``。

    优先读取已登记的 ``JobArtifact``，历史未登记任务回退至该 Job 最新
    ``aging_ddr_finish`` ``StepTrace.output``。
    """
    job = await db.get(JobInstance, job_id)
    if job is None or int(job.plan_run_id) != int(run_id):
        raise NotFound("job not found in this plan run")

    artifact_type = (
        AGING_DDR_ARTIFACT_TYPE_CSV if kind == "csv" else AGING_DDR_ARTIFACT_TYPE_JSON
    )
    media_type = "text/csv; charset=utf-8" if kind == "csv" else "application/json"

    art = (
        await db.execute(
            select(JobArtifact.storage_uri)
            .where(
                JobArtifact.job_id == job_id,
                JobArtifact.artifact_type == artifact_type,
            )
            .order_by(JobArtifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if isinstance(art, str) and art.strip():
        return art.strip(), media_type

    trace_rows = (
        await db.execute(
            select(StepTrace.output)
            .where(
                StepTrace.job_id == job_id,
                StepTrace.step_id == "aging_ddr_finish",
                StepTrace.output.is_not(None),
            )
            .order_by(StepTrace.original_ts.desc().nulls_last(), StepTrace.id.desc())
            .limit(5)
        )
    ).scalars().all()
    uri_key = "csv_uri" if kind == "csv" else "detail_uri"
    for raw_out in trace_rows:
        parsed = parse_aging_ddr_finish_output(raw_out)
        if not parsed:
            continue
        uri = _opt_str(parsed.get(uri_key))
        if uri:
            return uri, media_type

    raise NotFound(f"aging_ddr {kind} artifact not found for this job")


async def register_specialty_artifacts_from_traces(
    db: AsyncSession,
    traces: list[dict[str, Any]],
) -> int:
    """在 ``reconcile_step_traces`` 入库时幂等登记专项收尾产物至 ``job_artifact``。

    仅接受通过 ``resolve_local_artifact_path`` 白名单根校验的合法路径，
    非法/越界路径静默跳过并记 warning（不阻断主 StepTrace 回放）。
    """
    inserted = 0
    now = datetime.now(timezone.utc)

    for trace in traces:
        if str(trace.get("step_id") or "") != "aging_ddr_finish":
            continue
        if str(trace.get("status") or "").upper() != "COMPLETED":
            continue
        parsed = parse_aging_ddr_finish_output(trace.get("output"))
        if not parsed:
            continue

        job_id = _opt_int(trace.get("job_id"))
        if job_id is None:
            continue

        metrics = parsed.get("metrics") if isinstance(parsed.get("metrics"), dict) else {}
        candidates: list[tuple[str, Optional[str], Optional[int]]] = [
            (
                AGING_DDR_ARTIFACT_TYPE_JSON,
                _opt_str(parsed.get("detail_uri")),
                None,
            ),
            (
                AGING_DDR_ARTIFACT_TYPE_CSV,
                _opt_str(parsed.get("csv_uri")),
                _opt_int(metrics.get("csv_bytes")),
            ),
        ]

        for art_type, uri, size_bytes in candidates:
            if not uri:
                continue
            try:
                resolve_local_artifact_path(uri, must_exist=False)
            except ArtifactPathError as exc:
                logger.warning(
                    "specialty_artifact_skip_invalid_path job_id=%s type=%s reason=%s",
                    job_id,
                    art_type,
                    exc,
                )
                continue

            stmt = (
                pg_insert(JobArtifact)
                .values(
                    job_id=job_id,
                    storage_uri=uri[:512],
                    artifact_type=art_type,
                    size_bytes=size_bytes,
                    source_category="AGING_DDR",
                    created_at=now,
                )
                .on_conflict_do_nothing(constraint="uq_job_artifact_job_storage")
            )
            res = await db.execute(stmt)
            if res.rowcount and res.rowcount > 0:
                inserted += 1

    return inserted
