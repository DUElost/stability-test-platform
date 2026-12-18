"""V2 根任务树三维结束投影与双平台 JIRA 交付引擎 API 路由（ADR-0077 D1/D2）。

挂载前缀：/api/v2/delivery
- 全部端点要求登录（get_current_active_user）；
- 查询端点只读聚合 PostgreSQL 实时事实表，零写副作用；
- A 段冻结预览包恒标 PENDING_EXPORT，不写 15.4 共享根、不调外部 merge CLI；
- B 段导出执行器与前端工作台分别归属 V2-S3-U4 / V2-S4。

本文件为纯异步路由（AsyncSession / get_async_db），满足 ADR-0074 D2 同步 DB 棘轮。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user
from backend.api.schemas.delivery_v2 import (
    DeliveryV2FreezePackageIn,
    DeliveryV2PackageListItemOut,
    DeliveryV2PackageOut,
    DeliveryV2ProjectionOut,
)
from backend.core.database import get_async_db
from backend.services.delivery_v2 import (
    DeliveryV2Error,
    build_root_tree_projection,
    create_freeze_package,
    get_freeze_package_detail,
    list_freeze_packages,
    resolve_freeze_package_download_file,
)

router = APIRouter(prefix="/api/v2/delivery", tags=["delivery-v2"])


def _raise_http(exc: DeliveryV2Error) -> None:
    detail: object = (
        {"code": exc.code, "message": exc.detail, **(exc.payload or {})}
        if exc.payload is not None
        else {"code": exc.code, "message": exc.detail}
    )
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


@router.get(
    "/plan-runs/{plan_run_id}/projection",
    response_model=ApiResponse[DeliveryV2ProjectionOut],
)
async def get_delivery_projection(
    plan_run_id: int,
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user),
):
    """只读根任务树三维结束投影（执行态 x 日志收敛态 x 交付态）。"""
    try:
        result = await build_root_tree_projection(db, plan_run_id=plan_run_id)
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2ProjectionOut.model_validate(result))


@router.post(
    "/freeze-packages",
    response_model=ApiResponse[DeliveryV2PackageOut],
)
async def post_freeze_package(
    body: DeliveryV2FreezePackageIn,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user),
):
    """创建 A 段只读冻结预览包（强门禁 + 双平台按 Build 切片，恒标 PENDING_EXPORT）。"""
    try:
        manifest = await create_freeze_package(
            db,
            root_plan_run_id=body.root_plan_run_id,
            plan_run_id=body.plan_run_id,
            confirm_known_gaps=body.confirm_known_gaps,
            user_id=getattr(user, "id", None),
            username=getattr(user, "username", None),
            request=request,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2PackageOut.model_validate(manifest))


@router.get(
    "/freeze-packages",
    response_model=ApiResponse[list[DeliveryV2PackageListItemOut]],
)
async def get_freeze_packages(
    root_plan_run_id: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user),
):
    """列出近期冻结交付包摘要（可按根任务树过滤）。"""
    try:
        items = await list_freeze_packages(
            db, root_plan_run_id=root_plan_run_id, limit=limit,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok([DeliveryV2PackageListItemOut.model_validate(item) for item in items])


@router.get(
    "/freeze-packages/{package_id}",
    response_model=ApiResponse[DeliveryV2PackageOut],
)
async def get_freeze_package(
    package_id: str,
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user),
):
    """读取冻结交付包 manifest 详情（校验 manifest_sha256 完整性）。"""
    try:
        detail = await get_freeze_package_detail(db, package_id)
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2PackageOut.model_validate(detail))


@router.get("/freeze-packages/{package_id}/files/{artifact_kind}")
async def download_freeze_package_file(
    package_id: str,
    artifact_kind: str,
    slice_key: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user),
):
    """按白名单下载 A 段冻结产物（manifest / preview_xls / review_workbook）。"""
    try:
        path, filename, media_type = await resolve_freeze_package_download_file(
            db, package_id, artifact_kind, slice_key=slice_key,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return FileResponse(path=str(path), filename=filename, media_type=media_type)
