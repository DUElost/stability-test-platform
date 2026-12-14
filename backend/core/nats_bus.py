"""V2 控制面 NATS JetStream 纯异步总线 / 持久化队列 / KV 端口（ADR-0074 D1）。

位于 ``backend.core`` 层（遵循 ``.importlinter`` C1/C4，不依赖 FastAPI/Models/Services）。
单一 NATS JetStream 进程承载四类职责：
1. ``STP_EVENTS`` Stream：Agent 实时状态边、日志发生摘要（``stp.events.>``）；
2. ``STP_JOBS`` Stream（WorkQueue）：准入与后处理异步任务队列（``stp.jobs.>``）；
3. ``STP_COMMANDS`` Stream：控制面下发给 Agent 的有界指令与中止流（``stp.commands.>``）；
4. 4 个 KV Bucket：``device_presence``（TTL 驱动离线检测）、``host_capabilities``、
   ``job_progress``、``rate_limits``。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

import nats
from nats.aio.client import Client as NatsClient
from nats.js import JetStreamContext
from nats.js.api import KeyValueConfig, PubAck, RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import (
    BucketNotFoundError,
    KeyDeletedError,
    KeyNotFoundError,
    NoKeysError,
    NotFoundError,
)
from nats.js.kv import KeyValue

from backend.core.settings.v2_infra import NatsSettings, get_nats_settings

logger = logging.getLogger(__name__)

# ── 权威拓扑命名（ADR-0074 D1）──────────────────────────────────────────────

STREAM_EVENTS = "STP_EVENTS"
STREAM_JOBS = "STP_JOBS"
STREAM_COMMANDS = "STP_COMMANDS"

SUBJECT_EVENTS_WILDCARD = "stp.events.>"
SUBJECT_JOBS_WILDCARD = "stp.jobs.>"
SUBJECT_COMMANDS_WILDCARD = "stp.commands.>"

KV_DEVICE_PRESENCE = "device_presence"
KV_HOST_CAPABILITIES = "host_capabilities"
KV_JOB_PROGRESS = "job_progress"
KV_RATE_LIMITS = "rate_limits"

ALL_STREAMS: tuple[str, ...] = (STREAM_EVENTS, STREAM_JOBS, STREAM_COMMANDS)
ALL_KV_BUCKETS: tuple[str, ...] = (
    KV_DEVICE_PRESENCE,
    KV_HOST_CAPABILITIES,
    KV_JOB_PROGRESS,
    KV_RATE_LIMITS,
)


def redact_nats_url(url: str) -> str:
    """脱敏 NATS URL 中的内嵌凭据，防止日志泄漏。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-nats-url>"
    if parts.username or parts.password:
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        netloc = f"***@{host}{port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return url


@dataclass(frozen=True)
class NatsTopologySpec:
    streams: tuple[StreamConfig, ...]
    kv_buckets: tuple[KeyValueConfig, ...]


