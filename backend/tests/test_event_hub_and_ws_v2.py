"""V2 NATS EventHub + FastAPI 原生 WebSocket/SSE 增量推流测试（ADR-0078 D2）。

覆盖面：
1. EventHub 纯异步单元测试：房间白名单、NATS 主题编码（含 Wi-Fi ADB 冒号/点号）、
   房间上限、drop-oldest 慢消费背压、断开零泄漏清理、双实例 NATS 广播与异常本地降级；
2. 真实隔离 PG 16 异步鉴权 + FastAPI ``WS /ws/v2/dashboard`` 与 ``GET /api/v2/events/stream``：
   开关默认关闭、Origin 白名单 / ``Origin: null`` 拒绝、无匿名/静态 ``WS_TOKEN``/query token 旁路、
   refresh token 拒收、停用账户与 ``token_version`` bump 立即失效、合法 HttpOnly Cookie 与
   Bearer 握手/动态订阅/增量推流/SSE 流与退出清理、``socketio.ASGIApp`` 共存不变量；
3. 可选真实 NATS（``STP_TEST_NATS_URL``）双实例 EventHub 跨进程扇出实测。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import socket
from typing import Any, Awaitable, Callable
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from starlette.websockets import WebSocketDisconnect
import uvicorn

import backend.api.routes.ws_v2 as ws_v2_mod
from backend.core.database import normalize_async_database_url
from backend.core.nats_bus import NatsBus, reset_nats_bus_for_tests
from backend.core.security import (
    ACCESS_COOKIE_NAME,
    create_access_token,
    create_refresh_token,
    get_password_hash,
)
from backend.core.settings.v2_infra import (
    NatsSettings,
    RealtimeV2Settings,
    get_realtime_v2_settings,
    reset_v2_infra_settings_cache,
)
from backend.main import app as asgi_app, fastapi_app
from backend.models.user import User
from backend.realtime.event_hub import (
    EventHub,
    InvalidRoomError,
    ROOM_FLEET_DEVICES,
    ROOM_GLOBAL,
    RoomLimitExceededError,
    UiEvent,
    get_event_hub,
    is_ws_v2_enabled,
    publish_ui_event,
    reset_event_hub_for_tests,
    room_to_nats_subject,
    validate_room_name,
)


@dataclass
class _FakeNatsMsg:
    subject: str
    data: bytes


class _FakeNatsSub:
    def __init__(self, broker: "_InMemoryNatsBroker", prefix: str, cb: Callable[[Any], Awaitable[None]]) -> None:
        self._broker = broker
        self._prefix = prefix
        self._cb = cb

    async def unsubscribe(self) -> None:
        self._broker.unsubscribe(self._prefix, self._cb)


class _InMemoryNatsBroker:
    """模拟多实例控制面共享的 NATS Core 广播总线。"""

    def __init__(self) -> None:
        self.subs: list[tuple[str, Callable[[Any], Awaitable[None]]]] = []
        self.fail_publish = False

    def make_bus(self) -> "_FakeNatsBus":
        return _FakeNatsBus(self)

    def subscribe(self, pattern: str, cb: Callable[[Any], Awaitable[None]]) -> _FakeNatsSub:
        prefix = pattern[:-1] if pattern.endswith(">") else pattern
        self.subs.append((prefix, cb))
        return _FakeNatsSub(self, prefix, cb)

    def unsubscribe(self, prefix: str, cb: Callable[[Any], Awaitable[None]]) -> None:
        self.subs = [(p, c) for (p, c) in self.subs if not (p == prefix and c == cb)]

    async def publish(self, subject: str, payload: bytes) -> None:
        if self.fail_publish:
            raise RuntimeError("simulated nats publish failure")
        msg = _FakeNatsMsg(subject=subject, data=payload)
        for prefix, cb in list(self.subs):
            if subject.startswith(prefix):
                await cb(msg)


class _FakeNatsBus:
    def __init__(self, broker: _InMemoryNatsBroker) -> None:
        self._broker = broker
        self.is_connected = True

    async def subscribe_core(
        self,
        subject: str,
        *,
        cb: Callable[[Any], Awaitable[None]],
        queue: str = "",
    ) -> _FakeNatsSub:
        assert queue == ""
        return self._broker.subscribe(subject, cb)

    async def publish_core(self, subject: str, payload: bytes) -> None:
        await self._broker.publish(subject, payload)


@pytest.fixture(autouse=True)
def _reset_v2_ws_state():
    reset_v2_infra_settings_cache()
    reset_event_hub_for_tests()
    reset_nats_bus_for_tests()
    yield
    reset_v2_infra_settings_cache()
    reset_event_hub_for_tests()
    reset_nats_bus_for_tests()


def _issue_access_token_for_user(user: User, *, ver: int | None = None) -> str:
    return create_access_token(
        data={
            "sub": str(user.id),
            "username": user.username,
            "role": user.role,
            "ver": user.token_version if ver is None else ver,
        }
    )


def _create_pg_user(
    db_session,
    *,
    username: str | None = None,
    is_active: str = "Y",
    token_version: int = 1,
) -> User:
    user = User(
        username=username or f"ws_v2_user_{uuid.uuid4().hex[:8]}",
        hashed_password=get_password_hash("StrongPass!123"),
        role="admin",
        is_active=is_active,
        token_version=token_version,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


# ── 1. EventHub 纯单元测试 ───────────────────────────────────────────────────


def test_realtime_v2_settings_default_disabled(monkeypatch):
    monkeypatch.delenv("STP_V2_WS_ENABLED", raising=False)
    reset_v2_infra_settings_cache()
    cfg = get_realtime_v2_settings()
    assert cfg.stp_v2_ws_enabled is False
    assert is_ws_v2_enabled() is False


def test_room_validation_and_nats_subject_encoding():
    assert validate_room_name("global") == "global"
    assert validate_room_name("fleet:devices") == "fleet:devices"
    assert validate_room_name("plan_run:42") == "plan_run:42"
    assert validate_room_name("job:99") == "job:99"
    assert validate_room_name("host:lab-host.01") == "host:lab-host.01"
    assert validate_room_name("device:198.51.100.10:5555") == "device:198.51.100.10:5555"
    assert validate_room_name("console:run_abc-1") == "console:run_abc-1"

    assert room_to_nats_subject("global") == "stp.ui.global"
    assert room_to_nats_subject("plan_run:42") == "stp.ui.plan_run.42"
    wifi_subj = room_to_nats_subject("device:198.51.100.10:5555")
    assert wifi_subj.startswith("stp.ui.device.")
    assert wifi_subj.count(".") == 3  # stp.ui.device.<单段无损编码>，无多余分隔符

    for bad in ("", "*", "stp.ui.>", "plan_run:0", "plan_run:abc", "unknown:1", "host:bad space", "a" * 129):
        with pytest.raises(InvalidRoomError):
            validate_room_name(bad)


@pytest.mark.asyncio
async def test_event_hub_local_fanout_limits_backpressure_and_cleanup():
    hub = EventHub(send_queue_size=2, max_rooms_per_conn=2)
    sub_a = hub.register_subscriber()
    sub_b = hub.register_subscriber()

    assert hub.subscribe(sub_a, ROOM_GLOBAL) == ROOM_GLOBAL
    assert hub.subscribe(sub_a, "plan_run:10") == "plan_run:10"
    # 幂等重复订阅不占额度
    assert hub.subscribe(sub_a, "plan_run:10") == "plan_run:10"
    with pytest.raises(RoomLimitExceededError):
        hub.subscribe(sub_a, "plan_run:11")

    hub.subscribe(sub_b, "plan_run:10")

    # 慢消费者 drop-oldest 背压：queue size=2，连发 3 条，丢弃最旧第 1 条，保留 2 & 3
    await hub.publish("plan_run:10", "JOB_STATUS", {"job_id": 1, "status": "RUNNING"})
    await hub.publish("plan_run:10", "JOB_STATUS", {"job_id": 2, "status": "RUNNING"})
    await hub.publish("plan_run:10", "JOB_STATUS", {"job_id": 3, "status": "COMPLETED"})

    assert sub_a.dropped_count == 1
    first = sub_a.queue.get_nowait()
    second = sub_a.queue.get_nowait()
    assert isinstance(first, UiEvent) and first.payload["job_id"] == 2
    assert isinstance(second, UiEvent) and second.payload["job_id"] == 3

    # 退订与注销后无房间与订阅者残留
    assert hub.unsubscribe(sub_a, "plan_run:10") is True
    assert hub.unsubscribe(sub_a, "plan_run:10") is False
    hub.unregister_subscriber(sub_a)
    hub.unregister_subscriber(sub_b)
    assert hub.subscriber_count == 0
    assert hub.active_room_count == 0


@pytest.mark.asyncio
async def test_event_hub_multi_instance_nats_fanout_and_local_fallback():
    broker = _InMemoryNatsBroker()
    hub_a = EventHub(subject_prefix="stp.ui.sim")
    hub_b = EventHub(subject_prefix="stp.ui.sim")
    await hub_a.start(bus=broker.make_bus())  # type: ignore[arg-type]
    await hub_b.start(bus=broker.make_bus())  # type: ignore[arg-type]

    sub_a = hub_a.register_subscriber()
    sub_b = hub_b.register_subscriber()
    sub_other = hub_b.register_subscriber()
    hub_a.subscribe(sub_a, "plan_run:77")
    hub_b.subscribe(sub_b, "plan_run:77")
    hub_b.subscribe(sub_other, "plan_run:88")

    # Hub A 发布 → NATS 广播到 A 与 B 各 1 次（无重复投递），不泄露给无关房间
    await hub_a.publish("plan_run:77", "PLAN_RUN_STATUS", {"run_id": 77, "status": "RUNNING"})

    ev_a = await asyncio.wait_for(sub_a.queue.get(), timeout=1.0)
    ev_b = await asyncio.wait_for(sub_b.queue.get(), timeout=1.0)
    assert ev_a is not None and ev_a.payload == {"run_id": 77, "status": "RUNNING"}
    assert ev_b is not None and ev_b.payload == {"run_id": 77, "status": "RUNNING"}
    assert sub_a.queue.empty()
    assert sub_b.queue.empty()
    assert sub_other.queue.empty()

    # NATS 瞬时发布失败时自动降级本地投递
    broker.fail_publish = True
    await hub_a.publish("plan_run:77", "PLAN_RUN_STATUS", {"run_id": 77, "status": "SUCCESS"})
    ev_fallback = await asyncio.wait_for(sub_a.queue.get(), timeout=1.0)
    assert ev_fallback is not None and ev_fallback.payload["status"] == "SUCCESS"

    await hub_a.stop()
    await hub_b.stop()


# ── 2. 真实隔离 PG 16 + FastAPI WS / SSE 端到端测试 ────────────────────────────


def test_asgi_coexistence_and_disabled_gate(monkeypatch):
    # 硬不变量：socketio.ASGIApp 包装层与原生 FastAPI 并存
    assert asgi_app.__class__.__name__ == "ASGIApp"
    assert getattr(asgi_app, "other_asgi_app", None) is fastapi_app

    monkeypatch.delenv("STP_V2_WS_ENABLED", raising=False)
    reset_v2_infra_settings_cache()
    client = TestClient(fastapi_app)

    # SSE 返回 503 V2_WS_DISABLED
    sse_resp = client.get("/api/v2/events/stream")
    assert sse_resp.status_code == 503
    assert sse_resp.json()["detail"]["code"] == "V2_WS_DISABLED"

    # WS 在 accept 前被拒绝
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/v2/dashboard"):
            pass

    # /health 暴露 v2_ws_enabled=False
    health = client.get("/health")
    if health.status_code == 200:
        assert health.json()["data"]["v2_ws_enabled"] is False


def test_ws_v2_security_origin_and_real_pg_async_auth(db_session, monkeypatch):
    """验证 Origin 白名单、无静态/query 旁路，以及真实 PG 16 异步鉴权闭环。"""
    monkeypatch.setenv("STP_V2_WS_ENABLED", "1")
    monkeypatch.setenv("WS_TOKEN", "custom-legacy-static-secret")
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    reset_v2_infra_settings_cache()

    async_url = normalize_async_database_url(os.environ["DATABASE_URL"])
    test_async_engine = create_async_engine(async_url, poolclass=NullPool)
    test_session_maker = async_sessionmaker(
        bind=test_async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    monkeypatch.setattr(ws_v2_mod, "AsyncSessionLocal", test_session_maker)

    active_user = _create_pg_user(db_session, is_active="Y", token_version=3)
    inactive_user = _create_pg_user(db_session, is_active="N", token_version=1)

    valid_access = _issue_access_token_for_user(active_user)
    stale_ver_access = _issue_access_token_for_user(active_user, ver=2)
    inactive_access = _issue_access_token_for_user(inactive_user)
    refresh_tok = create_refresh_token(
        data={"sub": str(active_user.id), "username": active_user.username, "ver": active_user.token_version}
    )

    try:
        client = TestClient(fastapi_app)

        # 1) 匿名连接：即使 TESTING=1 也必须拒绝
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ws/v2/dashboard",
                headers={"Origin": "http://localhost:5173"},
            ):
                pass

        # 2) 静态 WS_TOKEN 旁路与 ?token= query 均拒绝
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                f"/ws/v2/dashboard?token={valid_access}",
                headers={"Origin": "http://localhost:5173"},
            ):
                pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ws/v2/dashboard",
                headers={
                    "Origin": "http://localhost:5173",
                    "Authorization": "Bearer custom-legacy-static-secret",
                },
            ):
                pass

        # 3) 外来 Origin 与 Origin: null 即使携带合法 Cookie 也必须在握手前拒绝（#904）
        for bad_origin in ("https://evil.example", "null"):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    "/ws/v2/dashboard",
                    headers={"Origin": bad_origin},
                    cookies={ACCESS_COOKIE_NAME: valid_access},
                ):
                    pass

        # 4) refresh token / 停用用户 / 旧 token_version 均被异步校验面拒绝
        for rejected_token in (refresh_tok, inactive_access, stale_ver_access):
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    "/ws/v2/dashboard",
                    headers={"Origin": "http://localhost:5173"},
                    cookies={ACCESS_COOKIE_NAME: rejected_token},
                ):
                    pass

        # 5) 合法 HttpOnly Cookie + 白名单 Origin → 握手成功并完整收发帧
        with client.websocket_connect(
            "/ws/v2/dashboard",
            headers={"Origin": "http://localhost:5173"},
            cookies={ACCESS_COOKIE_NAME: valid_access},
        ) as ws:
            hello = ws.receive_json()
            assert hello["type"] == "HELLO"
            assert hello["protocol"] == "stp.ws.v2"
            assert hello["user_id"] == active_user.id
            assert hello["rooms"] == [ROOM_GLOBAL]

            # ping → PONG
            ws.send_json({"action": "ping", "ts": 12345})
            pong = ws.receive_json()
            assert pong["type"] == "PONG"
            assert pong["ts"] == 12345

            # 非法房间拒绝
            ws.send_json({"action": "subscribe", "room": "plan_run:0"})
            err = ws.receive_json()
            assert err["type"] == "ERROR"
            assert err["code"] == "INVALID_ROOM"

            # 合法订阅 plan_run:42 + 推送增量事件
            ws.send_json({"action": "subscribe", "room": "plan_run:42"})
            sub_ack = ws.receive_json()
            assert sub_ack["type"] == "SUBSCRIBED"
            assert sub_ack["room"] == "plan_run:42"
            assert sub_ack["ok"] is True

            # 通过 EventHub 推送到无关房间与已订阅房间
            asyncio.run(publish_ui_event("plan_run:99", "PLAN_RUN_STATUS", {"run_id": 99, "status": "FAILED"}))
            asyncio.run(publish_ui_event("plan_run:42", "PLAN_RUN_STATUS", {"run_id": 42, "status": "RUNNING"}))
            pushed = ws.receive_json()
            assert pushed["type"] == "PLAN_RUN_STATUS"
            assert pushed["room"] == "plan_run:42"
            assert pushed["payload"] == {"run_id": 42, "status": "RUNNING"}
            assert isinstance(pushed["seq"], int)

            # 退订
            ws.send_json({"action": "unsubscribe", "room": "plan_run:42"})
            unsub_ack = ws.receive_json()
            assert unsub_ack["type"] == "UNSUBSCRIBED"
            assert unsub_ack["ok"] is True

        # 断开后 EventHub 清理无泄漏
        assert get_event_hub().subscriber_count == 0
        assert get_event_hub().active_room_count == 0
    finally:
        asyncio.run(test_async_engine.dispose())


@pytest.mark.asyncio
async def test_sse_v2_security_and_incremental_stream(db_session, monkeypatch):
    """验证代理兼容 SSE 端点鉴权、Origin 校验、房间校验与事件流输出。"""
    monkeypatch.setenv("STP_V2_WS_ENABLED", "1")
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173")
    reset_v2_infra_settings_cache()

    async_url = normalize_async_database_url(os.environ["DATABASE_URL"])
    test_async_engine = create_async_engine(async_url, poolclass=NullPool)
    test_session_maker = async_sessionmaker(
        bind=test_async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    monkeypatch.setattr(ws_v2_mod, "AsyncSessionLocal", test_session_maker)

    active_user = _create_pg_user(db_session, is_active="Y", token_version=1)
    valid_access = _issue_access_token_for_user(active_user)

    # 真实环回 TCP 端口启动轻量 uvicorn：验证真流式 SSE 分片、即时推送与 TCP 断开即回收
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]

    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.02)
        assert server.started

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            trust_env=False,
            timeout=5.0,
        ) as client:
            # 未认证 → 401
            r_unauth = await client.get("/api/v2/events/stream")
            assert r_unauth.status_code == 401

            # 外来 Origin → 403
            r_origin = await client.get(
                "/api/v2/events/stream",
                headers={
                    "Origin": "https://evil.example",
                    "Authorization": f"Bearer {valid_access}",
                },
            )
            assert r_origin.status_code == 403

            # 非法房间 → 400
            r_bad_room = await client.get(
                "/api/v2/events/stream?rooms=invalid:room",
                headers={"Authorization": f"Bearer {valid_access}"},
            )
            assert r_bad_room.status_code == 400

            # 合法 Bearer + 多房间真实流式消费
            async with client.stream(
                "GET",
                f"/api/v2/events/stream?rooms={ROOM_GLOBAL},{ROOM_FLEET_DEVICES}",
                headers={"Authorization": f"Bearer {valid_access}"},
            ) as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                lines_iter = resp.aiter_lines()

                # 读取 HELLO 帧
                hello_event = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                hello_data = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                _blank = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                assert hello_event == "event: HELLO"
                assert '"protocol":"stp.sse.v2"' in hello_data
                assert ROOM_FLEET_DEVICES in hello_data

                # 推送一条 DEVICE_UPDATE 增量事件并即时到达（R4a：走默认 SSE message 事件，省略 event: 行）
                await publish_ui_event(
                    ROOM_FLEET_DEVICES,
                    "DEVICE_UPDATE",
                    {"serial": "SN-TEST-01", "battery_level": 88, "temperature": 31.5},
                )
                ev_id = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                ev_data = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                _ev_blank = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                assert ev_id.startswith("id: ")
                assert ev_data.startswith("data: ")
                assert '"type":"DEVICE_UPDATE"' in ev_data
                assert '"serial":"SN-TEST-01"' in ev_data
                assert '"battery_level":88' in ev_data

                # R4a：非 SOCKET_MESSAGE_TYPES 业务事件（如 console_log / STAGE_PROGRESS）同样走默认 message
                await publish_ui_event(
                    ROOM_GLOBAL,
                    "STAGE_PROGRESS",
                    {"stage": "LOOP", "percent": 65},
                )
                ev2_id = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                ev2_data = await asyncio.wait_for(lines_iter.__anext__(), timeout=2.0)
                assert ev2_id.startswith("id: ")
                assert '"type":"STAGE_PROGRESS"' in ev2_data
                assert '"percent":65' in ev2_data

        # TCP 流关闭后 EventHub 即刻释放订阅句柄
        for _ in range(30):
            if get_event_hub().subscriber_count == 0:
                break
            await asyncio.sleep(0.05)
        assert get_event_hub().subscriber_count == 0
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(server_task, timeout=3.0)
        except asyncio.TimeoutError:
            server_task.cancel()
        sock.close()
        await test_async_engine.dispose()


@pytest.mark.asyncio
async def test_ws_hello_disconnect_and_sse_uniterated_do_not_leak_subscribers(monkeypatch):
    """R1 & N2 回归：WS 发送 HELLO 断开与 SSE 响应未迭代中止均零订阅泄漏，且 SSE 房间去重先于上限。"""
    monkeypatch.setenv("STP_V2_WS_ENABLED", "1")
    monkeypatch.setenv("STP_V2_WS_MAX_ROOMS_PER_CONN", "2")
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173")
    reset_v2_infra_settings_cache()

    class _FakeUser:
        id = 7

    async def _fake_auth(_token):
        return _FakeUser()

    monkeypatch.setattr(ws_v2_mod, "authenticate_realtime_token", _fake_auth)

    # R1a：WS accept 后在发送 HELLO 时立即断开 → 不得泄漏 EventHub 订阅者与房间
    class _DisconnectingOnHelloWS:
        headers = {"origin": "http://localhost:5173", "authorization": "Bearer ok"}
        cookies: dict[str, str] = {}
        query_params = {"rooms": "plan_run:42"}

        async def accept(self) -> None:
            return None

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return None

        async def send_json(self, _data: dict) -> None:
            raise WebSocketDisconnect(code=1006)

    await ws_v2_mod.v2_dashboard_websocket(_DisconnectingOnHelloWS())  # type: ignore[arg-type]
    assert get_event_hub().subscriber_count == 0
    assert get_event_hub().active_room_count == 0

    # R1b + N2：SSE 重复房间先去重再判上限（3 个含重复 → 2 个唯一 <= 2 放行），
    # 且返回的 StreamingResponse 未迭代直接丢弃时 EventHub 零订阅者/零房间泄漏
    class _DummyRequest:
        headers = {"origin": "http://localhost:5173", "authorization": "Bearer ok"}
        cookies: dict[str, str] = {}

        async def is_disconnected(self) -> bool:
            return False

    resp = await ws_v2_mod.v2_events_sse_stream(
        _DummyRequest(),  # type: ignore[arg-type]
        rooms="global,global,fleet:devices",
    )
    assert resp.media_type == "text/event-stream"
    assert get_event_hub().subscriber_count == 0
    assert get_event_hub().active_room_count == 0


# ── 3. 可选真实 NATS（8.31 预演场）双实例跨连接扇出实测 ───────────────────────


@pytest.mark.asyncio
async def test_event_hub_live_nats_two_instance_fanout():
    nats_url = os.getenv("STP_TEST_NATS_URL", "").strip()
    if not nats_url:
        pytest.skip("STP_TEST_NATS_URL not set — skipping live NATS EventHub fanout test")

    prefix = f"stp.ui.t{uuid.uuid4().hex[:8]}"
    nats_cfg = NatsSettings(
        stp_v2_nats_enabled=True,
        stp_v2_nats_url=nats_url,
    )
    bus_a = NatsBus(settings=nats_cfg)
    bus_b = NatsBus(settings=nats_cfg)
    hub_a = EventHub(
        settings=RealtimeV2Settings(stp_v2_ws_enabled=True, stp_v2_ws_subject_prefix=prefix),
    )
    hub_b = EventHub(
        settings=RealtimeV2Settings(stp_v2_ws_enabled=True, stp_v2_ws_subject_prefix=prefix),
    )
    try:
        await bus_a.connect(ensure_topology=False)
        await bus_b.connect(ensure_topology=False)
        await hub_a.start(bus=bus_a)
        await hub_b.start(bus=bus_b)
        await bus_a.client.flush()
        await bus_b.client.flush()

        sub_a = hub_a.register_subscriber()
        sub_b = hub_b.register_subscriber()
        sub_unrelated = hub_b.register_subscriber()
        hub_a.subscribe(sub_a, "plan_run:512")
        hub_b.subscribe(sub_b, "plan_run:512")
        hub_b.subscribe(sub_unrelated, "plan_run:513")

        await hub_a.publish(
            "plan_run:512",
            "PLAN_RUN_STATUS",
            {"run_id": 512, "status": "RUNNING", "phase": "LOOP"},
        )
        await bus_a.client.flush()

        ev_a = await asyncio.wait_for(sub_a.queue.get(), timeout=3.0)
        ev_b = await asyncio.wait_for(sub_b.queue.get(), timeout=3.0)
        assert ev_a is not None and ev_a.payload["phase"] == "LOOP"
        assert ev_b is not None and ev_b.payload["phase"] == "LOOP"
        await asyncio.sleep(0.1)
        assert sub_a.queue.empty()
        assert sub_b.queue.empty()
        assert sub_unrelated.queue.empty()
    finally:
        await hub_a.stop()
        await hub_b.stop()
        await bus_a.close()
        await bus_b.close()
