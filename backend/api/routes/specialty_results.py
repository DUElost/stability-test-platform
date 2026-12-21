"""专项结果结构化读取与受控产物下载路由（ADR-0079 / #4467）。

独立于 ``plan_runs.py`` 保持路由薄壳；业务逻辑位于
``backend.services.specialty_result_projection``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user
from backend.api.schemas.specialty_result import AgingDdrRunSummaryOut
from backend.core.artifact_paths import (
    ArtifactPathError,
    ArtifactPathNotFoundError,
    resolve_local_artifact_path,
)
from backend.core.database import get_async_db
from backend.services.errors import NotFound
from backend.services.specialty_result_projection import (
    build_aging_ddr_run_summary,
    resolve_aging_ddr_artifact_download_uri,
)

router = APIRouter(prefix="/api/v1", tags=["plan-runs"])


@router.get(
    "/plan-runs/{run_id}/specialty-results/aging-ddr",
    response_model=ApiResponse[AgingDdrRunSummaryOut],
)
async def get_plan_run_aging_ddr_results(
    run_id: int,
    db: AsyncSession = Depends(get_async_db),
    _current_user: User = Depends(get_current_active_user),
):
    """ADR-0079 / #4467：返回 PlanRun 级 Aging DDR 聚合摘要与单机明细。"""
    try:
        return ok(await build_aging_ddr_run_summary(db, run_id))
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.get(
    "/plan-runs/{run_id}/jobs/{job_id}/specialty-artifacts/{kind}/download",
)
async def download_plan_run_specialty_artifact(
    run_id: int,
    job_id: int,
    kind: Literal["csv", "json"],
    db: AsyncSession = Depends(get_async_db),
    _current_user: User = Depends(get_current_active_user),
):
    """ADR-0079 / #4467：受控下载单机 Aging DDR 报告（CSV / JSON），校验归属与白名单根目录。"""
    try:
        storage_uri, media_type = await resolve_aging_ddr_artifact_download_uri(
            db, run_id=run_id, job_id=job_id, kind=kind,
        )
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None

    try:
        local_path: Path = resolve_local_artifact_path(storage_uri, must_exist=True)
    except ArtifactPathNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    return FileResponse(
        path=str(local_path),
        filename=local_path.name,
        media_type=media_type,
    )