def build_default_topology(settings: NatsSettings) -> NatsTopologySpec:
    """根据 NatsSettings 构造有界留存的 3 Stream + 4 KV 拓扑规格。"""
    max_bytes = int(settings.stp_v2_nats_stream_max_bytes)
    presence_ttl = float(settings.stp_v2_nats_kv_presence_ttl_seconds)

    streams = (
        StreamConfig(
            name=STREAM_EVENTS,
            subjects=[SUBJECT_EVENTS_WILDCARD],
            retention=RetentionPolicy.LIMITS,
            storage=StorageType.FILE,
            max_bytes=max_bytes,
            max_age=7 * 86400,
            duplicate_window=120,
        ),
        StreamConfig(
            name=STREAM_JOBS,
            subjects=[SUBJECT_JOBS_WILDCARD],
            retention=RetentionPolicy.WORK_QUEUE,
            storage=StorageType.FILE,
            max_bytes=max_bytes,
            max_age=7 * 86400,
            duplicate_window=120,
        ),
        StreamConfig(
            name=STREAM_COMMANDS,
            subjects=[SUBJECT_COMMANDS_WILDCARD],
            retention=RetentionPolicy.LIMITS,
            storage=StorageType.FILE,
            max_bytes=max_bytes,
            max_age=86400,
            duplicate_window=120,
        ),
    )

    presence_marker_ttl = max(presence_ttl * 4.0, 300.0)
    kv_buckets = (
        KeyValueConfig(
            bucket=KV_DEVICE_PRESENCE,
            description="V2 device & host live presence telemetry (TTL-driven offline detection)",
            history=1,
            ttl=presence_ttl,
            limit_marker_ttl=presence_marker_ttl,
            storage=StorageType.FILE,
            max_bytes=max(16 * 1024 * 1024, max_bytes // 4),
        ),
        KeyValueConfig(
            bucket=KV_HOST_CAPABILITIES,
            description="V2 host script/tool digests and hardware capability snapshots",
            history=2,
            storage=StorageType.FILE,
            max_bytes=max(16 * 1024 * 1024, max_bytes // 4),
        ),
        KeyValueConfig(
            bucket=KV_JOB_PROGRESS,
            description="V2 six-stage live job progress snapshots",
            history=2,
            ttl=86400,
            storage=StorageType.FILE,
            max_bytes=max(16 * 1024 * 1024, max_bytes // 4),
        ),
        KeyValueConfig(
            bucket=KV_RATE_LIMITS,
            description="V2 distributed concurrency permits and rate-limit state",
            history=1,
            ttl=300,
            storage=StorageType.FILE,
            max_bytes=16 * 1024 * 1024,
        ),
    )
    return NatsTopologySpec(streams=streams, kv_buckets=kv_buckets)


class NatsBusError(RuntimeError):
    """NATS JetStream 端口基础异常。"""


class NatsBus:
    """纯异步 NATS JetStream 连接与拓扑封装。"""

    def __init__(self, settings: Optional[NatsSettings] = None) -> None:
        self._settings = settings or get_nats_settings()
        self._nc: Optional[NatsClient] = None
        self._js: Optional[JetStreamContext] = None
        self._kv_cache: dict[str, KeyValue] = {}
        self._lock = asyncio.Lock()

    @property
    def settings(self) -> NatsSettings:
        return self._settings

    @property
    def is_connected(self) -> bool:
        return self._nc is not None and self._nc.is_connected

    @property
    def client(self) -> NatsClient:
        if self._nc is None or not self._nc.is_connected:
            raise NatsBusError("NATS client is not connected")
        return self._nc

    @property
    def jetstream(self) -> JetStreamContext:
        if self._js is None or not self.is_connected:
            raise NatsBusError("NATS JetStream context is not initialised")
        return self._js

    async def connect(self, *, ensure_topology: bool = True) -> None:
        """幂等建立 NATS 连接并初始化 3 Stream + 4 KV 拓扑。"""
        async with self._lock:
            if self.is_connected and self._js is not None:
                return

            async def _on_error(exc: Exception) -> None:
                logger.warning("nats_client_error — %s", exc)

            async def _on_disconnected() -> None:
                logger.warning(
                    "nats_disconnected url=%s",
                    redact_nats_url(self._settings.stp_v2_nats_url),
                )

            async def _on_reconnected() -> None:
                logger.info(
                    "nats_reconnected url=%s",
                    redact_nats_url(self._settings.stp_v2_nats_url),
                )

            connect_kwargs: dict[str, Any] = {
                "servers": [self._settings.stp_v2_nats_url],
                "connect_timeout": self._settings.stp_v2_nats_connect_timeout_seconds,
                "name": "stp-control-plane-v2",
                "error_cb": _on_error,
                "disconnected_cb": _on_disconnected,
                "reconnected_cb": _on_reconnected,
                "max_reconnect_attempts": -1,
            }
            token = self._settings.stp_v2_nats_token.strip()
            if token:
                connect_kwargs["token"] = token

            try:
                self._nc = await nats.connect(**connect_kwargs)
                self._js = self._nc.jetstream()
            except Exception as exc:
                self._nc = None
                self._js = None
                raise NatsBusError(
                    f"Failed to connect NATS at {redact_nats_url(self._settings.stp_v2_nats_url)}: {exc}"
                ) from exc

            if ensure_topology:
                try:
                    await self.ensure_topology()
                except Exception as exc:
                    nc = self._nc
                    self._nc = None
                    self._js = None
                    self._kv_cache.clear()
                    if nc is not None and not nc.is_closed:
                        await nc.close()
                    raise NatsBusError(f"Failed to ensure NATS JetStream topology: {exc}") from exc

            logger.info(
                "nats_bus_connected url=%s streams=%d kv_buckets=%d",
                redact_nats_url(self._settings.stp_v2_nats_url),
                len(ALL_STREAMS),
                len(ALL_KV_BUCKETS),
            )

    async def ensure_topology(self) -> None:
        """幂等建表/对齐 ADR-0074 D1 规定的 3 Stream 与 4 KV Bucket。"""
        js = self.jetstream
        topo = build_default_topology(self._settings)

        for stream_cfg in topo.streams:
            try:
                await js.stream_info(stream_cfg.name)
                await js.update_stream(config=stream_cfg)
            except NotFoundError:
                await js.add_stream(config=stream_cfg)

        for kv_cfg in topo.kv_buckets:
            try:
                kv = await js.key_value(kv_cfg.bucket)
                await self._reconcile_existing_kv_stream(js, kv_cfg)
            except BucketNotFoundError:
                kv = await js.create_key_value(config=kv_cfg)
            self._kv_cache[kv_cfg.bucket] = kv

    async def _reconcile_existing_kv_stream(
        self,
        js: JetStreamContext,
        kv_cfg: KeyValueConfig,
    ) -> None:
        """幂等对齐已存在 KV Bucket 的底层 Stream 配置（含 NATS ADR-43 过期 delete marker）。"""
        stream_name = f"KV_{kv_cfg.bucket}"
        si = await js.stream_info(stream_name)
        cfg = si.config
        changed = False

        if kv_cfg.ttl is not None and cfg.max_age != kv_cfg.ttl:
            cfg.max_age = kv_cfg.ttl
            changed = True
            if kv_cfg.ttl > 0 and (cfg.duplicate_window is None or cfg.duplicate_window > kv_cfg.ttl):
                cfg.duplicate_window = kv_cfg.ttl

        if kv_cfg.max_bytes is not None and cfg.max_bytes != kv_cfg.max_bytes:
            cfg.max_bytes = kv_cfg.max_bytes
            changed = True

        if kv_cfg.limit_marker_ttl is not None and kv_cfg.limit_marker_ttl > 0:
            if cfg.subject_delete_marker_ttl != kv_cfg.limit_marker_ttl:
                cfg.subject_delete_marker_ttl = kv_cfg.limit_marker_ttl
                changed = True
            if not cfg.allow_msg_ttl:
                cfg.allow_msg_ttl = True
                changed = True

        if changed:
            await js.update_stream(config=cfg)
            logger.info(
                "nats_kv_stream_reconciled bucket=%s max_age=%s marker_ttl=%s",
                kv_cfg.bucket,
                cfg.max_age,
                cfg.subject_delete_marker_ttl,
            )

    async def get_kv(self, bucket: str) -> KeyValue:
        kv = self._kv_cache.get(bucket)
        if kv is None:
            kv = await self.jetstream.key_value(bucket)
            self._kv_cache[bucket] = kv
        return kv

    async def publish_jetstream(
        self,
        subject: str,
        payload: bytes,
        *,
        msg_id: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 5.0,
    ) -> PubAck:
        """向 JetStream 持久化发布消息；传入 ``msg_id`` 启用 NATS 窗口去重。"""
        pub_headers = dict(headers) if headers else {}
        if msg_id:
            pub_headers["Nats-Msg-Id"] = msg_id
        return await self.jetstream.publish(
            subject,
            payload,
            headers=pub_headers or None,
            timeout=timeout,
        )

    async def publish_core(self, subject: str, payload: bytes) -> None:
        """低延迟核心 NATS 发布（用于前端 EventHub 瞬时增量扇出）。"""
        await self.client.publish(subject, payload)

    async def subscribe_core(
        self,
        subject: str,
        *,
        cb: Callable[[Any], Awaitable[None]],
        queue: str = "",
    ) -> Any:
        """低延迟核心 NATS 订阅（EventHub 多实例广播扇出使用 ``queue=""``）。"""
        return await self.client.subscribe(subject, queue=queue, cb=cb)

    async def kv_put(self, bucket: str, key: str, value: bytes) -> int:
        kv = await self.get_kv(bucket)
        return await kv.put(key, value)

    async def kv_get_entry(self, bucket: str, key: str) -> Optional[tuple[bytes, int]]:
        """读取 KV 键的当前有效值与版本号；键不存在或已删除/过期返回 ``None``。"""
        kv = await self.get_kv(bucket)
        try:
            entry = await kv.get(key)
        except (KeyNotFoundError, KeyDeletedError):
            return None
        return entry.value, int(entry.revision)

    async def kv_get(self, bucket: str, key: str) -> Optional[bytes]:
        pair = await self.kv_get_entry(bucket, key)
        return pair[0] if pair is not None else None

    async def kv_delete(self, bucket: str, key: str) -> None:
        kv = await self.get_kv(bucket)
        await kv.delete(key)

    async def kv_keys(self, bucket: str) -> list[str]:
        kv = await self.get_kv(bucket)
        try:
            return list(await kv.keys())
        except NoKeysError:
            return []

    async def health_check(self, *, timeout: float = 2.0) -> dict[str, Any]:
        """探测 NATS 连通性与 JetStream 账户状态（不泄露凭据）。"""
        if not self.is_connected:
            return {
                "connected": False,
                "url": redact_nats_url(self._settings.stp_v2_nats_url),
                "jetstream_ready": False,
            }
        info = await asyncio.wait_for(self.jetstream.account_info(), timeout=timeout)
        return {
            "connected": True,
            "url": redact_nats_url(self._settings.stp_v2_nats_url),
            "jetstream_ready": True,
            "streams": info.streams,
            "consumers": info.consumers,
            "memory_bytes": info.memory,
            "storage_bytes": info.storage,
        }

    async def close(self) -> None:
        async with self._lock:
            self._kv_cache.clear()
            self._js = None
            nc = self._nc
            self._nc = None
            if nc is not None and not nc.is_closed:
                try:
                    await nc.drain()
                except Exception:
                    logger.debug("nats_drain_failed_closing_directly", exc_info=True)
                    await nc.close()


# ── 模块级单例管理（由 backend/main.py lifespan 装配与收尾）─────────────────────

_nats_bus: Optional[NatsBus] = None


def is_nats_enabled() -> bool:
    return bool(get_nats_settings().stp_v2_nats_enabled)


def is_nats_ready() -> bool:
    return _nats_bus is not None and _nats_bus.is_connected


def get_nats_bus() -> NatsBus:
    if _nats_bus is None or not _nats_bus.is_connected:
        raise NatsBusError("NATS bus is not connected — enable STP_V2_NATS_ENABLED=1 first")
    return _nats_bus


async def connect_nats_bus(settings: Optional[NatsSettings] = None) -> NatsBus:
    global _nats_bus
    bus = _nats_bus or NatsBus(settings=settings)
    await bus.connect(ensure_topology=True)
    _nats_bus = bus
    return bus


async def close_nats_bus() -> None:
    global _nats_bus
    bus = _nats_bus
    _nats_bus = None
    if bus is not None:
        await bus.close()


def reset_nats_bus_for_tests() -> None:
    """仅供隔离测试清理模块状态。"""
    global _nats_bus
    _nats_bus = None
