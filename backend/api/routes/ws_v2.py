"""V2 FastAPI 原生 WebSocket 与 SSE 增量推流端点（ADR-0078 D2）。

安全与架构不变量：
1. 默认受 ``STP_V2_WS_ENABLED=0`` 门控，现网 V1 零行为变化；
2. 完整继承 ADR-0024 与 #904：服务端强制 Origin 白名单校验（拒绝 ``Origin: null``
   与非白名单外来 Origin），WS 在 ``accept()`` 之前即拒绝握手，SSE 返回 HTTP 403；
3. 纯异步鉴权：仅接受 ``Authorization: Bearer`` 或 HttpOnly Cookie（``ACCESS_COOKIE_NAME``），
   经 ``AsyncSessionLocal`` + ``authenticate_token_async`` 执行签名/type/exp/PK/``is_active``/``ver``
   全链路校验；不引入同步 DB 调用、不接受 URL query token、不设静态 ``WS_TOKEN`` 旁路、
   也不在 ``TESTING=1`` 下放行匿名连接；
4. 房间订阅受格式白名单与单连接上限（``stp_v2_ws_max_rooms_per_conn``）有界约束，
   连接重连风暴不触发额外 PG 实体查询，断开时立即释放全部房间句柄。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import AsyncIterator, Mapping, Optional

from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import StreamingResponse

from backend.core.cors import get_cors_allowed_origins
from backend.core.database import AsyncSessionLocal
from backend.core.security import ACCESS_COOKIE_NAME, extract_cookie_token
from backend.core.settings.v2_infra import get_realtime_v2_settings
from backend.models.user import User
from backend.realtime.event_hub import (
    EventHub,
    EventSubscriber,
    InvalidRoomError,
    ROOM_GLOBAL,
    RoomLimitExceededError,
    get_event_hub,
    is_ws_v2_enabled,
    validate_room_name,
)
from backend.services.auth_session import authenticate_token_async
from backend.services.errors import ServiceUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(tags=["realtime-v2"])

_MAX_CLIENT_FRAME_BYTES = 16 * 1024


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _origin_allowed(headers: Mapping[str, str]) -> bool:
    """服务端强制 Origin 白名单（ADR-0024 / #904）。

    - 浏览器 WebSocket 握手与跨源 SSE 必然携带 ``Origin``；``Origin: null`` 或不在
      ``CORS_ORIGINS`` 白名单中的来源一律拒绝；
    - 无 ``Origin`` 头（非浏览器 Bearer 客户端）交由后续强制 JWT 鉴权分支判定。
    """
    origin = headers.get("origin", "").strip()
    if not origin:
        return True
    if origin == "null":
        return False
    return origin in get_cors_allowed_origins()


def _extract_access_token(
    headers: Mapping[str, str],
    cookies: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """仅从 ``Authorization: Bearer`` 或 HttpOnly Cookie 提取 access token。"""
    auth_header = headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
        if candidate:
            return candidate
    if cookies is not None:
        cookie_token = cookies.get(ACCESS_COOKIE_NAME)
        if cookie_token:
            return cookie_token
    return extract_cookie_token(headers.get("cookie"), ACCESS_COOKIE_NAME)


async def authenticate_realtime_token(token: Optional[str]) -> Optional[User]:
    """纯异步全链路 token 校验（fail-closed：DB 异常或无凭据均返回 ``None``）。"""
    if not token:
        return None
    try:
        async with AsyncSessionLocal() as session:
            return await authenticate_token_async(
                session,
                token,
                expected_type="access",
            )
    except Exception:
        logger.warning("realtime_v2_auth_db_error", exc_info=True)
        return None


def _parse_rooms_param(raw_rooms: Optional[str]) -> list[str]:
    if raw_rooms is None:
        return [ROOM_GLOBAL]
    parts = [item.strip() for item in raw_rooms.split(",") if item.strip()]
    return parts or [ROOM_GLOBAL]


async def _send_json_locked(
    websocket: WebSocket,
    send_lock: asyncio.Lock,
    payload: dict,
) -> None:
    async with send_lock:
        await websocket.send_json(payload)


async def _handle_ws_client_frame(
    websocket: WebSocket,
    send_lock: asyncio.Lock,
    hub: EventHub,
    subscriber: EventSubscriber,
    raw_text: str,
) -> None:
    if len(raw_text.encode("utf-8")) > _MAX_CLIENT_FRAME_BYTES:
        await _send_json_locked(
            websocket,
            send_lock,
            {
                "type": "ERROR",
                "code": "FRAME_TOO_LARGE",
                "message": f"Client frame exceeds {_MAX_CLIENT_FRAME_BYTES} bytes",
                "timestamp": _now_iso(),
            },
        )
        return

    try:
        frame = json.loads(raw_text)
    except json.JSONDecodeError:
        await _send_json_locked(
            websocket,
            send_lock,
            {
                "type": "ERROR",
                "code": "INVALID_JSON",
                "message": "Client frame must be valid JSON",
                "timestamp": _now_iso(),
            },
        )
        return

    if not isinstance(frame, dict):
        await _send_json_locked(
            websocket,
            send_lock,
            {
                "type": "ERROR",
                "code": "INVALID_FRAME",
                "message": "Client frame must be a JSON object",
                "timestamp": _now_iso(),
            },
        )
        return

    action = str(frame.get("action") or "").strip().lower()
    if action == "ping":
        await _send_json_locked(
            websocket,
            send_lock,
            {
                "type": "PONG",
                "ts": frame.get("ts"),
                "timestamp": _now_iso(),
            },
        )
        return

    if action == "subscribe":
        room = frame.get("room")
        try:
            canonical = hub.subscribe(subscriber, room if isinstance(room, str) else "")
        except InvalidRoomError:
            await _send_json_locked(
                websocket,
                send_lock,
                {
                    "type": "ERROR",
                    "code": "INVALID_ROOM",
                    "room": room,
                    "message": "Invalid room name",
                    "timestamp": _now_iso(),
                },
            )
            return
        except RoomLimitExceededError:
            await _send_json_locked(
                websocket,
                send_lock,
                {
                    "type": "ERROR",
                    "code": "ROOM_LIMIT_EXCEEDED",
                    "room": room,
                    "message": f"Room limit ({subscriber.max_rooms}) exceeded",
                    "timestamp": _now_iso(),
                },
            )
            return
        await _send_json_locked(
            websocket,
            send_lock,
            {
                "type": "SUBSCRIBED",
                "room": canonical,
                "ok": True,
                "timestamp": _now_iso(),
            },
        )
        return

    if action == "unsubscribe":
        room = frame.get("room")
        removed = hub.unsubscribe(subscriber, room) if isinstance(room, str) else False
        await _send_json_locked(
            websocket,
            send_lock,
            {
                "type": "UNSUBSCRIBED",
                "room": room,
                "ok": removed,
                "timestamp": _now_iso(),
            },
        )
        return

    await _send_json_locked(
        websocket,
        send_lock,
        {
            "type": "ERROR",
            "code": "UNKNOWN_ACTION",
            "message": f"Unsupported action: {action!r}",
            "timestamp": _now_iso(),
        },
    )


async def _ws_writer_loop(
    websocket: WebSocket,
    send_lock: asyncio.Lock,
    subscriber: EventSubscriber,
    heartbeat_seconds: int,
) -> None:
    while True:
        try:
            event = await asyncio.wait_for(
                subscriber.queue.get(),
                timeout=float(heartbeat_seconds),
            )
        except asyncio.TimeoutError:
            await _send_json_locked(
                websocket,
                send_lock,
                {
                    "type": "PING",
                    "timestamp": _now_iso(),
                },
            )
            continue

        if event is None:
            # EventHub shutdown sentinel
            async with send_lock:
                await websocket.close(code=1001, reason="Server shutting down")
            return

        await _send_json_locked(websocket, send_lock, event.to_dict())


async def _ws_reader_loop(
    websocket: WebSocket,
    send_lock: asyncio.Lock,
    hub: EventHub,
    subscriber: EventSubscriber,
) -> None:
    while True:
        raw_text = await websocket.receive_text()
        await _handle_ws_client_frame(websocket, send_lock, hub, subscriber, raw_text)


@router.websocket("/ws/v2/dashboard")
async def v2_dashboard_websocket(websocket: WebSocket) -> None:
    """V2 FastAPI 原生 WebSocket 增量推流端点（与 ``/socket.io/`` 并存）。"""
    if not is_ws_v2_enabled():
        await websocket.close(code=1008, reason="V2 WebSocket disabled")
        return

    if not _origin_allowed(websocket.headers):
        logger.warning(
            "ws_v2_origin_rejected origin=%s",
            websocket.headers.get("origin"),
        )
        await websocket.close(code=1008, reason="Origin not allowed")
        return

    token = _extract_access_token(websocket.headers, websocket.cookies)
    user = await authenticate_realtime_token(token)
    if user is None:
        logger.info("ws_v2_auth_rejected has_token=%s", bool(token))
        await websocket.close(code=1008, reason="Authentication required")
        return

    await websocket.accept()

    settings = get_realtime_v2_settings()
    hub = get_event_hub()
    subscriber = hub.register_subscriber(
        queue_size=settings.stp_v2_ws_send_queue_size,
        max_rooms=settings.stp_v2_ws_max_rooms_per_conn,
    )
    try:
        requested_rooms = _parse_rooms_param(websocket.query_params.get("rooms"))
        subscribed_rooms: list[str] = []
        invalid_rooms: list[str] = []
        for room in requested_rooms:
            try:
                subscribed_rooms.append(hub.subscribe(subscriber, room))
            except (InvalidRoomError, RoomLimitExceededError):
                invalid_rooms.append(room)

        send_lock = asyncio.Lock()
        try:
            await _send_json_locked(
                websocket,
                send_lock,
                {
                    "type": "HELLO",
                    "protocol": "stp.ws.v2",
                    "user_id": int(user.id),
                    "rooms": subscribed_rooms,
                    "rejected_rooms": invalid_rooms,
                    "heartbeat_seconds": int(settings.stp_v2_ws_heartbeat_seconds),
                    "timestamp": _now_iso(),
                },
            )
        except (WebSocketDisconnect, RuntimeError):
            logger.debug("ws_v2_disconnected_during_hello")
            return

        reader = asyncio.create_task(_ws_reader_loop(websocket, send_lock, hub, subscriber))
        writer = asyncio.create_task(
            _ws_writer_loop(
                websocket,
                send_lock,
                subscriber,
                int(settings.stp_v2_ws_heartbeat_seconds),
            )
        )
        done, pending = await asyncio.wait(
            {reader, writer},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                logger.debug("ws_v2_connection_task_ended err=%s", exc)
    finally:
        hub.unregister_subscriber(subscriber)


@router.get("/api/v2/events/stream")
async def v2_events_sse_stream(
    request: Request,
    rooms: str = Query(
        default=ROOM_GLOBAL,
        description="逗号分隔的订阅房间列表（如 global,fleet:devices,plan_run:42）",
    ),
) -> StreamingResponse:
    """V2 代理兼容备选 SSE 增量事件流（与 ``/ws/v2/dashboard`` 共用 EventHub 与鉴权）。"""
    if not is_ws_v2_enabled():
        raise ServiceUnavailable(
            {
                "code": "V2_WS_DISABLED",
                "message": "V2 realtime WebSocket/SSE stream is disabled (set STP_V2_WS_ENABLED=1)",
            }
        )

    if not _origin_allowed(request.headers):
        logger.warning(
            "sse_v2_origin_rejected origin=%s",
            request.headers.get("origin"),
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Origin not allowed",
        )

    token = _extract_access_token(request.headers, request.cookies)
    user = await authenticate_realtime_token(token)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    settings = get_realtime_v2_settings()
    unique_rooms = list(dict.fromkeys(_parse_rooms_param(rooms)))
    if len(unique_rooms) > int(settings.stp_v2_ws_max_rooms_per_conn):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Room count exceeds limit ({settings.stp_v2_ws_max_rooms_per_conn})",
        )
    validated_rooms: list[str] = []
    for room in unique_rooms:
        try:
            validated_rooms.append(validate_room_name(room))
        except InvalidRoomError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    hub = get_event_hub()
    heartbeat_seconds = int(settings.stp_v2_ws_heartbeat_seconds)
    queue_size = settings.stp_v2_ws_send_queue_size
    max_rooms = settings.stp_v2_ws_max_rooms_per_conn

    async def _stream() -> AsyncIterator[str]:
        subscriber = hub.register_subscriber(
            queue_size=queue_size,
            max_rooms=max_rooms,
        )
        try:
            for room in validated_rooms:
                hub.subscribe(subscriber, room)
            hello = {
                "type": "HELLO",
                "protocol": "stp.sse.v2",
                "user_id": int(user.id),
                "rooms": validated_rooms,
                "heartbeat_seconds": heartbeat_seconds,
                "timestamp": _now_iso(),
            }
            yield f"event: HELLO\ndata: {json.dumps(hello, ensure_ascii=False, separators=(',', ':'))}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(
                        subscriber.queue.get(),
                        timeout=float(heartbeat_seconds),
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                if event is None:
                    break

                payload_str = json.dumps(
                    event.to_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                # 业务事件走默认 SSE message 事件（省略 event: 行），由 data JSON 内的 type
                # 字段统一分发，避免浏览器 EventSource 漏收任何新增或非白名单事件类型（R4a）。
                yield f"id: {event.seq}\ndata: {payload_str}\n\n"
        finally:
            hub.unregister_subscriber(subscriber)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
