"""V2 零挂载对象存储预签名传输 API 路由（ADR-0076 D1）。

所有端点默认在 ``STP_V2_OBJECT_STORE_ENABLED=0`` 时返回 503（零影响现网 V1），
在 8.31 预演场与后续生产 15.4 MinIO 启用后供 Agent 直传固件/工具/代表日志。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import verify_agent_secret
from backend.api.schemas.artifacts_v2 import (
    CompleteUploadOut,
    CompleteUploadRequest,
    PresignDownloadOut,
    PresignUploadOut,
    PresignUploadRequest,
    V2InfraHealthOut,
)
from backend.core.object_store import ObjectRole
from backend.services.artifact_store_v2 import (
    collect_v2_infra_health,
    issue_presigned_download,
    issue_presigned_upload,
    verify_completed_upload,
)

router = APIRouter(prefix="/api/v2/artifacts", tags=["artifacts-v2"])


@router.post(
    "/presign-upload",
    response_model=ApiResponse[PresignUploadOut],
)
async def presign_upload_endpoint(
    payload: PresignUploadRequest,
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[PresignUploadOut]:
    result = await issue_presigned_upload(payload)
    return ok(result)


@router.post(
    "/complete-upload",
    response_model=ApiResponse[CompleteUploadOut],
)
async def complete_upload_endpoint(
    payload: CompleteUploadRequest,
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[CompleteUploadOut]:
    result = await verify_completed_upload(payload)
    return ok(result)


@router.get(
    "/presign-download",
    response_model=ApiResponse[PresignDownloadOut],
)
async def presign_download_endpoint(
    role: ObjectRole = Query(...),
    object_key: str = Query(..., min_length=1, max_length=512),
    ttl_seconds: Optional[int] = Query(default=None, ge=60, le=3600),
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[PresignDownloadOut]:
    result = await issue_presigned_download(
        role=role,
        object_key=object_key,
        ttl_seconds=ttl_seconds,
    )
    return ok(result)


@router.get(
    "/infra-health",
    response_model=ApiResponse[V2InfraHealthOut],
)
async def v2_infra_health_endpoint(
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[V2InfraHealthOut]:
    result = await collect_v2_infra_health()
    return ok(result)
