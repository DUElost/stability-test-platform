"""V2 单节点 S3 兼容对象存储核心端口（ADR-0076 v1.1 D1）。

位于 ``backend.core`` 层（遵循 ``.importlinter`` C1/C4，不依赖 FastAPI/Models/Services）。
协议层仅依赖标准 S3 SigV4（客户端使用 Apache-2.0 ``minio`` Python S3 SDK，服务端首选
Apache-2.0 单二进制 SeaweedFS ``weed mini``，RustFS 保留为备选，兼容任意标准 S3 服务端）。
职责边界：
- 控制面仅承担鉴权、对象键安全校验、预签名 URL 离线 SigV4 签发与 ``stat_object`` 核验；
- 大文件字节流（固件包 / 工具包 / 代表证据 ``zstd`` 归档 / 4C 自定义产物）由 Agent 直接经
  HTTP PUT/GET 与对象存储节点（预演 8.31 / 生产 15.4）传输，不经控制面中转；
- 全部同步 S3 网络调用经 ``asyncio.to_thread`` 卸载，绝不阻塞 FastAPI 事件循环。
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Optional

from minio import Minio
from minio.commonconfig import ENABLED, Filter
from minio.error import MinioException, S3Error
from minio.lifecycleconfig import Expiration, LifecycleConfig, Rule
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from backend.core.settings.v2_infra import ObjectStoreSettings, get_object_store_settings

logger = logging.getLogger(__name__)

_SAFE_KEY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._:@+=-]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_OBJECT_KEY_LEN = 512


class ObjectRole(str, Enum):
    """V2 对象存储四桶角色映射（ADR-0076 D1）。"""

    FIRMWARE = "firmware"
    TOOL = "tool"
    EVIDENCE = "evidence"
    CUSTOM_ARTIFACT = "custom_artifact"


class ObjectStoreError(RuntimeError):
    """对象存储端口基础异常。"""


class InvalidObjectKeyError(ValueError):
    """对象键违反安全路径规则（路径穿越、绝对路径、非法字符等）。"""


class InvalidDigestError(ValueError):
    """SHA256 摘要格式非法。"""


def validate_object_key(key: str) -> str:
    """强校验 S3 对象键：拒绝绝对路径、``..`` 穿越、反斜杠与控制字符。"""
    if not isinstance(key, str):
        raise InvalidObjectKeyError("object_key must be a string")
    cleaned = key.strip()
    if not cleaned:
        raise InvalidObjectKeyError("object_key must not be empty")
    if len(cleaned) > _MAX_OBJECT_KEY_LEN:
        raise InvalidObjectKeyError(f"object_key exceeds max length {_MAX_OBJECT_KEY_LEN}")
    if cleaned.startswith("/") or cleaned.endswith("/") or "\\" in cleaned or "//" in cleaned:
        raise InvalidObjectKeyError(f"object_key contains illegal slash layout: {cleaned!r}")
    segments = cleaned.split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise InvalidObjectKeyError(f"object_key contains path traversal segment: {cleaned!r}")
        if not _SAFE_KEY_SEGMENT_RE.match(seg):
            raise InvalidObjectKeyError(f"object_key segment has illegal characters: {seg!r}")
    return cleaned


def validate_sha256(digest: str) -> str:
    """校验并返回规范小写 64 位十六进制 SHA256 摘要。"""
    if not isinstance(digest, str):
        raise InvalidDigestError("sha256 must be a string")
    normalized = digest.strip().lower()
    if not _SHA256_RE.match(normalized):
        raise InvalidDigestError("sha256 must be a 64-character hex digest")
    return normalized


@dataclass(frozen=True)
class PresignedUrlGrant:
    url: str
    method: str
    bucket: str
    object_key: str
    expires_at: datetime
    ttl_seconds: int


@dataclass(frozen=True)
class StoredObjectMeta:
    bucket: str
    object_key: str
    size_bytes: int
    etag: str
    content_type: str
    last_modified: Optional[datetime]
    metadata: dict[str, str]


@dataclass(frozen=True)
class ObjectListPage:
    items: list[StoredObjectMeta]
    truncated: bool
    next_cursor: Optional[str]


class ObjectStoreClient:
    """MinIO / S3 异步端口，分离内部管理端点与对外预签名端点防止 SigV4 Host 漂移。"""

    def __init__(self, settings: Optional[ObjectStoreSettings] = None) -> None:
        self._settings = settings or get_object_store_settings()
        access_key = self._settings.stp_v2_object_store_access_key.strip()
        secret_key = self._settings.stp_v2_object_store_secret_key.strip()
        if not access_key or not secret_key:
            raise ObjectStoreError(
                "Object store credentials missing — set STP_V2_OBJECT_STORE_ACCESS_KEY "
                "and STP_V2_OBJECT_STORE_SECRET_KEY"
            )

        region = self._settings.stp_v2_object_store_region.strip() or "us-east-1"
        self._admin_client = Minio(
            self._settings.stp_v2_object_store_endpoint.strip(),
            access_key=access_key,
            secret_key=secret_key,
            secure=self._settings.stp_v2_object_store_secure,
            region=region,
        )
        # 独立签名客户端：显式传 region 保证 presigned_* 纯离线 CPU 签名且 Host 与 Agent 实连一致
        self._signer_client = Minio(
            self._settings.effective_public_endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=self._settings.stp_v2_object_store_secure,
            region=region,
        )

    @property
    def settings(self) -> ObjectStoreSettings:
        return self._settings

    def bucket_for_role(self, role: ObjectRole) -> str:
        mapping = {
            ObjectRole.FIRMWARE: self._settings.stp_v2_object_store_bucket_firmware,
            ObjectRole.TOOL: self._settings.stp_v2_object_store_bucket_tools,
            ObjectRole.EVIDENCE: self._settings.stp_v2_object_store_bucket_evidence,
            ObjectRole.CUSTOM_ARTIFACT: self._settings.stp_v2_object_store_bucket_custom_artifacts,
        }
        return mapping[role]

    def _ensure_buckets_sync(self) -> list[str]:
        created: list[str] = []
        for bucket in self._settings.managed_buckets:
            if not self._admin_client.bucket_exists(bucket):
                self._admin_client.make_bucket(bucket)
                created.append(bucket)

        # 为 4C 自定义产物桶配置自动过期 TTL（ADR-0076 D1）
        custom_bucket = self._settings.stp_v2_object_store_bucket_custom_artifacts
        ttl_days = int(self._settings.stp_v2_object_store_custom_ttl_days)
        lifecycle = LifecycleConfig(
            [
                Rule(
                    ENABLED,
                    rule_filter=Filter(prefix=""),
                    rule_id="stp-custom-artifacts-ttl",
                    expiration=Expiration(days=ttl_days),
                )
            ]
        )
        self._admin_client.set_bucket_lifecycle(custom_bucket, lifecycle)
        return created

    async def ensure_buckets(self) -> list[str]:
        """幂等创建 4 个标准桶并为自定义产物桶设置自动 TTL 生命周期。"""
        created = await asyncio.to_thread(self._ensure_buckets_sync)
        if created:
            logger.info("object_store_buckets_created buckets=%s", created)
        return created

    def presign_put(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        ttl_seconds: Optional[int] = None,
    ) -> PresignedUrlGrant:
        """离线签发短时效 HTTP PUT 预签名 URL（纯 CPU <0.1ms，无网络往返）。"""
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        ttl = int(ttl_seconds or self._settings.stp_v2_object_store_presign_ttl_seconds)
        ttl = max(60, min(ttl, 3600))
        url = self._signer_client.presigned_put_object(
            bucket,
            safe_key,
            expires=timedelta(seconds=ttl),
        )
        return PresignedUrlGrant(
            url=url,
            method="PUT",
            bucket=bucket,
            object_key=safe_key,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
            ttl_seconds=ttl,
        )

    def presign_get(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        ttl_seconds: Optional[int] = None,
        response_headers: Optional[dict[str, str]] = None,
    ) -> PresignedUrlGrant:
        """离线签发短时效 HTTP GET 预签名下载 URL（可透传 response-* 覆盖响应头）。"""
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        ttl = int(ttl_seconds or self._settings.stp_v2_object_store_presign_ttl_seconds)
        ttl = max(60, min(ttl, 3600))
        url = self._signer_client.presigned_get_object(
            bucket,
            safe_key,
            expires=timedelta(seconds=ttl),
            response_headers=response_headers,
        )
        return PresignedUrlGrant(
            url=url,
            method="GET",
            bucket=bucket,
            object_key=safe_key,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
            ttl_seconds=ttl,
        )

    def _stat_object_sync(self, bucket: str, safe_key: str) -> Optional[StoredObjectMeta]:
        try:
            stat = self._admin_client.stat_object(bucket, safe_key)
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
                return None
            raise ObjectStoreError(f"MinIO stat_object failed ({exc.code}): {exc.message}") from exc
        except (MinioException, Urllib3HTTPError, OSError) as exc:
            raise ObjectStoreError(f"ObjectStore stat_object transport failed: {exc}") from exc
        raw_meta = dict(stat.metadata or {})
        meta = {str(k).lower(): str(v) for k, v in raw_meta.items()}
        return StoredObjectMeta(
            bucket=bucket,
            object_key=safe_key,
            size_bytes=int(stat.size or 0),
            etag=(stat.etag or "").strip('"'),
            content_type=str(stat.content_type or ""),
            last_modified=stat.last_modified,
            metadata=meta,
        )

    async def stat_object(self, *, role: ObjectRole, object_key: str) -> Optional[StoredObjectMeta]:
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        return await asyncio.to_thread(self._stat_object_sync, bucket, safe_key)

    def _list_objects_sync(
        self,
        bucket: str,
        prefix: str,
        limit: int,
        start_after: Optional[str],
    ) -> ObjectListPage:
        bounded_limit = max(1, int(limit))
        collected: list[StoredObjectMeta] = []
        iterator = None
        try:
            iterator = self._admin_client.list_objects(
                bucket,
                prefix=prefix,
                recursive=True,
                start_after=start_after,
            )
            for obj in iterator:
                obj_name = str(getattr(obj, "object_name", "") or "")
                if not obj_name or obj_name.endswith("/"):
                    continue
                collected.append(
                    StoredObjectMeta(
                        bucket=bucket,
                        object_key=obj_name,
                        size_bytes=int(getattr(obj, "size", 0) or 0),
                        etag=str(getattr(obj, "etag", "") or "").strip('"'),
                        content_type=str(getattr(obj, "content_type", "") or ""),
                        last_modified=getattr(obj, "last_modified", None),
                        metadata={},
                    )
                )
                if len(collected) >= bounded_limit + 1:
                    break
        except S3Error as exc:
            raise ObjectStoreError(
                f"ObjectStore list_objects failed ({exc.code})"
            ) from exc
        except (MinioException, Urllib3HTTPError, OSError) as exc:
            raise ObjectStoreError("ObjectStore list_objects transport failed") from exc
        finally:
            close_fn = getattr(iterator, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        truncated = len(collected) > bounded_limit
        page_items = collected[:bounded_limit]
        next_cursor = page_items[-1].object_key if truncated and page_items else None
        return ObjectListPage(
            items=page_items,
            truncated=truncated,
            next_cursor=next_cursor,
        )

    async def list_objects(
        self,
        *,
        role: ObjectRole,
        prefix: str,
        limit: int = 200,
        start_after: Optional[str] = None,
    ) -> ObjectListPage:
        """Bounded S3 listing offloaded via asyncio.to_thread (reads at most limit+1)."""
        if (
            not isinstance(prefix, str)
            or not prefix
            or len(prefix) > _MAX_OBJECT_KEY_LEN
            or prefix.startswith("/")
            or chr(92) in prefix
            or ".." in prefix.split("/")
        ):
            raise InvalidObjectKeyError("prefix must be a safe relative object prefix")
        if start_after is not None and not isinstance(start_after, str):
            raise InvalidObjectKeyError("start_after must be a string when provided")
        bucket = self.bucket_for_role(role)
        return await asyncio.to_thread(
            self._list_objects_sync,
            bucket,
            prefix,
            max(1, int(limit)),
            start_after,
        )

    def _put_bytes_sync(
        self,
        bucket: str,
        safe_key: str,
        data: bytes,
        content_type: str,
    ) -> StoredObjectMeta:
        try:
            res = self._admin_client.put_object(
                bucket,
                safe_key,
                io.BytesIO(data),
                length=len(data),
                content_type=content_type,
            )
        except S3Error as exc:
            raise ObjectStoreError(
                f"ObjectStore put_object failed ({exc.code}): {exc.message}"
            ) from exc
        except (MinioException, Urllib3HTTPError, OSError) as exc:
            raise ObjectStoreError(
                f"ObjectStore put_object transport failed: {exc}"
            ) from exc
        return StoredObjectMeta(
            bucket=bucket,
            object_key=safe_key,
            size_bytes=len(data),
            etag=(getattr(res, "etag", "") or "").strip('"'),
            content_type=content_type,
            last_modified=datetime.now(timezone.utc),
            metadata={},
        )

    async def put_bytes(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredObjectMeta:
        """向对象存储原子写入小型受控载荷（如 A 段不可变 manifest 与预览 .xls）。"""
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        return await asyncio.to_thread(
            self._put_bytes_sync, bucket, safe_key, data, content_type,
        )

    def _get_bytes_sync(
        self,
        bucket: str,
        safe_key: str,
        max_bytes: int,
    ) -> Optional[bytes]:
        resp = None
        try:
            resp = self._admin_client.get_object(bucket, safe_key)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ObjectStoreError(
                        f"ObjectStore get_object exceeded max_bytes={max_bytes}: {bucket}/{safe_key}"
                    )
                chunks.append(chunk)
            return b"".join(chunks)
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
                return None
            raise ObjectStoreError(
                f"ObjectStore get_object failed ({exc.code}): {exc.message}"
            ) from exc
        except (MinioException, Urllib3HTTPError, OSError) as exc:
            raise ObjectStoreError(
                f"ObjectStore get_object transport failed: {exc}"
            ) from exc
        finally:
            if resp is not None:
                try:
                    resp.close()
                finally:
                    resp.release_conn()

    async def get_bytes(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        max_bytes: int = 128 * 1024 * 1024,
    ) -> Optional[bytes]:
        """受限大小读取对象字节流（不存在返回 None；始终释放底层 HTTP 连接）。"""
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        return await asyncio.to_thread(
            self._get_bytes_sync, bucket, safe_key, max(1, int(max_bytes)),
        )

    def _delete_object_sync(self, bucket: str, safe_key: str) -> None:
        try:
            self._admin_client.remove_object(bucket, safe_key)
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
                return
            raise ObjectStoreError(
                f"ObjectStore remove_object failed ({exc.code}): {exc.message}"
            ) from exc
        except (MinioException, Urllib3HTTPError, OSError) as exc:
            raise ObjectStoreError(
                f"ObjectStore remove_object transport failed: {exc}"
            ) from exc

    async def delete_object(self, *, role: ObjectRole, object_key: str) -> None:
        """幂等删除单个对象（用于事务失败回滚清理未提交产物）。"""
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        await asyncio.to_thread(self._delete_object_sync, bucket, safe_key)

    def _health_check_sync(self) -> dict[str, Any]:
        missing = [
            bucket
            for bucket in self._settings.managed_buckets
            if not self._admin_client.bucket_exists(bucket)
        ]
        return {
            "ready": len(missing) == 0,
            "endpoint": self._settings.stp_v2_object_store_endpoint,
            "public_endpoint": self._settings.effective_public_endpoint,
            "buckets": list(self._settings.managed_buckets),
            "missing_buckets": missing,
        }

    async def health_check(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._health_check_sync)


# ── 模块级单例管理（由 backend/main.py lifespan 装配与收尾）─────────────────────

_object_store: Optional[ObjectStoreClient] = None


def is_object_store_enabled() -> bool:
    return bool(get_object_store_settings().stp_v2_object_store_enabled)


def is_object_store_ready() -> bool:
    return _object_store is not None


def get_object_store() -> ObjectStoreClient:
    if _object_store is None:
        raise ObjectStoreError(
            "Object store is not initialised — enable STP_V2_OBJECT_STORE_ENABLED=1 first"
        )
    return _object_store


async def init_object_store(
    settings: Optional[ObjectStoreSettings] = None,
    *,
    ensure_buckets: bool = True,
) -> ObjectStoreClient:
    global _object_store
    client = ObjectStoreClient(settings=settings)
    if ensure_buckets:
        await client.ensure_buckets()
    _object_store = client
    logger.info(
        "object_store_ready endpoint=%s public_endpoint=%s buckets=%s",
        client.settings.stp_v2_object_store_endpoint,
        client.settings.effective_public_endpoint,
        list(client.settings.managed_buckets),
    )
    return client


def close_object_store() -> None:
    global _object_store
    _object_store = None


def reset_object_store_for_tests() -> None:
    """仅供隔离测试清理模块状态。"""
    global _object_store
    _object_store = None
