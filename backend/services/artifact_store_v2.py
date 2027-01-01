"""V2 对象存储预签名上传/核验/下载业务服务（ADR-0076 D1）。

遵循 ``.importlinter`` C2（不导入 fastapi/starlette），通过 ``backend.services.errors``
表达语义异常并由统一 handler 翻译为 HTTP 状态码。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
from typing import Optional

from backend.api.schemas.artifacts_v2 import (
    CompleteUploadOut,
    CompleteUploadRequest,
    PresignDownloadOut,
    PresignUploadOut,
    PresignUploadRequest,
    V2InfraHealthOut,
)
from backend.core.nats_bus import get_nats_bus, is_nats_enabled, is_nats_ready
from backend.core.object_store import (
    InvalidDigestError,
    InvalidObjectKeyError,
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    StoredObjectMeta,
    get_object_store,
    is_object_store_enabled,
    is_object_store_ready,
    validate_object_key,
    validate_sha256,
)
from backend.realtime.event_hub import is_ws_v2_enabled, publish_ui_event
from backend.core.proto_v2 import agent_v2_pb2
from backend.services.errors import (
    BadRequest,
    BatchTooLarge,
    Conflict,
    Forbidden,
    NotFound,
    ServiceUnavailable,
)

logger = logging.getLogger(__name__)

_ROLE_REQUIRED_PREFIX: dict[ObjectRole, str] = {
    ObjectRole.EVIDENCE: "runs/",
    ObjectRole.CUSTOM_ARTIFACT: "custom-artifacts/",
    ObjectRole.FIRMWARE: "firmware/",
    ObjectRole.TOOL: "tools/",
}

_CUSTOM_ARTIFACT_KEY_RE = re.compile(r"^custom-artifacts/(\d+)/jobs/(\d+)/")


@dataclass(frozen=True)
class PresignedDownloadDetail:
    download_url: str
    method: str
    bucket: str
    object_key: str
    size_bytes: int
    expires_at: datetime
    ttl_seconds: int


def _require_store(store: Optional[ObjectStoreClient]) -> ObjectStoreClient:
    if store is not None:
        return store
    if not is_object_store_enabled() or not is_object_store_ready():
        raise ServiceUnavailable(
            {
                "code": "V2_OBJECT_STORE_UNAVAILABLE",
                "message": "V2 object store is disabled or not initialised",
            }
        )
    try:
        return get_object_store()
    except ObjectStoreError as exc:
        raise ServiceUnavailable(
            {"code": "V2_OBJECT_STORE_UNAVAILABLE", "message": str(exc)}
        ) from exc


def _validate_role_scoped_key(
    role: ObjectRole,
    raw_key: str,
    *,
    plan_run_id: Optional[int] = None,
) -> str:
    try:
        safe_key = validate_object_key(raw_key)
    except InvalidObjectKeyError as exc:
        raise BadRequest({"code": "INVALID_OBJECT_KEY", "message": str(exc)}) from exc

    required_prefix = _ROLE_REQUIRED_PREFIX[role]
    if not safe_key.startswith(required_prefix):
        raise Forbidden(
            {
                "code": "OBJECT_KEY_PREFIX_FORBIDDEN",
                "message": f"role={role.value} requires key prefix {required_prefix!r}",
            }
        )
    if plan_run_id is not None and role in (ObjectRole.EVIDENCE, ObjectRole.CUSTOM_ARTIFACT):
        run_prefix = f"{required_prefix}{plan_run_id}/"
        if not safe_key.startswith(run_prefix):
            raise Forbidden(
                {
                    "code": "OBJECT_KEY_RUN_SCOPE_MISMATCH",
                    "message": f"object_key must reside under {run_prefix!r} for plan_run_id={plan_run_id}",
                }
            )
    return safe_key


def _validate_expected_sha256(raw_sha: str) -> str:
    try:
        return validate_sha256(raw_sha)
    except InvalidDigestError as exc:
        raise BadRequest({"code": "INVALID_SHA256", "message": str(exc)}) from exc


async def issue_presigned_upload(
    req: PresignUploadRequest,
    *,
    store: Optional[ObjectStoreClient] = None,
) -> PresignUploadOut:
    """校验对象键归属与大小上限，离线签发一次性 HTTP PUT 预签名 URL。"""
    client = _require_store(store)
    safe_key = _validate_role_scoped_key(req.role, req.object_key, plan_run_id=req.plan_run_id)
    _validate_expected_sha256(req.expected_sha256)

    max_bytes = int(client.settings.stp_v2_object_store_max_upload_bytes)
    if req.expected_size_bytes > max_bytes:
        raise BatchTooLarge(
            {
                "code": "OBJECT_TOO_LARGE",
                "message": f"expected_size_bytes={req.expected_size_bytes} exceeds limit={max_bytes}",
            }
        )

    grant = client.presign_put(
        role=req.role,
        object_key=safe_key,
        ttl_seconds=req.ttl_seconds,
    )
    logger.info(
        "v2_presign_upload_issued host=%s role=%s bucket=%s key=%s size=%d ttl=%ds",
        req.host_id,
        req.role.value,
        grant.bucket,
        grant.object_key,
        req.expected_size_bytes,
        grant.ttl_seconds,
    )
    return PresignUploadOut(
        upload_url=grant.url,
        method=grant.method,
        bucket=grant.bucket,
        object_key=grant.object_key,
        expires_at=grant.expires_at,
        ttl_seconds=grant.ttl_seconds,
        max_bytes=max_bytes,
    )


async def verify_completed_upload(
    req: CompleteUploadRequest,
    *,
    store: Optional[ObjectStoreClient] = None,
) -> CompleteUploadOut:
    """调用对象存储 ``stat_object`` 核验真实落盘大小，通过后可选向 NATS 发出回执事件。"""
    client = _require_store(store)
    safe_key = _validate_role_scoped_key(req.role, req.object_key, plan_run_id=req.plan_run_id)
    normalized_sha = _validate_expected_sha256(req.expected_sha256)

    try:
        meta = await client.stat_object(role=req.role, object_key=safe_key)
    except ObjectStoreError as exc:
        raise ServiceUnavailable(
            {"code": "V2_OBJECT_STORE_ERROR", "message": str(exc)}
        ) from exc

    if meta is None:
        raise NotFound(
            {
                "code": "OBJECT_NOT_FOUND",
                "message": f"object {safe_key!r} not found in bucket {client.bucket_for_role(req.role)!r}",
            }
        )

    if meta.size_bytes != req.expected_size_bytes:
        raise Conflict(
            {
                "code": "OBJECT_SIZE_MISMATCH",
                "message": (
                    f"stored size_bytes={meta.size_bytes} does not match "
                    f"expected_size_bytes={req.expected_size_bytes}"
                ),
            }
        )

    now = datetime.now(timezone.utc)
    if is_nats_ready():
        try:
            receipt = agent_v2_pb2.RepresentativeUploadReceipt(
                grant_id=f"{req.host_id}:{safe_key}",
                occurrence_key=safe_key,
                object_key=safe_key,
                sha256=normalized_sha,
                size_bytes=meta.size_bytes,
                zstd_verified=req.zstd_verified,
                uploaded_at_unix_ms=int(now.timestamp() * 1000),
                execution_epoch=req.execution_epoch or 0,
                lease_fencing_token=req.lease_fencing_token or 0,
            )
            env = agent_v2_pb2.Envelope(
                schema_version=2,
                trace_id=f"upload:{req.host_id}:{normalized_sha[:12]}",
                emitted_at_unix_ms=int(now.timestamp() * 1000),
                representative_upload_receipt=receipt,
            )
            await get_nats_bus().publish_jetstream(
                f"stp.events.artifacts.{req.role.value}.completed",
                env.SerializeToString(),
                msg_id=f"upload-complete:{meta.bucket}:{safe_key}:{normalized_sha}",
            )
        except Exception:
            logger.warning(
                "v2_upload_complete_nats_publish_failed key=%s",
                safe_key,
                exc_info=True,
            )

    if req.role == ObjectRole.CUSTOM_ARTIFACT and is_ws_v2_enabled():
        try:
            plan_run_id = req.plan_run_id
            job_id = req.job_id
            key_match = _CUSTOM_ARTIFACT_KEY_RE.match(safe_key)
            if plan_run_id is None and key_match is not None:
                plan_run_id = int(key_match.group(1))
            if job_id is None and key_match is not None:
                job_id = int(key_match.group(2))
            if plan_run_id is not None and job_id is not None:
                await publish_ui_event(
                    f"plan_run:{int(plan_run_id)}",
                    "v2.custom_artifact.uploaded",
                    {
                        "plan_run_id": int(plan_run_id),
                        "job_id": int(job_id),
                        "object_key": meta.object_key,
                        "size_bytes": int(meta.size_bytes),
                        "uploaded_at_unix_ms": int(now.timestamp() * 1000),
                    },
                )
        except Exception:
            logger.warning(
                "v2_custom_artifact_uploaded_ws_publish_failed key=%s",
                safe_key,
                exc_info=True,
            )

    return CompleteUploadOut(
        verified=True,
        bucket=meta.bucket,
        object_key=meta.object_key,
        size_bytes=meta.size_bytes,
        etag=meta.etag,
        expected_sha256=normalized_sha,
        zstd_verified=req.zstd_verified,
        verified_at=now,
    )


async def issue_presigned_download_detail(
    *,
    role: ObjectRole,
    object_key: str,
    ttl_seconds: Optional[int] = None,
    require_exists: bool = True,
    plan_run_id: Optional[int] = None,
    response_content_disposition: Optional[str] = None,
    store: Optional[ObjectStoreClient] = None,
) -> PresignedDownloadDetail:
    """单次 stat_object 核验并签发预签名 GET，额外携带 size_bytes（不改公共 Schema）。"""
    client = _require_store(store)
    safe_key = _validate_role_scoped_key(role, object_key, plan_run_id=plan_run_id)

    meta: Optional[StoredObjectMeta] = None
    if require_exists:
        try:
            meta = await client.stat_object(role=role, object_key=safe_key)
        except ObjectStoreError as exc:
            raise ServiceUnavailable(
                {"code": "V2_OBJECT_STORE_ERROR", "message": str(exc)}
            ) from exc
        if meta is None:
            raise NotFound(
                {
                    "code": "OBJECT_NOT_FOUND",
                    "message": f"object {safe_key!r} not found in bucket {client.bucket_for_role(role)!r}",
                }
            )

    if response_content_disposition:
        grant = client.presign_get(
            role=role,
            object_key=safe_key,
            ttl_seconds=ttl_seconds,
            response_headers={"response-content-disposition": response_content_disposition},
        )
    else:
        grant = client.presign_get(
            role=role,
            object_key=safe_key,
            ttl_seconds=ttl_seconds,
        )
    return PresignedDownloadDetail(
        download_url=grant.url,
        method=grant.method,
        bucket=grant.bucket,
        object_key=grant.object_key,
        size_bytes=int(meta.size_bytes) if meta is not None else 0,
        expires_at=grant.expires_at,
        ttl_seconds=grant.ttl_seconds,
    )


async def issue_presigned_download(
    *,
    role: ObjectRole,
    object_key: str,
    ttl_seconds: Optional[int] = None,
    require_exists: bool = True,
    plan_run_id: Optional[int] = None,
    response_content_disposition: Optional[str] = None,
    store: Optional[ObjectStoreClient] = None,
) -> PresignDownloadOut:
    """校验对象存在性（默认开启）并签发短时效 HTTP GET 预签名下载 URL。"""
    detail = await issue_presigned_download_detail(
        role=role,
        object_key=object_key,
        ttl_seconds=ttl_seconds,
        require_exists=require_exists,
        plan_run_id=plan_run_id,
        response_content_disposition=response_content_disposition,
        store=store,
    )
    return PresignDownloadOut(
        download_url=detail.download_url,
        method=detail.method,
        bucket=detail.bucket,
        object_key=detail.object_key,
        expires_at=detail.expires_at,
        ttl_seconds=detail.ttl_seconds,
    )


async def collect_v2_infra_health(
    *,
    store: Optional[ObjectStoreClient] = None,
) -> V2InfraHealthOut:
    """聚合 NATS JetStream 与对象存储只读健康快照（脱敏凭据）。"""
    nats_en = is_nats_enabled()
    nats_ok = is_nats_ready()
    nats_detail = None
    if nats_ok:
        try:
            nats_detail = await get_nats_bus().health_check()
        except Exception as exc:
            nats_ok = False
            nats_detail = {"connected": False, "error": str(exc)}

    store_en = is_object_store_enabled() or store is not None
    store_ok = store is not None or is_object_store_ready()
    store_detail = None
    if store_ok:
        active_store = store or get_object_store()
        try:
            store_detail = await active_store.health_check()
            store_ok = bool(store_detail.get("ready"))
        except Exception as exc:
            store_ok = False
            store_detail = {"ready": False, "error": str(exc)}

    return V2InfraHealthOut(
        nats_enabled=nats_en,
        nats_ready=nats_ok,
        object_store_enabled=store_en,
        object_store_ready=store_ok,
        nats=nats_detail,
        object_store=store_detail,
    )
