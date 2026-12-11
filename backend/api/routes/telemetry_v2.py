"""V2 心跳 KV 卸载与零同步 RPC 准入评估 API 路由（ADR-0074 D3 & D4）。

所有端点默认受开关门控（``STP_V2_TELEMETRY_KV_ENABLED=0`` / ``STP_V2_ADMISSION_ENABLED=0``），
未启用时明确返回 503，确保现网 V1 零行为变化。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import verify_agent_secret
from backend.api.schemas.telemetry_v2 import (
    AdmissionEvaluateOut,
    HostCapabilitiesIn,
    HostCapabilitiesOut,
    HostPresenceOut,
    V2HeartbeatOut,
    V2HeartbeatRequest,
)
from backend.services.admission_v2 import (
    evaluate_plan_run_readiness_v2,
    is_admission_v2_enabled,
)
from backend.services.errors import ServiceUnavailable
from backend.services.telemetry_kv import (
    ingest_host_telemetry_v2,
    is_telemetry_kv_enabled,
    publish_host_capabilities,
    read_host_presence,
)

router = APIRouter(prefix="/api/v2", tags=["telemetry-admission-v2"])


def _require_telemetry_kv_enabled() -> None:
    if not is_telemetry_kv_enabled():
        raise ServiceUnavailable(
            {
                "code": "V2_TELEMETRY_KV_DISABLED",
                "message": "V2 telemetry KV offload is disabled (set STP_V2_TELEMETRY_KV_ENABLED=1)",
            }
        )


def _require_admission_v2_enabled() -> None:
    if not is_admission_v2_enabled():
        raise ServiceUnavailable(
            {
                "code": "V2_ADMISSION_DISABLED",
                "message": "V2 zero-RPC admission is disabled (set STP_V2_ADMISSION_ENABLED=1)",
            }
        )


@router.post(
    "/telemetry/heartbeat",
    response_model=ApiResponse[V2HeartbeatOut],
)
async def v2_telemetry_heartbeat(
    payload: V2HeartbeatRequest,
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[V2HeartbeatOut]:
    _require_telemetry_kv_enabled()
    result = await ingest_host_telemetry_v2(payload)
    return ok(result)


@router.post(
    "/telemetry/capabilities",
    response_model=ApiResponse[HostCapabilitiesOut],
)
async def v2_telemetry_capabilities(
    payload: HostCapabilitiesIn,
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[HostCapabilitiesOut]:
    _require_telemetry_kv_enabled()
    result = await publish_host_capabilities(payload)
    return ok(result)


@router.get(
    "/telemetry/hosts/{host_id}/presence",
    response_model=ApiResponse[HostPresenceOut],
)
async def v2_host_presence(
    host_id: str,
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[HostPresenceOut]:
    _require_telemetry_kv_enabled()
    result = await read_host_presence(host_id)
    return ok(result)


@router.post(
    "/admission/evaluate/{plan_run_id}",
    response_model=ApiResponse[AdmissionEvaluateOut],
)
async def v2_admission_evaluate(
    plan_run_id: int,
    publish_sync_commands: bool = Query(default=False),
    _: bool = Depends(verify_agent_secret),
) -> ApiResponse[AdmissionEvaluateOut]:
    _require_admission_v2_enabled()
    result = await evaluate_plan_run_readiness_v2(
        plan_run_id,
        publish_sync_commands=publish_sync_commands,
    )
    return ok(result)
