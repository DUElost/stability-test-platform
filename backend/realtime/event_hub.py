"""V2 无状态多实例 UI 实时事件扇出中枢（ADR-0078 D2.1）。

架构边界：
- 位于 ``backend.realtime`` 层（遵循 ``.importlinter`` C1，仅依赖标准库与 ``backend.core``，
  不反向依赖 ``backend.services`` 或 ``fastapi`` / ``starlette``）；
- 当控制面启用 NATS 时订阅核心主题 ``<prefix>.>``（默认 ``stp.ui.>``），以广播模式
  （``queue=""``）把任一实例发布的增量事件低延迟扇出至全部控制面实例的本地订阅者；
- 未连接 NATS 时自动运行于进程内本地扇出模式，单节点预演与隔离单测零外部依赖；
- 每个连接持有有界 ``asyncio.Queue`` 并采用 drop-oldest 背压策略：慢消费浏览器标签页
  永不阻塞 NATS 回调、永不拖慢其他订阅者、永不引发无界内存增长。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Optional
import uuid

from backend.core.nats_bus import NatsBus, get_nats_bus, is_nats_ready
from backend.core.settings.v2_infra import (
    RealtimeV2Settings,
    get_realtime_v2_settings,
)

logger = logging.getLogger(__name__)

ROOM_GLOBAL = "global"
ROOM_FLEET_DEVICES = "fleet:devices"

# 合法房间名严格白名单（拒绝通配符 * / >、空白、控制字符及无界长串）
_ROOM_PATTERN = re.compile(
    r"^(?:"
    r"global"
    r"|fleet:devices"
    r"|plan_run:[1-9]\d{0,17}"
    r"|job:[1-9]\d{0,17}"
    r"|host:[A-Za-z0-9_.-]{1,64}"
    r"|device:[A-Za-z0-9_.:-]{1,64}"
    r"|console:[A-Za-z0-9_-]{1,64}"
    r")$"
)

_SAFE_SUBJECT_CHAR_RE = re.compile(r"^[A-Za-z0-9_-]$")
_PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")


class InvalidRoomError(ValueError):
    """房间名不满足 V2 EventHub 格式白名单。"""


class RoomLimitExceededError(ValueError):
    """单连接已达最大房间订阅数上限。"""


def validate_room_name(room: str) -> str:
    """校验并返回规范房间名；非法抛出 ``InvalidRoomError``。"""
    if not isinstance(room, str) or len(room) > 128 or _ROOM_PATTERN.fullmatch(room) is None:
        raise InvalidRoomError(f"Invalid realtime room name: {room!r}")
    return room


def _encode_subject_token(raw: str) -> str:
    """将房间标识无损编码为单个合法 NATS 主题段（避开 `.` / `*` / `>` / 空白）。"""
    out: list[str] = []
    for ch in raw:
        if _SAFE_SUBJECT_CHAR_RE.match(ch):
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append(f"={b:02X}")
    return "".join(out) or "_"


def room_to_nats_subject(room: str, *, prefix: str = "stp.ui") -> str:
    """把合法房间名映射为 NATS 核心主题 ``<prefix>.<room_tokens>``。"""
    canonical = validate_room_name(room)
    clean_prefix = prefix.strip() or "stp.ui"
    if _PREFIX_PATTERN.fullmatch(clean_prefix) is None:
        raise ValueError(f"Invalid NATS UI subject prefix: {prefix!r}")
    if canonical == ROOM_GLOBAL:
        return f"{clean_prefix}.global"
    kind, ident = canonical.split(":", 1)
    return f"{clean_prefix}.{kind}.{_encode_subject_token(ident)}"


@dataclass(frozen=True)
class UiEvent:
    """V2 原生 WS / SSE 统一增量事件信封。"""

    type: str
    room: str
    payload: dict[str, Any]
    timestamp: str
    seq: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "room": self.room,
            "payload": self.payload,
            "timestamp": self.timestamp,
            "seq": self.seq,
        }

    def to_json_bytes(self) -> bytes:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_json_bytes(cls, raw: bytes) -> "UiEvent":
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("UiEvent payload must be a JSON object")
        room = validate_room_name(str(data.get("room", "")))
        event_type = str(data.get("type", "")).strip()
        if not event_type:
            raise ValueError("UiEvent type must be non-empty")
        payload = data.get("payload")
        if not isinstance(payload, dict):
            payload = {"value": payload}
        timestamp = str(data.get("timestamp") or datetime.now(timezone.utc).isoformat())
        seq = int(data.get("seq", 0))
        return cls(
            type=event_type,
            room=room,
            payload=payload,
            timestamp=timestamp,
            seq=seq,
        )


@dataclass(eq=False)
class EventSubscriber:
    """单个 WS / SSE 连接在 EventHub 内的有界订阅句柄。"""

    subscriber_id: str
    queue: asyncio.Queue[Optional[UiEvent]]
    max_rooms: int
    rooms: set[str] = field(default_factory=set)
    dropped_count: int = 0
    closed: bool = False

    def enqueue(self, event: UiEvent) -> bool:
        """非阻塞入队；队满时丢弃最旧一条（drop-oldest 背压），返回是否发生丢弃。"""
        if self.closed:
            return False
        dropped = False
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.dropped_count += 1
                dropped = True
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped_count += 1
            dropped = True
        return dropped

    def close(self) -> None:
        """标记关闭并尽力唤醒阻塞在 ``queue.get()`` 上的写协程。"""
        if self.closed:
            return
        self.closed = True
        if self.queue.full():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass


class EventHub:
    """无状态多实例 UI 事件扇出中枢（NATS Core Pub/Sub + 本地内存回退）。"""

    def __init__(
        self,
        *,
        settings: Optional[RealtimeV2Settings] = None,
        subject_prefix: Optional[str] = None,
        send_queue_size: Optional[int] = None,
        max_rooms_per_conn: Optional[int] = None,
    ) -> None:
        cfg = settings or get_realtime_v2_settings()
        self._subject_prefix = (subject_prefix or cfg.stp_v2_ws_subject_prefix).strip() or "stp.ui"
        if _PREFIX_PATTERN.fullmatch(self._subject_prefix) is None:
            raise ValueError(f"Invalid NATS UI subject prefix: {self._subject_prefix!r}")
        self._send_queue_size = int(send_queue_size or cfg.stp_v2_ws_send_queue_size)
        self._max_rooms_per_conn = int(max_rooms_per_conn or cfg.stp_v2_ws_max_rooms_per_conn)

        self._rooms: dict[str, set[EventSubscriber]] = {}
        self._subscribers: dict[str, EventSubscriber] = {}
        self._nats_bus: Optional[NatsBus] = None
        self._nats_sub: Any = None
        self._seq: int = 0
        self._lock = asyncio.Lock()

    @property
    def subject_prefix(self) -> str:
        return self._subject_prefix

    @property
    def nats_attached(self) -> bool:
        return (
            self._nats_sub is not None
            and self._nats_bus is not None
            and self._nats_bus.is_connected
        )

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def active_room_count(self) -> int:
        return len(self._rooms)

    async def start(self, bus: Optional[NatsBus] = None) -> None:
        """幂等挂载 NATS 广播订阅（若 NATS 已就绪）；未启用 NATS 时保持本地扇出模式。"""
        async with self._lock:
            if self._nats_sub is not None:
                return
            resolved_bus = bus
            if resolved_bus is None and is_nats_ready():
                resolved_bus = get_nats_bus()
            if resolved_bus is None or not resolved_bus.is_connected:
                logger.info(
                    "event_hub_v2_started mode=local prefix=%s",
                    self._subject_prefix,
                )
                return

            wildcard = f"{self._subject_prefix}.>"
            sub = await resolved_bus.subscribe_core(wildcard, cb=self._on_nats_message)
            self._nats_bus = resolved_bus
            self._nats_sub = sub
            logger.info(
                "event_hub_v2_started mode=nats subject=%s",
                wildcard,
            )

    async def stop(self) -> None:
        """关闭 NATS 订阅并唤醒所有本地活跃订阅者退出。"""
        async with self._lock:
            sub = self._nats_sub
            self._nats_sub = None
            self._nats_bus = None
            if sub is not None:
                try:
                    await sub.unsubscribe()
                except Exception:
                    logger.debug("event_hub_v2_nats_unsubscribe_failed", exc_info=True)

            subscribers = list(self._subscribers.values())
            self._subscribers.clear()
            self._rooms.clear()
            for subscriber in subscribers:
                subscriber.rooms.clear()
                subscriber.close()

    def register_subscriber(
        self,
        *,
        subscriber_id: Optional[str] = None,
        queue_size: Optional[int] = None,
        max_rooms: Optional[int] = None,
    ) -> EventSubscriber:
        """为新 WS / SSE 连接分配独立有界订阅句柄。"""
        sid = subscriber_id or uuid.uuid4().hex
        sub = EventSubscriber(
            subscriber_id=sid,
            queue=asyncio.Queue(maxsize=int(queue_size or self._send_queue_size)),
            max_rooms=int(max_rooms or self._max_rooms_per_conn),
        )
        self._subscribers[sid] = sub
        return sub

    def unregister_subscriber(self, subscriber: EventSubscriber) -> None:
        """连接断开时清理全部房间引用并释放空房间桶（零内存泄漏）。"""
        self._subscribers.pop(subscriber.subscriber_id, None)
        for room in list(subscriber.rooms):
            bucket = self._rooms.get(room)
            if bucket is not None:
                bucket.discard(subscriber)
                if not bucket:
                    self._rooms.pop(room, None)
        subscriber.rooms.clear()
        subscriber.close()

    def subscribe(self, subscriber: EventSubscriber, room: str) -> str:
        """校验格式与上限后加入指定房间（幂等）。"""
        canonical = validate_room_name(room)
        if canonical in subscriber.rooms:
            return canonical
        if len(subscriber.rooms) >= subscriber.max_rooms:
            raise RoomLimitExceededError(
                f"Subscriber reached room limit ({subscriber.max_rooms})"
            )
        subscriber.rooms.add(canonical)
        bucket = self._rooms.get(canonical)
        if bucket is None:
            bucket = set()
            self._rooms[canonical] = bucket
        bucket.add(subscriber)
        return canonical

    def unsubscribe(self, subscriber: EventSubscriber, room: str) -> bool:
        """退出指定房间并回收空房间桶；此前已订阅则返回 True。"""
        if not isinstance(room, str) or room not in subscriber.rooms:
            return False
        subscriber.rooms.discard(room)
        bucket = self._rooms.get(room)
        if bucket is not None:
            bucket.discard(subscriber)
            if not bucket:
                self._rooms.pop(room, None)
        return True

    async def publish(
        self,
        room: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        seq: Optional[int] = None,
        timestamp: Optional[str] = None,
    ) -> UiEvent:
        """向房间发布增量事件。

        若已挂载 NATS，事件仅发布到 NATS ``<prefix>.<room>``，由 NATS 广播回调统一投递至
        本实例与全部对等实例（避免本机重复投递）；若 NATS 瞬时异常则自动降级本地投递。
        """
        canonical = validate_room_name(room)
        clean_type = str(event_type).strip()
        if not clean_type:
            raise ValueError("event_type must be non-empty")
        self._seq += 1
        event = UiEvent(
            type=clean_type,
            room=canonical,
            payload=dict(payload),
            timestamp=timestamp or datetime.now(timezone.utc).isoformat(),
            seq=int(seq) if seq is not None else self._seq,
        )

        if self.nats_attached and self._nats_bus is not None:
            subject = room_to_nats_subject(canonical, prefix=self._subject_prefix)
            try:
                await self._nats_bus.publish_core(subject, event.to_json_bytes())
                return event
            except Exception:
                logger.warning(
                    "event_hub_v2_nats_publish_failed_fallback_local room=%s type=%s",
                    canonical,
                    clean_type,
                    exc_info=True,
                )

        self._dispatch_local(event)
        return event

    async def _on_nats_message(self, msg: Any) -> None:
        """NATS 广播回调：解析 ``UiEvent`` 并投递给订阅对应房间的本地连接。"""
        try:
            event = UiEvent.from_json_bytes(msg.data)
        except Exception:
            logger.warning(
                "event_hub_v2_malformed_nats_payload subject=%s",
                getattr(msg, "subject", "?"),
                exc_info=True,
            )
            return
        self._dispatch_local(event)

    def _dispatch_local(self, event: UiEvent) -> int:
        bucket = self._rooms.get(event.room)
        if not bucket:
            return 0
        delivered = 0
        for subscriber in list(bucket):
            if subscriber.closed:
                continue
            subscriber.enqueue(event)
            delivered += 1
        return delivered


# ── 模块级单例管理（由 backend/main.py lifespan 装配与收尾）─────────────────────

_event_hub: Optional[EventHub] = None


def is_ws_v2_enabled() -> bool:
    return bool(get_realtime_v2_settings().stp_v2_ws_enabled)


def get_event_hub() -> EventHub:
    global _event_hub
    if _event_hub is None:
        _event_hub = EventHub()
    return _event_hub


async def start_event_hub(bus: Optional[NatsBus] = None) -> EventHub:
    hub = get_event_hub()
    await hub.start(bus=bus)
    return hub


async def stop_event_hub() -> None:
    global _event_hub
    hub = _event_hub
    _event_hub = None
    if hub is not None:
        await hub.stop()


async def publish_ui_event(
    room: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    seq: Optional[int] = None,
) -> Optional[UiEvent]:
    """业务层便捷发布入口：开关未开启时静默返回 ``None``，不产生额外开销。"""
    if not is_ws_v2_enabled():
        return None
    return await get_event_hub().publish(room, event_type, payload, seq=seq)


def reset_event_hub_for_tests() -> None:
    """仅供隔离测试重置模块级 EventHub 单例。"""
    global _event_hub
    _event_hub = None
