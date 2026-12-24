"""V2 B 段受控导出控制面编排、围栏续租、终稿 XLS 渲染与原子回执落库（ADR-0076 D4 / ADR-0077 D3）。

职责边界：
- 零挂载编排：控制面绝不跨网拷贝代表日志，也不挂载 15.4 CIFS；仅负责强校验
  ``manifest_sha256`` / ``target_folder_name`` / ``merge_strategy``、签发短时效
  ``stp-evidence`` 预签名 GET URL 并经 NATS JetStream ``STP_JOBS`` 派发给 15.4/8.31
  本机常驻的零 CGo ``stp-exporter``；
- 物理隔离防覆盖：每个交付切片按 ``<export_root>/<target_folder_name>/<platform>_<build_slug>/``
  独立落盘并带独立终稿文件名，彻底根治多 Build 覆盖（#4266）；
- 同源终稿渲染：15.4/8.31 本机解压校验全部代表证据并确认本盘 Path 可达后，回调控制面
  复用 ``delivery_v2.render_final_form_xls_bytes``（唯一登记 ``xlwt``）渲染 100% 字节兼容
  的 15 列终稿 ``.xls``，返回本机验签后原子写盘与备份；
- 围栏与原子收敛：每次认领单调递增 ``attempt`` 围栏，旧执行器迟到回执一律 409 拒绝；
  仅当全部切片落盘校验通过并回报 ``SUCCEEDED`` 时，单事务推进 ``v2_delivery_package.status``
  由 ``PENDING_EXPORT`` 至 ``EXPORTED``；任何失败均保持 ``PENDING_EXPORT`` 可重试；
- 纯异步数据库访问（AsyncSession，零同步 DB 回流）且不导入 FastAPI/Starlette（C2 分层）。
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
from pathlib import Path
import posixpath
import re
from typing import Any, Mapping, Optional, Sequence
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.nats_bus import NatsBus, get_nats_bus, is_nats_enabled, is_nats_ready
from backend.core.object_store import (
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    get_object_store,
    is_object_store_enabled,
    is_object_store_ready,
    validate_object_key,
    validate_sha256,
)
from backend.core.settings.v2_infra import get_delivery_v2_export_settings
from backend.models.delivery_v2 import V2DeliveryExport, V2DeliveryPackage
from backend.realtime.event_hub import is_ws_v2_enabled, publish_ui_event
from backend.services.audit_writer import record_audit_async
from backend.services.delivery_v2 import (
    PACKAGE_STATUS_EXPORTED,
    DeliveryV2Error,
    compute_manifest_sha256,
    load_frozen_package_manifest,
    render_final_form_xls_bytes,
)

logger = logging.getLogger(__name__)

EXPORT_STATUS_PENDING = "PENDING"
EXPORT_STATUS_RUNNING = "RUNNING"
EXPORT_STATUS_SUCCEEDED = "SUCCEEDED"
EXPORT_STATUS_FAILED = "FAILED"

EXPORT_ERROR_CANCELLED_BY_OPERATOR = "cancelled_by_operator"
EXPORT_ERROR_RECLAIMED_STALE_PENDING = "delivery_export_reclaimed_stale_pending"
EXPORT_ERROR_RECLAIMED_EXPIRED_RUNNING = "delivery_export_reclaimed_expired_running"

# 惰性回收受控阈值（#4624 U5）：PENDING 行 claim_expires_at 恒为空，created_at 超过
# 该时长仍未被认领即判僵死；RUNNING 行按 claim_expires_at <= now 判过期。
PENDING_EXPORT_STALE_TIMEOUT = timedelta(seconds=300)

EXPORT_DISPATCH_SCHEMA = "stp.v2_delivery_export_dispatch"
EXPORT_DISPATCH_SCHEMA_VERSION = "1.0"
EXPORT_RECEIPT_SCHEMA = "stp.v2_delivery_export_receipt"
EXPORT_RECEIPT_SCHEMA_VERSION = "1.0"

_MERGE_STRATEGIES = frozenset({"create_new", "merge_existing"})
_SUPPORTED_EXPORT_PLATFORMS = frozenset({"mtk", "unisoc"})
_EXPORT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$")
_SAFE_FOLDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,159}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_PRIVATE_IP_DOT_RE = re.compile(
    r"(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3})"
)
_PRIVATE_IP_DASH_RE = re.compile(
    r"(?:10-\d{1,3}-\d{1,3}-\d{1,3}"
    r"|172-(?:1[6-9]|2\d|3[01])-\d{1,3}-\d{1,3}"
    r"|192-168-\d{1,3}-\d{1,3})"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    value = _as_utc(dt)
    return value.isoformat() if value is not None else None


# ── 输入强校验（ADR-0077 D3.1）───────────────────────────────────────────────


def validate_export_id(export_id: str) -> str:
    cleaned = (export_id or "").strip()
    if not _EXPORT_ID_RE.match(cleaned):
        raise DeliveryV2Error(
            400, "delivery_invalid_export_id", f"invalid export_id: {export_id!r}",
        )
    return cleaned


def validate_target_folder_name(name: str) -> str:
    """校验人工显式目标目录名：禁穿越、控制字符、内网 IP、空白与特殊分隔符。"""
    if not isinstance(name, str):
        raise DeliveryV2Error(
            400, "delivery_invalid_target_folder", "target_folder_name must be a string",
        )
    cleaned = name.strip()
    if not cleaned:
        raise DeliveryV2Error(
            400, "delivery_invalid_target_folder", "target_folder_name must not be empty",
        )
    if cleaned != name:
        raise DeliveryV2Error(
            400,
            "delivery_invalid_target_folder",
            "target_folder_name must not have leading/trailing whitespace",
        )
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise DeliveryV2Error(
            400,
            "delivery_invalid_target_folder",
            "target_folder_name must not contain path separators or '..'",
        )
    if _CONTROL_CHAR_RE.search(cleaned):
        raise DeliveryV2Error(
            400,
            "delivery_invalid_target_folder",
            "target_folder_name must not contain control characters",
        )
    if _PRIVATE_IP_DOT_RE.search(cleaned) or _PRIVATE_IP_DASH_RE.search(cleaned):
        raise DeliveryV2Error(
            400,
            "delivery_invalid_target_folder",
            "target_folder_name must not embed private/intranet IP literals",
        )
    if not _SAFE_FOLDER_RE.match(cleaned):
        raise DeliveryV2Error(
            400,
            "delivery_invalid_target_folder",
            "target_folder_name must be a single safe path segment",
        )
    return cleaned


def validate_merge_strategy(strategy: str) -> str:
    if not isinstance(strategy, str) or strategy not in _MERGE_STRATEGIES:
        raise DeliveryV2Error(
            400,
            "delivery_invalid_merge_strategy",
            "merge_strategy must be literal 'create_new' or 'merge_existing'",
        )
    return strategy


def validate_vendor_path_prefix(prefix: Optional[str]) -> str:
    raw = (
        prefix
        if prefix is not None
        else get_delivery_v2_export_settings().stp_v2_delivery_export_vendor_prefix
    )
    cleaned = str(raw or "").strip()
    if (
        not cleaned
        or not cleaned.startswith("/")
        or "\\" in cleaned
        or _CONTROL_CHAR_RE.search(cleaned)
        or ".." in cleaned.split("/")
    ):
        raise DeliveryV2Error(
            400,
            "delivery_invalid_vendor_prefix",
            "vendor_path_prefix must be a normalized absolute POSIX path",
        )
    # 折叠连续斜杠并做 posixpath.normpath，与 Go 侧 path.Clean 保持 100% 一致
    collapsed = re.sub(r"/+", "/", cleaned)
    normalized = posixpath.normpath(collapsed).rstrip("/")
    if not normalized or not normalized.startswith("/"):
        raise DeliveryV2Error(
            400,
            "delivery_invalid_vendor_prefix",
            "vendor_path_prefix must not be root '/'",
        )
    return normalized


def _validate_safe_segment(raw: str, *, field_name: str) -> str:
    cleaned = str(raw or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or _CONTROL_CHAR_RE.search(cleaned)
        or not _SAFE_SEGMENT_RE.match(cleaned)
    ):
        raise DeliveryV2Error(
            422,
            "delivery_export_unsafe_segment",
            f"unsafe path segment in {field_name}: {raw!r}",
        )
    return cleaned


def verify_exporter_token(presented: Optional[str]) -> None:
    """常量时间核验 15.4/8.31 stp-exporter 专用共享密钥（未配置时 fail-closed 503）。"""
    configured = get_delivery_v2_export_settings().stp_v2_delivery_exporter_token.strip()
    if not configured:
        raise DeliveryV2Error(
            503,
            "delivery_exporter_token_unconfigured",
            "STP_V2_DELIVERY_EXPORTER_TOKEN is not configured on control plane",
        )
    candidate = str(presented or "").strip()
    if not candidate or not hmac.compare_digest(candidate, configured):
        raise DeliveryV2Error(
            401,
            "delivery_exporter_unauthorized",
            "invalid or missing X-STP-Exporter-Token",
        )


def _require_object_store_client(
    object_store: Optional[ObjectStoreClient],
) -> ObjectStoreClient:
    if object_store is not None:
        return object_store
    if not is_object_store_enabled() or not is_object_store_ready():
        raise DeliveryV2Error(
            503,
            "delivery_object_store_unavailable",
            "V2 object store is required for Stage B presigned representative downloads",
        )
    try:
        return get_object_store()
    except ObjectStoreError as exc:
        raise DeliveryV2Error(
            503,
            "delivery_object_store_unavailable",
            f"V2 object store unavailable: {exc}",
        ) from exc


def _require_nats_bus(nats_bus: Optional[NatsBus]) -> NatsBus:
    if nats_bus is not None:
        return nats_bus
    if not is_nats_enabled() or not is_nats_ready():
        raise DeliveryV2Error(
            503,
            "delivery_export_nats_unavailable",
            "V2 NATS JetStream bus is disabled or not ready for Stage B export dispatch",
        )
    return get_nats_bus()


def _slice_dir_name(platform: str, build_slug: str) -> str:
    norm_platform = _validate_safe_segment(platform.strip().lower(), field_name="platform")
    safe_slug = _validate_safe_segment(build_slug, field_name="build_slug")
    return f"{norm_platform}_{safe_slug}"


async def _emit_export_status_best_effort(
    row: V2DeliveryExport,
    *,
    event_reason: str,
) -> None:
    """轻量 EventHub 推送导出状态边沿（best-effort，异常不拖垮主事务）。"""
    if not is_ws_v2_enabled():
        return
    try:
        await publish_ui_event(
            f"plan_run:{int(row.root_plan_run_id)}",
            "v2.delivery.export_status",
            {
                "export_id": str(row.export_id),
                "package_id": str(row.package_id),
                "root_plan_run_id": int(row.root_plan_run_id),
                "status": str(row.status),
                "attempt": int(row.attempt or 0),
                "exporter_host_id": row.exporter_host_id,
                "error_code": row.error_code,
                "manifest_sha256": str(row.manifest_sha256 or ""),
                "target_folder_name": str(row.target_folder_name or ""),
                "merge_strategy": str(row.merge_strategy or ""),
                "claim_expires_at": _iso(row.claim_expires_at),
                "completed_at": _iso(row.completed_at),
                "event_reason": event_reason,
            },
        )
    except Exception:
        logger.debug(
            "v2_delivery_export_ui_emit_failed export_id=%s",
            getattr(row, "export_id", "?"),
            exc_info=True,
        )


def _export_summary(row: V2DeliveryExport) -> dict[str, Any]:
    return {
        "export_id": row.export_id,
        "package_id": row.package_id,
        "root_plan_run_id": int(row.root_plan_run_id),
        "manifest_sha256": row.manifest_sha256,
        "target_folder_name": row.target_folder_name,
        "merge_strategy": row.merge_strategy,
        "vendor_path_prefix": row.vendor_path_prefix,
        "status": row.status,
        "attempt": int(row.attempt or 0),
        "exporter_host_id": row.exporter_host_id,
        "claim_expires_at": _iso(row.claim_expires_at),
        "requested_by": row.requested_by,
        "receipt": row.receipt_json,
        "error_code": row.error_code,
        "error_detail": row.error_detail,
        "created_at": _iso(row.created_at),
        "started_at": _iso(row.started_at),
        "completed_at": _iso(row.completed_at),
    }


def _validate_manifest_exportable(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """强校验冻结 manifest 内所有切片与代表证据均具备 B 段导出前提。"""
    slices = list(manifest.get("slices") or [])
    if not slices:
        raise DeliveryV2Error(
            422,
            "delivery_export_empty_manifest",
            "frozen manifest has no slices to export",
        )
    validated_slices: list[dict[str, Any]] = []
    seen_dirs: set[str] = set()
    for sl in slices:
        if not isinstance(sl, dict):
            raise DeliveryV2Error(
                500, "delivery_manifest_corrupted", "manifest slice entry must be an object",
            )
        platform = str(sl.get("platform") or "").strip().lower()
        if platform not in _SUPPORTED_EXPORT_PLATFORMS:
            raise DeliveryV2Error(
                422,
                "delivery_export_unsupported_platform",
                f"slice platform {platform!r} is not supported for Stage B export (mtk/unisoc only)",
            )
        build_slug = str(sl.get("build_slug") or "").strip()
        slice_dir = _slice_dir_name(platform, build_slug)
        if slice_dir in seen_dirs:
            raise DeliveryV2Error(
                409,
                "delivery_export_slice_dir_collision",
                f"duplicate isolated slice directory name: {slice_dir}",
            )
        seen_dirs.add(slice_dir)
        issues = list(sl.get("issues") or [])
        if not issues:
            raise DeliveryV2Error(
                422,
                "delivery_export_empty_slice",
                f"slice {sl.get('slice_key')!r} has no issues to export",
            )
        for issue in issues:
            rep = issue.get("representative") if isinstance(issue, dict) else None
            if not isinstance(rep, dict):
                raise DeliveryV2Error(
                    422,
                    "delivery_export_evidence_unverified",
                    "issue representative metadata is missing",
                )
            upload_state = str(rep.get("upload_state") or "").strip().upper()
            obj_key = str(rep.get("object_key") or "").strip()
            sha = str(rep.get("sha256") or "").strip().lower()
            size_bytes = int(rep.get("size_bytes") or 0)
            if upload_state != "VERIFIED" or not obj_key or not _SHA256_HEX_RE.match(sha) or size_bytes <= 0:
                raise DeliveryV2Error(
                    422,
                    "delivery_export_evidence_unverified",
                    (
                        f"representative evidence is not VERIFIED in object store for "
                        f"occurrence_key={rep.get('occurrence_key')!r} (upload_state={upload_state!r})"
                    ),
                )
            try:
                safe_key = validate_object_key(obj_key)
                validate_sha256(sha)
            except ValueError as exc:
                raise DeliveryV2Error(
                    422,
                    "delivery_export_evidence_unverified",
                    f"invalid representative object metadata: {exc}",
                ) from exc
            if not safe_key.startswith("runs/"):
                raise DeliveryV2Error(
                    422,
                    "delivery_export_evidence_unverified",
                    f"representative object_key must reside under 'runs/': {safe_key!r}",
                )
            _validate_safe_segment(str(rep.get("serial") or ""), field_name="representative.serial")
            _validate_safe_segment(str(rep.get("entry") or ""), field_name="representative.entry")
        validated_slices.append(sl)
    return validated_slices


# ── B 段导出发起、查询、认领、终稿渲染与回执收敛 ──────────────────────────────


async def _resolve_exported_package_request(
    session: AsyncSession,
    *,
    pkg_id: str,
    target_folder_name: str,
    merge_strategy: str,
    vendor_path_prefix: str,
) -> dict[str, Any]:
    """已 EXPORTED 冻结包的幂等分流：目标目录/策略/前缀完全一致才幂等返回，否则明确 409。"""
    existing_done = (
        await session.execute(
            select(V2DeliveryExport)
            .where(
                V2DeliveryExport.package_id == pkg_id,
                V2DeliveryExport.status == EXPORT_STATUS_SUCCEEDED,
            )
            .order_by(V2DeliveryExport.completed_at.desc(), V2DeliveryExport.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_done is None:
        raise DeliveryV2Error(
            409,
            "delivery_package_already_exported",
            f"delivery package {pkg_id} is already EXPORTED",
        )
    summary = _export_summary(existing_done)
    existing_prefix = validate_vendor_path_prefix(existing_done.vendor_path_prefix)
    if (
        str(existing_done.target_folder_name) == target_folder_name
        and str(existing_done.merge_strategy) == merge_strategy
        and existing_prefix == vendor_path_prefix
    ):
        return summary
    raise DeliveryV2Error(
        409,
        "delivery_package_already_exported",
        (
            f"delivery package {pkg_id} is already EXPORTED to "
            f"target_folder_name={existing_done.target_folder_name!r} "
            f"with merge_strategy={existing_done.merge_strategy!r}"
        ),
        payload={"existing_export": summary},
    )


def _stale_export_reclaim_reason(row: V2DeliveryExport, *, now: datetime) -> Optional[str]:
    """判定 active 导出是否可惰性回收；仍活跃返回 ``None``。"""
    ts = _as_utc(now) or _utcnow()
    status = str(row.status)
    if status == EXPORT_STATUS_PENDING:
        created = _as_utc(row.created_at) or _as_utc(row.updated_at)
        if created is None or ts - created >= PENDING_EXPORT_STALE_TIMEOUT:
            return "stale_pending"
        return None
    if status == EXPORT_STATUS_RUNNING:
        expires_at = _as_utc(row.claim_expires_at)
        if expires_at is None or expires_at <= ts:
            return "expired_running"
        return None
    return None


async def _reclaim_stale_export(
    session: AsyncSession,
    row: V2DeliveryExport,
    *,
    reason: str,
    now: datetime,
    user_id: Optional[int],
    username: Optional[str],
    request: Optional[Any],
) -> None:
    """将僵死 PENDING / 过期 RUNNING 导出惰性回收为 FAILED 并写审计（零新表/零调度器）。"""
    previous_status = str(row.status)
    if reason == "stale_pending":
        error_code = EXPORT_ERROR_RECLAIMED_STALE_PENDING
        error_detail = (
            "reclaimed stale PENDING Stage B export during new export request "
            f"(unclaimed beyond {int(PENDING_EXPORT_STALE_TIMEOUT.total_seconds())}s)"
        )
    else:
        error_code = EXPORT_ERROR_RECLAIMED_EXPIRED_RUNNING
        error_detail = (
            "reclaimed expired RUNNING Stage B export during new export request "
            "(claim_expires_at elapsed)"
        )
    row.status = EXPORT_STATUS_FAILED
    row.error_code = error_code
    row.error_detail = error_detail[:1024]
    row.completed_at = now
    row.updated_at = now
    await record_audit_async(
        session,
        # 复用 audit_log_cleanup.py 已登记的 action 白名单，在 details 注明回收原因（#4624 复核提示）
        action="v2_delivery_export_failed",
        resource_type="v2_delivery_export",
        resource_id=str(row.export_id),
        details={
            "package_id": str(row.package_id),
            "root_plan_run_id": int(row.root_plan_run_id),
            "previous_status": previous_status,
            "attempt": int(row.attempt or 0),
            "exporter_host_id": row.exporter_host_id,
            "error_code": error_code,
            "reclaim_reason": reason,
            "claim_expires_at": _iso(row.claim_expires_at),
            "created_at": _iso(row.created_at),
            "reclaimed_by_request": True,
        },
        user_id=user_id,
        username=username,
        request=request,
    )


async def request_delivery_export(
    session: AsyncSession,
    package_id: str,
    *,
    manifest_sha256: str,
    target_folder_name: str,
    merge_strategy: str,
    vendor_path_prefix: Optional[str] = None,
    storage_root: Optional[str] = None,
    object_store: Optional[ObjectStoreClient] = None,
    nats_bus: Optional[NatsBus] = None,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    request: Optional[Any] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """人工触发 B 段受控导出：三方校验 manifest_sha256 后入库并派发至 15.4/8.31 stp-exporter。"""
    ts = now or _utcnow()
    clean_folder = validate_target_folder_name(target_folder_name)
    clean_strategy = validate_merge_strategy(merge_strategy)
    clean_prefix = validate_vendor_path_prefix(vendor_path_prefix)

    want_sha = str(manifest_sha256 or "").strip().lower()
    if not _SHA256_HEX_RE.match(want_sha):
        raise DeliveryV2Error(
            400, "delivery_manifest_sha256_invalid", "manifest_sha256 must be a 64-char hex digest",
        )

    pkg = (
        await session.execute(
            select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id.strip())
        )
    ).scalar_one_or_none()
    if pkg is None:
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {package_id}",
        )
    if pkg.manifest_sha256.strip().lower() != want_sha:
        raise DeliveryV2Error(
            409,
            "delivery_manifest_sha256_mismatch",
            "request manifest_sha256 does not match frozen package manifest_sha256",
            payload={"expected": pkg.manifest_sha256, "actual": want_sha},
        )

    # 先释放只读事务，再加载不可变 manifest（避免持连接做对象存储/磁盘 I/O）
    pkg_id = str(pkg.package_id)
    root_id = int(pkg.root_plan_run_id)
    pkg_status = str(pkg.status)
    pkg_sha = str(pkg.manifest_sha256)
    pkg_backend = str(pkg.storage_backend or "local")

    class _Ref:
        package_id = pkg_id
        root_plan_run_id = root_id
        manifest_sha256 = pkg_sha
        storage_backend = pkg_backend

    if session.in_transaction():
        await session.rollback()

    manifest = await load_frozen_package_manifest(
        _Ref(), storage_root=storage_root, object_store=object_store,
    )
    recomputed = compute_manifest_sha256(manifest).lower()
    if recomputed != want_sha:
        raise DeliveryV2Error(
            409,
            "delivery_manifest_sha256_mismatch",
            "recomputed manifest_sha256 does not match requested digest",
        )

    # 已 EXPORTED 快速路径：参数一致才幂等返回，否则明确 409
    if pkg_status == PACKAGE_STATUS_EXPORTED:
        return await _resolve_exported_package_request(
            session,
            pkg_id=pkg_id,
            target_folder_name=clean_folder,
            merge_strategy=clean_strategy,
            vendor_path_prefix=clean_prefix,
        )

    _validate_manifest_exportable(manifest)

    # 确保 NATS 与对象存储均已就绪再持锁入库，尽量前置 fail-fast
    _require_object_store_client(object_store)
    bus = _require_nats_bus(nats_bus)

    # 固定锁序（先 V2DeliveryPackage 后 V2DeliveryExport），消除读 manifest 后与并发 complete 之间的 TOCTOU 窗口
    pkg_locked = (
        await session.execute(
            select(V2DeliveryPackage)
            .where(V2DeliveryPackage.package_id == pkg_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if pkg_locked is None:
        await session.rollback()
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {pkg_id}",
        )
    if pkg_locked.manifest_sha256.strip().lower() != want_sha:
        expected_sha = str(pkg_locked.manifest_sha256)
        await session.rollback()
        raise DeliveryV2Error(
            409,
            "delivery_manifest_sha256_mismatch",
            "request manifest_sha256 does not match frozen package manifest_sha256",
            payload={"expected": expected_sha, "actual": want_sha},
        )
    if pkg_locked.status == PACKAGE_STATUS_EXPORTED:
        try:
            return await _resolve_exported_package_request(
                session,
                pkg_id=pkg_id,
                target_folder_name=clean_folder,
                merge_strategy=clean_strategy,
                vendor_path_prefix=clean_prefix,
            )
        finally:
            if session.in_transaction():
                await session.rollback()

    active_rows = (
        await session.execute(
            select(V2DeliveryExport)
            .where(
                V2DeliveryExport.package_id == pkg_id,
                V2DeliveryExport.status.in_((EXPORT_STATUS_PENDING, EXPORT_STATUS_RUNNING)),
            )
            .with_for_update()
        )
    ).scalars().all()
    reclaim_plan: list[tuple[V2DeliveryExport, str]] = []
    for active in active_rows:
        reason = _stale_export_reclaim_reason(active, now=ts)
        if reason is None:
            active_export_id = str(active.export_id)
            active_status = str(active.status)
            await session.rollback()
            raise DeliveryV2Error(
                409,
                "delivery_export_in_progress",
                f"an active Stage B export already exists for package {pkg_id}: {active_export_id}",
                payload={"export_id": active_export_id, "status": active_status},
            )
        reclaim_plan.append((active, reason))

    reclaimed_exports: list[V2DeliveryExport] = []
    for stale_row, reclaim_reason in reclaim_plan:
        await _reclaim_stale_export(
            session,
            stale_row,
            reason=reclaim_reason,
            now=ts,
            user_id=user_id,
            username=username,
            request=request,
        )
        reclaimed_exports.append(stale_row)
    if reclaimed_exports:
        # 先释放局部唯一索引 uq_v2_delivery_export_one_active_per_pkg，再插入新 PENDING 行
        await session.flush()

    ts_compact = _as_utc(ts).strftime("%Y%m%d_%H%M%S")  # type: ignore[union-attr]
    export_id = f"exp_{ts_compact}_{uuid.uuid4().hex[:8]}"
    row = V2DeliveryExport(
        export_id=export_id,
        package_id=pkg_id,
        root_plan_run_id=root_id,
        manifest_sha256=pkg_sha,
        target_folder_name=clean_folder,
        merge_strategy=clean_strategy,
        vendor_path_prefix=clean_prefix,
        status=EXPORT_STATUS_PENDING,
        attempt=0,
        requested_by_id=user_id,
        requested_by=username,
        created_at=ts,
        updated_at=ts,
    )
    session.add(row)
    try:
        await session.flush()
        await record_audit_async(
            session,
            action="v2_delivery_export_requested",
            resource_type="v2_delivery_export",
            resource_id=export_id,
            details={
                "package_id": pkg_id,
                "root_plan_run_id": root_id,
                "manifest_sha256": pkg_sha,
                "target_folder_name": clean_folder,
                "merge_strategy": clean_strategy,
                "vendor_path_prefix": clean_prefix,
            },
            user_id=user_id,
            username=username,
            request=request,
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise DeliveryV2Error(
            409,
            "delivery_export_in_progress",
            f"concurrent Stage B export already active for package {pkg_id}",
        ) from exc

    for old_row in reclaimed_exports:
        await _emit_export_status_best_effort(old_row, event_reason="reclaimed")

    subject = get_delivery_v2_export_settings().stp_v2_delivery_export_subject.strip()
    dispatch_payload = json.dumps(
        {
            "schema": EXPORT_DISPATCH_SCHEMA,
            "schema_version": EXPORT_DISPATCH_SCHEMA_VERSION,
            "export_id": export_id,
            "package_id": pkg_id,
            "root_plan_run_id": root_id,
            "manifest_sha256": pkg_sha,
            "target_folder_name": clean_folder,
            "merge_strategy": clean_strategy,
            "dispatched_at": _iso(ts),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    try:
        await bus.publish_jetstream(
            subject,
            dispatch_payload,
            msg_id=f"delivery-export:{export_id}",
        )
    except Exception as exc:
        # 发布失败不得遗留孤儿 PENDING 阻塞后续重试
        logger.warning(
            "v2_delivery_export_dispatch_failed export_id=%s pkg=%s err=%s",
            export_id, pkg_id, exc,
        )
        failed_at = _utcnow()
        row_reload = (
            await session.execute(
                select(V2DeliveryExport)
                .where(V2DeliveryExport.export_id == export_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row_reload is not None and row_reload.status == EXPORT_STATUS_PENDING:
            row_reload.status = EXPORT_STATUS_FAILED
            row_reload.error_code = "delivery_export_dispatch_failed"
            row_reload.error_detail = str(exc)[:1000]
            row_reload.completed_at = failed_at
            row_reload.updated_at = failed_at
            await session.commit()
            await _emit_export_status_best_effort(row_reload, event_reason="dispatch_failed")
        raise DeliveryV2Error(
            503,
            "delivery_export_dispatch_failed",
            f"failed to publish Stage B export job to NATS JetStream: {exc}",
        ) from exc

    await _emit_export_status_best_effort(row, event_reason="requested")
    return _export_summary(row)


async def get_delivery_export(
    session: AsyncSession,
    export_id: str,
) -> dict[str, Any]:
    clean_id = validate_export_id(export_id)
    row = (
        await session.execute(
            select(V2DeliveryExport).where(V2DeliveryExport.export_id == clean_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )
    return _export_summary(row)


async def list_delivery_exports_for_package(
    session: AsyncSession,
    package_id: str,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    bounded = max(1, min(int(limit), 100))
    rows = (
        await session.execute(
            select(V2DeliveryExport)
            .where(V2DeliveryExport.package_id == package_id.strip())
            .order_by(V2DeliveryExport.created_at.desc(), V2DeliveryExport.id.desc())
            .limit(bounded)
        )
    ).scalars().all()
    return [_export_summary(r) for r in rows]


async def claim_delivery_export(
    session: AsyncSession,
    export_id: str,
    *,
    exporter_host_id: str,
    storage_root: Optional[str] = None,
    object_store: Optional[ObjectStoreClient] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """15.4/8.31 stp-exporter 原子认领导出任务，递增 attempt 围栏并签发新鲜预签名 GET URL。"""
    ts = now or _utcnow()
    clean_id = validate_export_id(export_id)
    host = _validate_safe_segment(exporter_host_id, field_name="exporter_host_id")
    settings = get_delivery_v2_export_settings()
    claim_ttl = timedelta(seconds=int(settings.stp_v2_delivery_export_claim_ttl_seconds))

    # 阶段 1（无锁只读预检）：在加载 manifest 与签发预签名 URL 前尽早拦截终态/他机持租，且不在对象存储不可达时误烧 attempt
    pre_row = (
        await session.execute(
            select(V2DeliveryExport).where(V2DeliveryExport.export_id == clean_id)
        )
    ).scalar_one_or_none()
    if pre_row is None:
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )
    if pre_row.status == EXPORT_STATUS_SUCCEEDED:
        return {
            "already_succeeded": True,
            "export_id": pre_row.export_id,
            "package_id": pre_row.package_id,
            "root_plan_run_id": int(pre_row.root_plan_run_id),
            "manifest_sha256": pre_row.manifest_sha256,
            "target_folder_name": pre_row.target_folder_name,
            "merge_strategy": pre_row.merge_strategy,
            "vendor_path_prefix": validate_vendor_path_prefix(pre_row.vendor_path_prefix),
            "attempt": int(pre_row.attempt or 0),
            "claim_expires_at": _iso(pre_row.claim_expires_at),
            "slices": [],
        }
    if pre_row.status == EXPORT_STATUS_FAILED:
        raise DeliveryV2Error(
            409,
            "delivery_export_terminal",
            f"delivery export {clean_id} is already FAILED and cannot be claimed",
        )
    if pre_row.status == EXPORT_STATUS_RUNNING:
        pre_exp = _as_utc(pre_row.claim_expires_at)
        if pre_exp is not None and pre_exp > ts and str(pre_row.exporter_host_id or "") != host:
            raise DeliveryV2Error(
                409,
                "delivery_export_claimed_by_other",
                f"delivery export {clean_id} is actively claimed by {pre_row.exporter_host_id!r}",
            )

    pre_pkg = (
        await session.execute(
            select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == pre_row.package_id)
        )
    ).scalar_one_or_none()
    if pre_pkg is None:
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {pre_row.package_id}",
        )
    if pre_pkg.status == PACKAGE_STATUS_EXPORTED:
        raise DeliveryV2Error(
            409,
            "delivery_package_already_exported",
            f"delivery package {pre_pkg.package_id} is already EXPORTED",
        )

    pkg_id = str(pre_pkg.package_id)
    root_id = int(pre_pkg.root_plan_run_id)
    pkg_sha = str(pre_pkg.manifest_sha256)
    pkg_backend = str(pre_pkg.storage_backend or "local")
    if session.in_transaction():
        await session.rollback()

    # 阶段 2（无 DB 锁外置 I/O）：先拉取并核验 manifest 与签发离线预签名 GET，失败时不推进 attempt 也不占用 1800s 租约
    class _Ref:
        package_id = pkg_id
        root_plan_run_id = root_id
        manifest_sha256 = pkg_sha
        storage_backend = pkg_backend

    store = _require_object_store_client(object_store)
    manifest = await load_frozen_package_manifest(
        _Ref(), storage_root=storage_root, object_store=object_store,
    )
    validated_slices = _validate_manifest_exportable(manifest)
    presign_ttl = int(settings.stp_v2_delivery_export_presign_ttl_seconds)

    claim_slices: list[dict[str, Any]] = []
    for sl in validated_slices:
        platform = str(sl["platform"]).strip().lower()
        build_slug = str(sl["build_slug"])
        slice_dir = _slice_dir_name(platform, build_slug)
        rep_items: list[dict[str, Any]] = []
        for issue in sl["issues"]:
            rep = issue["representative"]
            obj_key = str(rep["object_key"])
            grant = store.presign_get(
                role=ObjectRole.EVIDENCE,
                object_key=obj_key,
                ttl_seconds=presign_ttl,
            )
            rep_items.append({
                "issue_index": int(issue["issue_index"]),
                "occurrence_key": str(rep["occurrence_key"]),
                "serial": str(rep["serial"]),
                "entry": str(rep["entry"]),
                "object_key": obj_key,
                "sha256": str(rep["sha256"]).lower(),
                "size_bytes": int(rep["size_bytes"]),
                "presigned_get_url": grant.url,
                "expires_at": _iso(grant.expires_at),
            })
        claim_slices.append({
            "slice_key": str(sl["slice_key"]),
            "platform": platform,
            "build_version": str(sl.get("build_version") or ""),
            "build_slug": build_slug,
            "slice_dir_name": slice_dir,
            "issue_count": len(sl["issues"]),
            "representatives": rep_items,
        })

    # 阶段 3（短事务固定锁序：先 V2DeliveryPackage 再 V2DeliveryExport）：二次核验状态后原子递增 attempt 并续租
    pkg = (
        await session.execute(
            select(V2DeliveryPackage)
            .where(V2DeliveryPackage.package_id == pkg_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if pkg is None:
        await session.rollback()
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {pkg_id}",
        )
    row = (
        await session.execute(
            select(V2DeliveryExport)
            .where(V2DeliveryExport.export_id == clean_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        await session.rollback()
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )
    if row.status == EXPORT_STATUS_SUCCEEDED:
        summary_out = {
            "already_succeeded": True,
            "export_id": row.export_id,
            "package_id": row.package_id,
            "root_plan_run_id": int(row.root_plan_run_id),
            "manifest_sha256": row.manifest_sha256,
            "target_folder_name": row.target_folder_name,
            "merge_strategy": row.merge_strategy,
            "vendor_path_prefix": validate_vendor_path_prefix(row.vendor_path_prefix),
            "attempt": int(row.attempt or 0),
            "claim_expires_at": _iso(row.claim_expires_at),
            "slices": [],
        }
        await session.rollback()
        return summary_out
    if row.status == EXPORT_STATUS_FAILED:
        await session.rollback()
        raise DeliveryV2Error(
            409,
            "delivery_export_terminal",
            f"delivery export {clean_id} is already FAILED and cannot be claimed",
        )
    if pkg.status == PACKAGE_STATUS_EXPORTED:
        await session.rollback()
        raise DeliveryV2Error(
            409,
            "delivery_package_already_exported",
            f"delivery package {pkg_id} is already EXPORTED",
        )
    if row.status == EXPORT_STATUS_RUNNING:
        exp = _as_utc(row.claim_expires_at)
        holder = str(row.exporter_host_id or "")
        if exp is not None and exp > ts and holder != host:
            await session.rollback()
            raise DeliveryV2Error(
                409,
                "delivery_export_claimed_by_other",
                f"delivery export {clean_id} is actively claimed by {holder!r}",
            )

    row.status = EXPORT_STATUS_RUNNING
    row.attempt = int(row.attempt or 0) + 1
    row.exporter_host_id = host
    if row.started_at is None:
        row.started_at = ts
    row.claim_expires_at = ts + claim_ttl
    row.updated_at = ts
    claimed_attempt = int(row.attempt)
    claim_expires_at = row.claim_expires_at
    target_folder = str(row.target_folder_name)
    merge_strategy = str(row.merge_strategy)
    vendor_prefix = validate_vendor_path_prefix(row.vendor_path_prefix)
    await session.commit()
    await _emit_export_status_best_effort(row, event_reason="claimed")

    return {
        "already_succeeded": False,
        "export_id": clean_id,
        "package_id": pkg_id,
        "root_plan_run_id": root_id,
        "manifest_sha256": pkg_sha,
        "target_folder_name": target_folder,
        "merge_strategy": merge_strategy,
        "vendor_path_prefix": vendor_prefix,
        "attempt": claimed_attempt,
        "claim_expires_at": _iso(claim_expires_at),
        "slices": claim_slices,
    }


async def cancel_delivery_export(
    session: AsyncSession,
    export_id: str,
    *,
    force: bool = False,
    reason: Optional[str] = None,
    is_admin: bool = False,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    request: Optional[Any] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """I5：僵死导出取消/回收逃生门。

    仅允许 PENDING、已过 ``claim_expires_at`` 的 RUNNING 或 admin 显式 ``force`` 强撤；
    将行置 ``FAILED(error_code="cancelled_by_operator")`` 释放局部唯一索引锁，保持冻结包
    ``PENDING_EXPORT`` 不变并可立即重发导出。
    """
    ts = now or _utcnow()
    clean_id = validate_export_id(export_id)
    if force and not bool(is_admin):
        raise DeliveryV2Error(
            403,
            "delivery_export_force_forbidden",
            "force cancellation of a running export requires admin privileges",
        )

    # 固定锁序：先 V2DeliveryPackage 后 V2DeliveryExport（与 request/claim/complete 一致）
    meta = (
        await session.execute(
            select(V2DeliveryExport.package_id).where(V2DeliveryExport.export_id == clean_id)
        )
    ).scalar_one_or_none()
    if meta is None:
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )

    pkg = (
        await session.execute(
            select(V2DeliveryPackage)
            .where(V2DeliveryPackage.package_id == str(meta))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if pkg is None:
        await session.rollback()
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {meta}",
        )
    row = (
        await session.execute(
            select(V2DeliveryExport)
            .where(V2DeliveryExport.export_id == clean_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        await session.rollback()
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )

    current_status = str(row.status)
    pkg_status = str(pkg.status)
    pkg_id_value = str(pkg.package_id)
    pkg_root_run_id = int(pkg.root_plan_run_id)
    claim_expires_at_raw = row.claim_expires_at
    exporter_host_value = row.exporter_host_id
    row_attempt_value = int(row.attempt or 0)

    if current_status in (EXPORT_STATUS_SUCCEEDED, EXPORT_STATUS_FAILED):
        await session.rollback()
        raise DeliveryV2Error(
            409,
            "delivery_export_terminal",
            f"delivery export {clean_id} already settled as {current_status}",
        )
    if pkg_status == PACKAGE_STATUS_EXPORTED:
        await session.rollback()
        raise DeliveryV2Error(
            409,
            "delivery_package_already_exported",
            f"delivery package {pkg_id_value} is already EXPORTED",
        )

    if current_status != EXPORT_STATUS_PENDING:
        if current_status != EXPORT_STATUS_RUNNING:
            await session.rollback()
            raise DeliveryV2Error(
                409,
                "delivery_export_not_cancellable",
                f"delivery export {clean_id} status {current_status} cannot be cancelled",
            )
        expires_at = _as_utc(claim_expires_at_raw)
        claim_expired = expires_at is None or expires_at <= ts
        if not claim_expired and not (force and is_admin):
            await session.rollback()
            raise DeliveryV2Error(
                409,
                "delivery_export_claim_active",
                (
                    f"delivery export {clean_id} is actively claimed by "
                    f"{exporter_host_value!r} until {_iso(claim_expires_at_raw)}; "
                    "only admin force cancellation is allowed before expiry"
                ),
            )

    previous_status = current_status
    clean_reason = str(reason or "").strip()
    row.status = EXPORT_STATUS_FAILED
    row.error_code = EXPORT_ERROR_CANCELLED_BY_OPERATOR
    row.error_detail = (clean_reason or "export cancelled by operator")[:1024]
    row.completed_at = ts
    row.updated_at = ts
    await record_audit_async(
        session,
        action="v2_delivery_export_cancelled",
        resource_type="v2_delivery_export",
        resource_id=clean_id,
        details={
            "package_id": pkg_id_value,
            "root_plan_run_id": pkg_root_run_id,
            "previous_status": previous_status,
            "attempt": row_attempt_value,
            "exporter_host_id": exporter_host_value,
            "force": bool(force),
            "reason": clean_reason or "export cancelled by operator",
        },
        user_id=user_id,
        username=username,
        request=request,
    )
    await session.commit()
    await _emit_export_status_best_effort(row, event_reason="cancelled")
    return _export_summary(row)


def _validate_resolved_vendor_path(
    *,
    platform: str,
    vendor_prefix: str,
    target_folder_name: str,
    slice_dir_name: str,
    serial: str,
    entry: str,
    resolved_path: str,
    archive_sha256: Optional[str] = None,
) -> str:
    """强校验执行器回传的真实厂商共享路径，严防越根、穿越或平台布局漂移。

    同切片复用 `(serial, entry)` 且内容不同时，执行器使用确定性安全后缀
    `<entry>__<archive sha256[:8]>` 落盘（#4624 U5）；此处仅放行与当前代表归档
    sha256 精确匹配的后缀，其余任意后缀/路径穿越一律 400 拒绝。
    """
    cleaned = str(resolved_path or "").strip()
    if not cleaned or "\\" in cleaned or _CONTROL_CHAR_RE.search(cleaned) or ".." in Path(cleaned).parts:
        raise DeliveryV2Error(
            400,
            "delivery_export_invalid_vendor_path",
            f"invalid resolved_vendor_path: {resolved_path!r}",
        )
    allowed_entries = [entry]
    sha = str(archive_sha256 or "").strip().lower()
    if _SHA256_HEX_RE.match(sha):
        allowed_entries.append(f"{entry}__{sha[:8]}")
    if platform == "unisoc":
        candidates = tuple(
            f"{vendor_prefix}/{target_folder_name}/{slice_dir_name}/{serial}/{candidate}/"
            for candidate in allowed_entries
        )
        if cleaned not in candidates:
            raise DeliveryV2Error(
                400,
                "delivery_export_invalid_vendor_path",
                f"UNISOC resolved_vendor_path mismatch: want one of {candidates!r}, got {cleaned!r}",
            )
        return cleaned

    # MTK：必须落在 <prefix>/<target>/<slice_dir>/<serial>/aee_exp/<entry|entry__sha8>/<*.DEC>/__exp_main.txt
    suffix = "/__exp_main.txt"
    if cleaned.endswith(suffix):
        for candidate in allowed_entries:
            prefix = f"{vendor_prefix}/{target_folder_name}/{slice_dir_name}/{serial}/aee_exp/{candidate}/"
            if not cleaned.startswith(prefix):
                continue
            dec_dir = cleaned[len(prefix) : -len(suffix)]
            if not dec_dir or "/" in dec_dir or "\\" in dec_dir or ".." in dec_dir or not dec_dir.endswith(".DEC"):
                raise DeliveryV2Error(
                    400,
                    "delivery_export_invalid_vendor_path",
                    f"MTK resolved_vendor_path has invalid .DEC directory segment: {dec_dir!r}",
                )
            return cleaned
    raise DeliveryV2Error(
        400,
        "delivery_export_invalid_vendor_path",
        f"MTK resolved_vendor_path does not match expected prefix/suffix: {cleaned!r}",
    )


async def render_delivery_export_final_xls(
    session: AsyncSession,
    export_id: str,
    *,
    attempt: int,
    exporter_host_id: str,
    slices: Sequence[Mapping[str, Any]],
    storage_root: Optional[str] = None,
    object_store: Optional[ObjectStoreClient] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """在代表证据落盘后，复用控制面同源 xlwt 渲染各切片 15 列终稿 .xls 字节流与 sha256。"""
    ts = now or _utcnow()
    clean_id = validate_export_id(export_id)
    host = _validate_safe_segment(exporter_host_id, field_name="exporter_host_id")
    settings = get_delivery_v2_export_settings()
    claim_ttl = timedelta(seconds=int(settings.stp_v2_delivery_export_claim_ttl_seconds))

    row = (
        await session.execute(
            select(V2DeliveryExport)
            .where(V2DeliveryExport.export_id == clean_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )
    if row.status != EXPORT_STATUS_RUNNING:
        raise DeliveryV2Error(
            409,
            "delivery_export_not_running",
            f"delivery export {clean_id} is not RUNNING (status={row.status})",
        )
    if int(row.attempt or 0) != int(attempt) or str(row.exporter_host_id or "") != host:
        raise DeliveryV2Error(
            409,
            "delivery_export_stale_attempt",
            f"stale attempt/exporter for export {clean_id}",
            payload={"current_attempt": int(row.attempt or 0), "presented_attempt": int(attempt)},
        )

    pkg = (
        await session.execute(
            select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == row.package_id)
        )
    ).scalar_one_or_none()
    if pkg is None:
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {row.package_id}",
        )
    if pkg.status == PACKAGE_STATUS_EXPORTED:
        raise DeliveryV2Error(
            409,
            "delivery_package_already_exported",
            f"delivery package {pkg.package_id} is already EXPORTED",
        )

    # 续租后立即释放 DB 事务再做 xlwt 渲染
    row.claim_expires_at = ts + claim_ttl
    row.updated_at = ts
    pkg_id = str(pkg.package_id)
    root_id = int(pkg.root_plan_run_id)
    pkg_sha = str(pkg.manifest_sha256)
    pkg_backend = str(pkg.storage_backend or "local")
    target_folder = str(row.target_folder_name)
    vendor_prefix = validate_vendor_path_prefix(row.vendor_path_prefix)
    await session.commit()

    class _Ref:
        package_id = pkg_id
        root_plan_run_id = root_id
        manifest_sha256 = pkg_sha
        storage_backend = pkg_backend

    manifest = await load_frozen_package_manifest(
        _Ref(), storage_root=storage_root, object_store=object_store,
    )
    validated_slices = _validate_manifest_exportable(manifest)

    submitted_by_slice: dict[str, dict[str, str]] = {}
    for s_item in slices:
        s_key = str(s_item.get("slice_key") or "").strip()
        if not s_key or s_key in submitted_by_slice:
            raise DeliveryV2Error(
                400, "delivery_export_invalid_slices", f"invalid or duplicate slice_key: {s_key!r}",
            )
        paths_map: dict[str, str] = {}
        for p_item in s_item.get("resolved_paths") or []:
            occ_key = str(p_item.get("occurrence_key") or "").strip()
            vpath = str(p_item.get("vendor_path") or "").strip()
            if not occ_key or occ_key in paths_map:
                raise DeliveryV2Error(
                    400,
                    "delivery_export_invalid_paths",
                    f"invalid or duplicate occurrence_key in slice {s_key!r}",
                )
            paths_map[occ_key] = vpath
        submitted_by_slice[s_key] = paths_map

    expected_keys = {str(sl["slice_key"]) for sl in validated_slices}
    if set(submitted_by_slice) != expected_keys:
        raise DeliveryV2Error(
            400,
            "delivery_export_slices_mismatch",
            "submitted slices do not match frozen manifest slices",
            payload={
                "expected": sorted(expected_keys),
                "submitted": sorted(submitted_by_slice),
            },
        )

    ts_compact = _as_utc(ts).strftime("%Y%m%d_%H%M%S")  # type: ignore[union-attr]
    rendered_slices: list[dict[str, Any]] = []
    for sl in validated_slices:
        s_key = str(sl["slice_key"])
        platform = str(sl["platform"]).strip().lower()
        build_version = str(sl.get("build_version") or "")
        build_slug = str(sl["build_slug"])
        slice_dir = _slice_dir_name(platform, build_slug)
        paths_map = submitted_by_slice[s_key]
        expected_occ_keys = {str(issue["representative"]["occurrence_key"]) for issue in sl["issues"]}
        if set(paths_map) != expected_occ_keys:
            raise DeliveryV2Error(
                400,
                "delivery_export_missing_resolved_path",
                f"resolved_paths keys do not match manifest issues for slice={s_key!r}",
                payload={
                    "missing": sorted(expected_occ_keys - set(paths_map)),
                    "unexpected": sorted(set(paths_map) - expected_occ_keys),
                },
            )

        prepared_issues: list[dict[str, Any]] = []
        for issue in sl["issues"]:
            rep = issue["representative"]
            occ_key = str(rep["occurrence_key"])
            verified_vpath = _validate_resolved_vendor_path(
                platform=platform,
                vendor_prefix=vendor_prefix,
                target_folder_name=target_folder,
                slice_dir_name=slice_dir,
                serial=str(rep["serial"]),
                entry=str(rep["entry"]),
                resolved_path=paths_map[occ_key],
                archive_sha256=str(rep.get("sha256") or ""),
            )
            prepared_issues.append({**dict(issue), "preview_path": verified_vpath})

        xls_bytes, xls_sha = await asyncio.to_thread(
            render_final_form_xls_bytes,
            build_version=build_version,
            issues=prepared_issues,
        )
        suffix = "SPRD" if platform == "unisoc" else "SH"
        filename = f"Result_None_None_MonkeyAEE_{suffix}_{build_slug}_{ts_compact}.xls"
        rendered_slices.append({
            "slice_key": s_key,
            "slice_dir_name": slice_dir,
            "filename": filename,
            "sha256": xls_sha,
            "size_bytes": len(xls_bytes),
            "content_b64": base64.b64encode(xls_bytes).decode("ascii"),
        })

    return {
        "export_id": clean_id,
        "package_id": pkg_id,
        "manifest_sha256": pkg_sha,
        "attempt": int(attempt),
        "ts_compact": ts_compact,
        "slices": rendered_slices,
    }


async def complete_delivery_export(
    session: AsyncSession,
    export_id: str,
    *,
    attempt: int,
    exporter_host_id: str,
    status: str,
    manifest_sha256: str,
    receipt: Optional[Mapping[str, Any]] = None,
    error_code: Optional[str] = None,
    error_detail: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """原子结算 B 段导出结果：仅 SUCCEEDED 且全切片核验通过才推进包至 EXPORTED。"""
    ts = now or _utcnow()
    clean_id = validate_export_id(export_id)
    host = _validate_safe_segment(exporter_host_id, field_name="exporter_host_id")
    norm_status = str(status or "").strip().upper()
    if norm_status not in (EXPORT_STATUS_SUCCEEDED, EXPORT_STATUS_FAILED):
        raise DeliveryV2Error(
            400,
            "delivery_export_invalid_terminal_status",
            "completion status must be SUCCEEDED or FAILED",
        )

    # 先查逻辑外键以固定锁序：先锁 V2DeliveryPackage，再锁 V2DeliveryExport
    meta = (
        await session.execute(
            select(V2DeliveryExport.package_id).where(V2DeliveryExport.export_id == clean_id)
        )
    ).scalar_one_or_none()
    if meta is None:
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )

    pkg = (
        await session.execute(
            select(V2DeliveryPackage)
            .where(V2DeliveryPackage.package_id == str(meta))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if pkg is None:
        raise DeliveryV2Error(
            404, "delivery_package_not_found", f"delivery package not found: {meta}",
        )
    row = (
        await session.execute(
            select(V2DeliveryExport)
            .where(V2DeliveryExport.export_id == clean_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise DeliveryV2Error(
            404, "delivery_export_not_found", f"delivery export not found: {clean_id}",
        )

    if int(row.attempt or 0) != int(attempt) or str(row.exporter_host_id or "") != host:
        raise DeliveryV2Error(
            409,
            "delivery_export_stale_attempt",
            f"stale attempt/exporter for export {clean_id}",
            payload={"current_attempt": int(row.attempt or 0), "presented_attempt": int(attempt)},
        )

    if row.status == EXPORT_STATUS_SUCCEEDED and norm_status == EXPORT_STATUS_SUCCEEDED:
        return _export_summary(row)
    if row.status in (EXPORT_STATUS_SUCCEEDED, EXPORT_STATUS_FAILED):
        raise DeliveryV2Error(
            409,
            "delivery_export_terminal",
            f"delivery export {clean_id} already settled as {row.status}",
        )
    if pkg.status == PACKAGE_STATUS_EXPORTED:
        raise DeliveryV2Error(
            409,
            "delivery_package_already_exported",
            f"delivery package {pkg.package_id} is already EXPORTED by another export",
        )

    want_sha = str(manifest_sha256 or "").strip().lower()
    if want_sha != row.manifest_sha256.strip().lower() or want_sha != pkg.manifest_sha256.strip().lower():
        raise DeliveryV2Error(
            409,
            "delivery_manifest_sha256_mismatch",
            "completion manifest_sha256 does not match frozen package digest",
        )

    if norm_status == EXPORT_STATUS_FAILED:
        row.status = EXPORT_STATUS_FAILED
        row.error_code = str(error_code or "delivery_export_failed")[:64]
        row.error_detail = str(error_detail or "exporter reported failure")[:1024]
        row.completed_at = ts
        row.updated_at = ts
        await record_audit_async(
            session,
            action="v2_delivery_export_failed",
            resource_type="v2_delivery_export",
            resource_id=clean_id,
            details={
                "package_id": pkg.package_id,
                "root_plan_run_id": int(pkg.root_plan_run_id),
                "attempt": int(attempt),
                "exporter_host_id": host,
                "error_code": row.error_code,
                "error_detail": row.error_detail,
            },
            user_id=row.requested_by_id,
            username=row.requested_by,
        )
        await session.commit()
        await _emit_export_status_best_effort(row, event_reason="completed")
        return _export_summary(row)

    # SUCCEEDED：严格校验回执身份与全部切片产物摘要，防止错配/复用回执与非法类型引发 500
    if not isinstance(receipt, Mapping):
        raise DeliveryV2Error(
            400, "delivery_export_receipt_required", "receipt payload is required for SUCCEEDED",
        )
    if str(receipt.get("schema") or "") != EXPORT_RECEIPT_SCHEMA:
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "invalid export receipt schema",
        )
    if str(receipt.get("export_id") or "").strip() != clean_id:
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "receipt export_id mismatch",
        )
    if str(receipt.get("package_id") or "").strip() != str(pkg.package_id):
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "receipt package_id mismatch",
        )
    if str(receipt.get("target_folder_name") or "").strip() != str(row.target_folder_name):
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "receipt target_folder_name mismatch",
        )
    raw_receipt_strategy = receipt.get("merge_strategy")
    if raw_receipt_strategy not in (None, "") and str(raw_receipt_strategy).strip() != str(row.merge_strategy):
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "receipt merge_strategy mismatch",
        )
    if str(receipt.get("manifest_sha256") or "").strip().lower() != want_sha:
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "receipt manifest_sha256 mismatch",
        )
    raw_receipt_slices = receipt.get("slices")
    if not isinstance(raw_receipt_slices, list):
        raise DeliveryV2Error(
            400, "delivery_export_receipt_invalid", "receipt slices must be a list",
        )
    receipt_slices = raw_receipt_slices
    expected_slices = {
        str(s.get("slice_key") or ""): int(s.get("issue_count") or 0)
        for s in (pkg.slices_json or [])
        if isinstance(s, dict)
    }
    seen_receipt_slices: dict[str, dict[str, Any]] = {}
    for rs in receipt_slices:
        if not isinstance(rs, dict):
            raise DeliveryV2Error(
                400, "delivery_export_receipt_invalid", "receipt slice entry must be an object",
            )
        sk = str(rs.get("slice_key") or "").strip()
        xls_sha = str(rs.get("final_xls_sha256") or "").strip().lower()
        xls_name = str(rs.get("final_xls_filename") or "").strip()
        raw_verified = rs.get("verified_path_count")
        if isinstance(raw_verified, bool) or raw_verified is None:
            raise DeliveryV2Error(
                400,
                "delivery_export_receipt_invalid",
                f"invalid verified_path_count in receipt slice {sk!r}",
            )
        try:
            verified_count = int(raw_verified)
        except (TypeError, ValueError) as exc:
            raise DeliveryV2Error(
                400,
                "delivery_export_receipt_invalid",
                f"non-integer verified_path_count in receipt slice {sk!r}",
            ) from exc
        if not sk or sk in seen_receipt_slices or not xls_name or not _SHA256_HEX_RE.match(xls_sha):
            raise DeliveryV2Error(
                400,
                "delivery_export_receipt_invalid",
                f"invalid receipt slice entry for {sk!r}",
            )
        if sk not in expected_slices or verified_count != expected_slices[sk]:
            raise DeliveryV2Error(
                400,
                "delivery_export_receipt_invalid",
                f"receipt slice {sk!r} verified_path_count={verified_count} != expected={expected_slices.get(sk)}",
            )
        seen_receipt_slices[sk] = rs
    if set(seen_receipt_slices) != set(expected_slices):
        raise DeliveryV2Error(
            400,
            "delivery_export_receipt_invalid",
            "receipt does not cover all slices in frozen package",
        )

    row.status = EXPORT_STATUS_SUCCEEDED
    row.receipt_json = dict(receipt)
    row.error_code = None
    row.error_detail = None
    row.completed_at = ts
    row.updated_at = ts
    pkg.status = PACKAGE_STATUS_EXPORTED
    if pkg.exported_at is None:
        pkg.exported_at = ts
    pkg.updated_at = ts

    await record_audit_async(
        session,
        action="v2_delivery_export_succeeded",
        resource_type="v2_delivery_export",
        resource_id=clean_id,
        details={
            "package_id": pkg.package_id,
            "root_plan_run_id": int(pkg.root_plan_run_id),
            "manifest_sha256": pkg.manifest_sha256,
            "target_folder_name": row.target_folder_name,
            "merge_strategy": row.merge_strategy,
            "attempt": int(attempt),
            "exporter_host_id": host,
            "slice_count": len(seen_receipt_slices),
        },
        user_id=row.requested_by_id,
        username=row.requested_by,
    )
    await session.commit()
    await _emit_export_status_best_effort(row, event_reason="completed")
    return _export_summary(row)
