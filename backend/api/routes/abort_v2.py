"""V2-S4 U2 纯异步分级 force 中止 API 路由（#4576 / #4573）。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user_async
from backend.api.schemas.abort_v2 import V2AbortPlanRunOut, V2AbortRequest
from backend.core.database import get_async_db
from backend.services.abort_v2 import AbortV2Error, abort_plan_run_v2

router = APIRouter(prefix="/api/v2", tags=["abort-v2"])


@router.post(
    "/plan-runs/{plan_run_id}/abort",
    response_model=ApiResponse[V2AbortPlanRunOut],
)
async def post_abort_plan_run_v2(
    plan_run_id: int,
    request: Request,
    body: V2AbortRequest = Body(default_factory=V2AbortRequest),
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user_async),
) -> ApiResponse[V2AbortPlanRunOut]:
    """分级 force 中止 V2 PlanRun：PENDING 双子态分流 + 提交后 AbortCommand 发布。"""
    try:
        result = await abort_plan_run_v2(
            db,
            plan_run_id=int(plan_run_id),
            force=bool(body.force),
            skip_disarm=bool(body.skip_disarm),
            disarm_timeout_seconds=int(body.disarm_timeout_seconds),
            reason=body.reason,
            operator=str(getattr(user, "username", None) or ""),
            user_id=getattr(user, "id", None),
            request=request,
        )
    except AbortV2Error as exc:
        detail: object = {"code": exc.code, "message": exc.detail}
        if exc.payload is not None:
            detail = {**detail, **exc.payload}  # type: ignore[dict-item]
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    return ok(result)
