"""B14 U1 影子读路由 — 独立于 plan_runs.py 避免突破行数封顶（#736）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ok
from backend.api.routes.auth import User, get_current_active_user
from backend.core.database import get_async_db
from backend.services.segment_evidence import build_plan_run_segment_evidence_shadow

router = APIRouter(prefix="/api/v1", tags=["plan-runs"])


@router.get("/plan-runs/{run_id}/segment-evidence-shadow")
async def get_plan_run_segment_evidence_shadow(
    run_id: int,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_async_db),
    _current_user: User = Depends(get_current_active_user),
):
    """B14 U1 影子读接口：返回跑次内段级投影与全量聚合摘要。"""
    return ok(
        await build_plan_run_segment_evidence_shadow(
            db, run_id, limit=limit, offset=offset
        )
    )
