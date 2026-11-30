"""Agent 侧兼容补跑原件供给端点（#4080）。

路由只做鉴权与适配；状态机、哈希复核与超时扫在
``backend.services.compat_rerun_supply``。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import verify_agent_secret as _verify_agent
from backend.core.database import get_db
from backend.services.compat_rerun_supply import (
    CompatRerunSupplyError,
    CompatSupplyReceiptIn,
    list_agent_supply_tasks,
    record_agent_supply_receipt,
)

router = APIRouter(prefix="/api/v1/agent", tags=["agent-compat-supply"])


@router.get("/compat-rerun-supplies", response_model=ApiResponse[dict])
def list_compat_rerun_supplies(
    host_id: str,
    limit: int = Query(default=50, ge=1, le=50),
    db: Session = Depends(get_db),
    _=Depends(_verify_agent),
):
    """Agent 拉取本机待供给的兼容补跑原件（纯字节等价复制，不做 .DEC 解包）。"""
    return ok({"supplies": list_agent_supply_tasks(db, host_id=host_id, limit=limit)})


@router.post(
    "/compat-rerun-supplies/{supply_id}/receipt", response_model=ApiResponse[dict],
)
def record_compat_rerun_supply_receipt(
    supply_id: int,
    payload: CompatSupplyReceiptIn,
    db: Session = Depends(get_db),
    _=Depends(_verify_agent),
):
    """接收端重读目的目录哈希后才置 VERIFIED。"""
    try:
        result = record_agent_supply_receipt(
            db,
            supply_id=supply_id,
            host_id=payload.host_id,
            dle_id=payload.dle_id,
            destination_rel_path=payload.destination_rel_path,
            state=payload.state,
            checksum=payload.checksum,
            size_bytes=payload.size_bytes,
            attempts=payload.attempts,
            reason=payload.reason,
        )
    except CompatRerunSupplyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.detail},
        ) from exc
    db.commit()
    if result.get("error"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": result["error"],
                "message": result.get("message", "receipt not verified"),
            },
        )
    return ok(result)
