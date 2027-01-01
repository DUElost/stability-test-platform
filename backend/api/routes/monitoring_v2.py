"""V2-S4 U1 高频实时监控只读 API 路由（#4576 / #4572）。

挂载前缀：/api/v2
- 全部端点要求登录（get_current_active_user_async）；不新增 admin-only GET；
- 开关 ``STP_V2_*=0`` 时四读接口统一返回 HTTP 200 + ``v2_enabled: false``（严禁 503）；
- ``system/health`` 在服务端按角色脱敏（非 admin 剔除 nats.url / endpoint / 原始错误）；
- ``fleet/live-telemetry`` 强校验有界过滤参数（host_ids/serials ≤ 200，拒绝无过滤全桶扫描）。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user_async
from backend.api.schemas.monitoring_v2 import (
    CustomArtifactDownloadUrlOut,
    CustomArtifactListOut,
    FleetLiveTelemetryOut,
    PlanRunLiveStateOut,
    PlanRunLogMonitorOut,
    V2SystemHealthOut,
)
from backend.core.database import get_async_db
from backend.core.nats_bus import NatsBusError
from backend.services.errors import ServiceUnavailable
from backend.services.monitoring_v2 import (
    MonitoringV2Error,
    build_fleet_live_telemetry,
    build_plan_run_live_state,
    build_plan_run_log_monitor,
    build_system_health,
    fleet_degraded_payload,
    is_monitoring_v2_enabled,
    issue_plan_run_custom_artifact_download_url,
    list_plan_run_custom_artifacts,
)

router = APIRouter(prefix="/api/v2", tags=["monitoring-v2"])


def _raise_http(exc: MonitoringV2Error) -> None:
    detail: object = {"code": exc.code, "message": exc.detail}
    if exc.payload is not None:
        detail = {**detail, **exc.payload}  # type: ignore[dict-item]
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


def _split_filters(raw_values: Optional[list[str]]) -> list[str]:
    """支持重复 query 参数与逗号分隔两种有界过滤写法，保序去重。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_values or []:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


@router.get(
    "/system/health",
    response_model=ApiResponse[V2SystemHealthOut],
)
async def get_v2_system_health(
    db: AsyncSession = Depends(get_async_db),
    user: User = Depends(get_current_active_user_async),
) -> ApiResponse[V2SystemHealthOut]:
    """聚合 V2 全消费器健康与导出计数；非 admin 服务端剔除 URL/endpoint/原始错误。"""
    if not is_monitoring_v2_enabled():
        return ok(V2SystemHealthOut(v2_enabled=False))
    try:
        result = await build_system_health(
            db, is_admin=(getattr(user, "role", None) == "admin"),
        )
    except MonitoringV2Error as exc:
        _raise_http(exc)
    return ok(V2SystemHealthOut.model_validate(result))


@router.get(
    "/fleet/live-telemetry",
    response_model=ApiResponse[FleetLiveTelemetryOut],
)
async def get_v2_fleet_live_telemetry(
    host_ids: Optional[list[str]] = Query(default=None),
    serials: Optional[list[str]] = Query(default=None),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[FleetLiveTelemetryOut]:
    """有界读取机队实时 KV 遥测（强制显式过滤且单次 ≤ 200 选择器）。"""
    if not is_monitoring_v2_enabled():
        return ok(FleetLiveTelemetryOut(
            v2_enabled=False, kv_available=False, degraded=True, degraded_code="V2_DISABLED",
        ))
    try:
        result = await build_fleet_live_telemetry(
            host_ids=_split_filters(host_ids),
            serials=_split_filters(serials),
            max_items=200,
        )
    except MonitoringV2Error as exc:
        _raise_http(exc)
    except (ServiceUnavailable, NatsBusError):
        result = fleet_degraded_payload(reason="V2_KV_UNAVAILABLE")
    return ok(FleetLiveTelemetryOut.model_validate(result))


@router.get(
    "/plan-runs/{plan_run_id}/live-state",
    response_model=ApiResponse[PlanRunLiveStateOut],
)
async def get_v2_plan_run_live_state(
    plan_run_id: int,
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[PlanRunLiveStateOut]:
    """聚合 KV job_progress + v2_job_stream_state 的六阶段进度、LaunchReceipt 与盲态。"""
    if not is_monitoring_v2_enabled():
        return ok(PlanRunLiveStateOut(v2_enabled=False, plan_run_id=plan_run_id))
    try:
        result = await build_plan_run_live_state(db, plan_run_id)
    except MonitoringV2Error as exc:
        _raise_http(exc)
    return ok(PlanRunLiveStateOut.model_validate(result))


@router.get(
    "/plan-runs/{plan_run_id}/log-monitor",
    response_model=ApiResponse[PlanRunLogMonitorOut],
)
async def get_v2_plan_run_log_monitor(
    plan_run_id: int,
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[PlanRunLogMonitorOut]:
    """聚合主机盲态告警、实时去重 Count/DeviceCount、风险分级与代表证据直传状态。"""
    if not is_monitoring_v2_enabled():
        return ok(PlanRunLogMonitorOut(v2_enabled=False, plan_run_id=plan_run_id))
    try:
        result = await build_plan_run_log_monitor(db, plan_run_id)
    except MonitoringV2Error as exc:
        _raise_http(exc)
    return ok(PlanRunLogMonitorOut.model_validate(result))


@router.get(
    "/plan-runs/{plan_run_id}/custom-artifacts",
    response_model=ApiResponse[CustomArtifactListOut],
)
async def get_v2_plan_run_custom_artifacts(
    plan_run_id: int,
    job_id: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=200, ge=1, le=500),
    cursor: Optional[str] = Query(default=None, max_length=512),
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[CustomArtifactListOut]:
    """登录态（含非 admin）只读列举 4C 自定义产物；S3 异常 200 降级脱敏，V2 关 200 v2_enabled=false。"""
    try:
        result = await list_plan_run_custom_artifacts(
            db,
            plan_run_id,
            job_id=job_id,
            limit=limit,
            cursor=cursor,
        )
    except MonitoringV2Error as exc:
        _raise_http(exc)
    return ok(CustomArtifactListOut.model_validate(result))


@router.get(
    "/plan-runs/{plan_run_id}/custom-artifacts/download-url",
    response_model=ApiResponse[CustomArtifactDownloadUrlOut],
)
async def get_v2_plan_run_custom_artifact_download_url(
    plan_run_id: int,
    object_key: str = Query(..., max_length=512),
    ttl_seconds: int = Query(default=300, ge=60, le=900),
    db: AsyncSession = Depends(get_async_db),
    _user: User = Depends(get_current_active_user_async),
) -> ApiResponse[CustomArtifactDownloadUrlOut]:
    """登录态（含非 admin）签发 4C 产物短时效下载 URL（plan_run_id 围栏 + 服务端脱敏）。"""
    try:
        result = await issue_plan_run_custom_artifact_download_url(
            db,
            plan_run_id,
            object_key=object_key,
            ttl_seconds=ttl_seconds,
        )
    except MonitoringV2Error as exc:
        _raise_http(exc)
    return ok(CustomArtifactDownloadUrlOut.model_validate(result))
