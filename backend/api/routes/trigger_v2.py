"""V2-S5 无前端触发 API 路由（#4683 v1.3 / #4686 / #4687）。

挂载前缀：``/api/v2/triggers``
- 暴露 4 个端点：``GET /catalog``、``GET /devices``、``POST /preview``、``POST /dispatch``；
  不新增 admin-only GET；
- 全部端点强制 ``Depends(get_async_db)`` 与 ``Depends(get_current_active_user_async)``，
  返回 ``ApiResponse[具体模型]``；``/api/v2/*`` 写路由天然受 ``CSRFOriginMiddleware`` 保护；
- 开关 ``STP_V2_*=0``：GET 返回 HTTP 200 + ``v2_enabled=false``（零 NATS 连接/查询），
  POST /preview 与 POST /dispatch 返回 HTTP 503 ``V2_TRIGGER_DISABLED``。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user_async
from backend.api.schemas.trigger_v2 import (
    TriggerCatalogOut,
    TriggerDevicesOut,
    TriggerDispatchIn,
    TriggerDispatchOut,
    TriggerV2PreviewIn,
    TriggerV2PreviewOut,
)
from backend.core.database import get_async_db
from backend.services.trigger_v2 import (
    TriggerV2Error,
    build_trigger_catalog_async,
    build_trigger_devices_async,
    build_trigger_preview_async,
    dispatch_trigger_v2_async,
)

router = APIRouter(prefix="/api/v2/triggers", tags=["triggers-v2"])


def _raise_http(exc: TriggerV2Error) -> None:
    detail: object = {"code": exc.code, "message": exc.detail}
    if exc.payload is not None:
        detail = {**detail, **exc.payload}  # type: ignore[dict-item]
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


def _split_filters(raw_values: Optional[list[str]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_values or []:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def _parse_int_filters(raw_values: Optional[list[str]], *, name: str) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for token in _split_filters(raw_values):
        try:
            value = int(token)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "INVALID_QUERY_PARAM",
                    "message": f"{name} must be a comma-separated list of integers",
                },
            ) from exc
        if value > 0 and value not in seen:
            seen.add(value)
            out.append(value)
    return out


@router.get(
    "/catalog",
    response_model=ApiResponse[TriggerCatalogOut],
)
async def get_trigger_catalog(
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[TriggerCatalogOut]:
    """列出可用项目、专项、脚本活跃版本、活跃 wifi 网络池与 MTBF 套件摘要（脱敏）。"""
    try:
        result = await build_trigger_catalog_async(db)
    except TriggerV2Error as exc:
        _raise_http(exc)
    return ok(result)


@router.get(
    "/devices",
    response_model=ApiResponse[TriggerDevicesOut],
)
async def get_trigger_devices(
    limit: int = Query(default=100, ge=1, le=200),
    device_ids: Optional[list[str]] = Query(default=None),
    serials: Optional[list[str]] = Query(default=None),
    platform: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[TriggerDevicesOut]:
    """列出候选设备实时可用性、租约/欠账与排队占用状态（脱敏）。"""
    try:
        result = await build_trigger_devices_async(
            db,
            limit=limit,
            device_ids=_parse_int_filters(device_ids, name="device_ids"),
            serials=_split_filters(serials),
            platform=(platform or "").strip() or None,
        )
    except TriggerV2Error as exc:
        _raise_http(exc)
    return ok(result)


@router.post(
    "/preview",
    response_model=ApiResponse[TriggerV2PreviewOut],
)
async def post_trigger_preview(
    body: TriggerV2PreviewIn,
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[TriggerV2PreviewOut]:
    """零副作用干跑预检：编译唯一规范 ``v2_steps``、硬门禁与不可变确认指纹。"""
    try:
        result = await build_trigger_preview_async(db, body)
    except TriggerV2Error as exc:
        _raise_http(exc)
    return ok(result)


@router.post(
    "/dispatch",
    response_model=ApiResponse[TriggerDispatchOut],
)
async def post_trigger_dispatch(
    body: TriggerDispatchIn,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user_async),
) -> ApiResponse[TriggerDispatchOut]:
    """原子入队派发 V2 触发：锁内复算确认指纹、按用户作用域幂等、审计留痕。"""
    try:
        result = await dispatch_trigger_v2_async(
            db, body, user=user, request=request
        )
    except TriggerV2Error as exc:
        _raise_http(exc)
    return ok(result)
