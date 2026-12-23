"""V2 根任务树三维结束投影与双平台 JIRA 交付引擎 API 路由（ADR-0077 D1/D2）。

挂载前缀：/api/v2/delivery
- 全部端点要求登录（get_current_active_user_async）；
- 查询端点只读聚合 PostgreSQL 实时事实表，零写副作用；
- A 段冻结预览包恒标 PENDING_EXPORT，不写 15.4 共享根、不调外部 merge CLI；
- B 段导出执行器与前端工作台分别归属 V2-S3-U4 / V2-S4。

本文件为纯异步路由（AsyncSession / get_async_db），满足 ADR-0074 D2 同步 DB 棘轮。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user_async
from backend.api.schemas.delivery_v2 import (
    DeliveryV2ExportCancelIn,
    DeliveryV2ExportClaimIn,
    DeliveryV2ExportClaimOut,
    DeliveryV2ExportCompleteIn,
    DeliveryV2ExportOut,
    DeliveryV2ExportRequestIn,
    DeliveryV2FreezePackageIn,
    DeliveryV2PackageListItemOut,
    DeliveryV2PackageOut,
    DeliveryV2ProjectionOut,
    DeliveryV2RenderFinalXlsIn,
    DeliveryV2RenderFinalXlsOut,
)
from backend.core.database import get_async_db
from backend.services.delivery_export_v2 import (
    cancel_delivery_export,
    claim_delivery_export,
    complete_delivery_export,
    get_delivery_export,
    list_delivery_exports_for_package,
    render_delivery_export_final_xls,
    request_delivery_export,
    verify_exporter_token,
)
from backend.services.delivery_v2 import (
    DeliveryV2Error,
    build_root_tree_projection,
    create_freeze_package,
    get_freeze_package_detail,
    list_freeze_packages,
    resolve_freeze_package_download_payload,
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
    _user: User = Depends(get_current_active_user_async),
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
    user: User = Depends(get_current_active_user_async),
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
    _user: User = Depends(get_current_active_user_async),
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
    _user: User = Depends(get_current_active_user_async),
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
    _user: User = Depends(get_current_active_user_async),
):
    """按白名单下载 A 段冻结产物（兼容 local 文件与零挂载 object_store 字节流）。"""
    try:
        path, content, filename, media_type = await resolve_freeze_package_download_payload(
            db, package_id, artifact_kind, slice_key=slice_key,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    if path is not None:
        return FileResponse(path=str(path), filename=filename, media_type=media_type)
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    return Response(
        content=content or b"",
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# ── B 段受控导出端点（人工触发 + 15.4/8.31 本机 stp-exporter 回调）──────────────


@router.post(
    "/freeze-packages/{package_id}/exports",
    response_model=ApiResponse[DeliveryV2ExportOut],
)
async def post_delivery_export(
    package_id: str,
    body: DeliveryV2ExportRequestIn,
    request: Request,
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user_async),
):
    """人工触发 B 段受控导出（强校验 manifest_sha256 并派发至 15.4/8.31 stp-exporter）。"""
    try:
        result = await request_delivery_export(
            db,
            package_id,
            manifest_sha256=body.manifest_sha256,
            target_folder_name=body.target_folder_name,
            merge_strategy=body.merge_strategy,
            vendor_path_prefix=body.vendor_path_prefix,
            user_id=getattr(user, "id", None),
            username=getattr(user, "username", None),
            request=request,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2ExportOut.model_validate(result))


@router.get(
    "/freeze-packages/{package_id}/exports",
    response_model=ApiResponse[list[DeliveryV2ExportOut]],
)
async def get_package_delivery_exports(
    package_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
):
    """列出指定冻结包的 B 段受控导出历史。"""
    try:
        items = await list_delivery_exports_for_package(db, package_id, limit=limit)
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok([DeliveryV2ExportOut.model_validate(item) for item in items])


@router.get(
    "/exports/{export_id}",
    response_model=ApiResponse[DeliveryV2ExportOut],
)
async def get_delivery_export_status(
    export_id: str,
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
):
    """查询单个 B 段受控导出任务状态与回执。"""
    try:
        result = await get_delivery_export(db, export_id)
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2ExportOut.model_validate(result))


@router.post(
    "/exports/{export_id}/cancel",
    response_model=ApiResponse[DeliveryV2ExportOut],
)
async def post_cancel_delivery_export(
    export_id: str,
    request: Request,
    body: Optional[DeliveryV2ExportCancelIn] = None,
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user_async),
):
    """取消僵死导出任务释放局部唯一索引锁（保持冻结包 PENDING_EXPORT 可立即重发）。"""
    try:
        result = await cancel_delivery_export(
            db,
            export_id,
            force=bool(body.force) if body is not None else False,
            reason=body.reason if body is not None else None,
            is_admin=(getattr(user, "role", None) == "admin"),
            user_id=getattr(user, "id", None),
            username=getattr(user, "username", None),
            request=request,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2ExportOut.model_validate(result))


@router.post(
    "/exports/{export_id}/claim",
    response_model=ApiResponse[DeliveryV2ExportClaimOut],
)
async def post_claim_delivery_export(
    export_id: str,
    body: DeliveryV2ExportClaimIn,
    x_stp_exporter_token: Optional[str] = Header(default=None, alias="X-STP-Exporter-Token"),
    db: AsyncSession = Depends(get_async_db),
):
    """15.4/8.31 stp-exporter 原子认领导出任务并获取新鲜预签名 GET URL。"""
    try:
        verify_exporter_token(x_stp_exporter_token)
        result = await claim_delivery_export(
            db, export_id, exporter_host_id=body.exporter_host_id,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2ExportClaimOut.model_validate(result))


@router.post(
    "/exports/{export_id}/render-final-xls",
    response_model=ApiResponse[DeliveryV2RenderFinalXlsOut],
)
async def post_render_delivery_export_final_xls(
    export_id: str,
    body: DeliveryV2RenderFinalXlsIn,
    x_stp_exporter_token: Optional[str] = Header(default=None, alias="X-STP-Exporter-Token"),
    db: AsyncSession = Depends(get_async_db),
):
    """15.4/8.31 stp-exporter 回传已验证的本盘 Path，拉取控制面同源 xlwt 终稿 .xls。"""
    try:
        verify_exporter_token(x_stp_exporter_token)
        result = await render_delivery_export_final_xls(
            db,
            export_id,
            attempt=body.attempt,
            exporter_host_id=body.exporter_host_id,
            slices=[s.model_dump() for s in body.slices],
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2RenderFinalXlsOut.model_validate(result))


@router.post(
    "/exports/{export_id}/complete",
    response_model=ApiResponse[DeliveryV2ExportOut],
)
async def post_complete_delivery_export(
    export_id: str,
    body: DeliveryV2ExportCompleteIn,
    x_stp_exporter_token: Optional[str] = Header(default=None, alias="X-STP-Exporter-Token"),
    db: AsyncSession = Depends(get_async_db),
):
    """15.4/8.31 stp-exporter 上报终态回执，原子推进冻结包至 EXPORTED（失败则保持 PENDING_EXPORT）。"""
    try:
        verify_exporter_token(x_stp_exporter_token)
        result = await complete_delivery_export(
            db,
            export_id,
            attempt=body.attempt,
            exporter_host_id=body.exporter_host_id,
            status=body.status,
            manifest_sha256=body.manifest_sha256,
            receipt=body.receipt,
            error_code=body.error_code,
            error_detail=body.error_detail,
        )
    except DeliveryV2Error as exc:
        _raise_http(exc)
    return ok(DeliveryV2ExportOut.model_validate(result))
