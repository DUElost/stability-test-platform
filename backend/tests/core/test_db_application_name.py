"""#2632：PG 连接带 application_name —— 让 PG 日志能归因到「谁连的」。

背景：2026-09-16 起约 30 条「猜出来的 schema」的一次性 SQL 错误（含超级用户）事后只能
人读 `postgresql-*.log`，而日志只有 `user@db`，无法回答来源。控制面与测试各报一个名字后，
每条连接/慢查询都能对上是哪条链路。
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from backend.core.database import (
    db_application_name,
    get_async_engine_kwargs,
    get_sync_engine_kwargs,
    is_sqlite_url,
    normalize_async_database_url,
    normalize_sync_database_url,
)

_PG_URL = "postgresql+psycopg://u:p@127.0.0.1:5432/stp_test"
_PG_ASYNC_URL = "postgresql+asyncpg://u:p@127.0.0.1:5432/stp_test"


def test_sync_pg_kwargs_carry_application_name():
    args = get_sync_engine_kwargs(_PG_URL)["connect_args"]
    assert isinstance(args, dict) and args["application_name"]


def test_async_pg_kwargs_carry_application_name_via_server_settings():
    """asyncpg 的写法与 psycopg 不同：走 ``server_settings``（实测过的坑）。"""
    args = get_async_engine_kwargs(_PG_ASYNC_URL)["connect_args"]
    assert isinstance(args, dict)
    assert args["server_settings"]["application_name"]


def test_sqlite_kwargs_have_no_connect_args():
    assert "connect_args" not in get_sync_engine_kwargs("sqlite:///tmp/x.db")
    assert "connect_args" not in get_async_engine_kwargs("sqlite+aiosqlite:///tmp/x.db")


def test_name_distinguishes_tests_from_service(monkeypatch):
    monkeypatch.delenv("TESTING", raising=False)
    assert db_application_name() == "stability-backend"
    monkeypatch.setenv("TESTING", "1")
    assert db_application_name() == "stability-tests"


def test_live_connection_reports_the_name(db_session):
    """真连一次读回来——静态断言证明不了 PG 真的收到了。

    用**本模块的 kwargs** 建引擎连同一个（隔离的）库：`db_session` 的引擎由 fixture
    自建、不带这些 kwargs，拿它断言会把「kwargs 没到 PG」误判成"实现没写"。
    """
    # str(URL) 会把口令打码成 ***（重建引擎会认证失败）；本文件只在进程内用，不外泄
    url = db_session.get_bind().url.render_as_string(hide_password=False)
    if is_sqlite_url(url):
        pytest.skip("需要 PostgreSQL")
    engine = create_engine(url, **get_sync_engine_kwargs(url))
    try:
        with engine.connect() as conn:
            got = conn.execute(text("SHOW application_name")).scalar_one()
    finally:
        engine.dispose()
    assert got == db_application_name(), f"PG 侧看到的是 {got!r}"


# ── #4259：PG 会话级超时护栏真实 PG 实证（SHOW / lock_timeout 55P03 / idle-in-tx 25P03） ──


def _show_timeout_ms(raw: str) -> int:
    """把 PG SHOW 的超时显示值（如 '30s' / '300ms' / '0'）归一为毫秒整数。"""
    s = str(raw).strip().lower()
    if s.endswith("ms"):
        return int(float(s[:-2]))
    if s.endswith("min"):
        return int(float(s[:-3]) * 60_000)
    if s.endswith("s"):
        return int(float(s[:-1]) * 1000)
    if s.endswith("h"):
        return int(float(s[:-1]) * 3_600_000)
    if s.endswith("us"):
        return int(float(s[:-2]) / 1000)
    return int(s)


def _sqlstate_of(exc: BaseException) -> str | None:
    seen: set[int] = set()
    node: object | None = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        state = getattr(node, "sqlstate", None)
        if state:
            return state
        node = (
            getattr(node, "__cause__", None)
            or getattr(node, "__context__", None)
            or getattr(node, "orig", None)
        )
    return None


def _live_urls(db_session) -> tuple[str, str]:
    # str(URL) 会打码口令；测试进程内使用 render_as_string(hide_password=False)，不外泄
    raw = db_session.get_bind().url.render_as_string(hide_password=False)
    if is_sqlite_url(raw):
        pytest.skip("需要 PostgreSQL")
    return normalize_sync_database_url(raw), normalize_async_database_url(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "idle_env,lock_env,exp_idle_ms,exp_lock_ms",
    [
        (None, None, 30000, 5000),  # 默认 30000ms / 5000ms
        ("120000", "700", 120000, 700),  # env 覆盖
        ("0", "0", 0, 0),  # 0 显式禁用（下发 PG 0）
    ],
)
async def test_live_connections_report_configured_session_timeouts(
    db_session, monkeypatch, idle_env, lock_env, exp_idle_ms, exp_lock_ms
):
    """asyncpg(server_settings) 与 psycopg(libpq options) 都必须让 PG 真的 SHOW 出对应值。"""
    if idle_env is None:
        monkeypatch.delenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", raising=False)
    else:
        monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", idle_env)
    if lock_env is None:
        monkeypatch.delenv("STP_DB_LOCK_TIMEOUT_MS", raising=False)
    else:
        monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", lock_env)

    sync_url, async_url = _live_urls(db_session)
    sync_engine = create_engine(sync_url, **get_sync_engine_kwargs(sync_url))
    async_engine = create_async_engine(async_url, **get_async_engine_kwargs(async_url))
    try:
        with sync_engine.connect() as conn:
            assert _show_timeout_ms(
                conn.execute(text("SHOW idle_in_transaction_session_timeout")).scalar_one()
            ) == exp_idle_ms
            assert _show_timeout_ms(
                conn.execute(text("SHOW lock_timeout")).scalar_one()
            ) == exp_lock_ms

        async with async_engine.connect() as conn:
            assert _show_timeout_ms(
                (await conn.execute(text("SHOW idle_in_transaction_session_timeout"))).scalar_one()
            ) == exp_idle_ms
            assert _show_timeout_ms(
                (await conn.execute(text("SHOW lock_timeout"))).scalar_one()
            ) == exp_lock_ms
    finally:
        sync_engine.dispose()
        await async_engine.dispose()


def test_sync_lock_timeout_fails_fast_on_held_row_lock(db_session, monkeypatch):
    """独立连接持行锁时，本模块 sync kwargs 的连接须在 lock_timeout 内报 55P03。"""
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "30000")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "300")
    sync_url, _ = _live_urls(db_session)

    # db_session 走 conftest 自建引擎（不带会话超时），适合做稳定持锁方
    locked_id = db_session.execute(
        text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
    ).scalar_one()
    assert locked_id is not None

    engine = create_engine(sync_url, **get_sync_engine_kwargs(sync_url))
    try:
        started = time.monotonic()
        with pytest.raises(DBAPIError) as exc_info:
            with engine.connect() as conn:
                conn.execute(
                    text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
                ).all()
        elapsed = time.monotonic() - started
        assert _sqlstate_of(exc_info.value) == "55P03", exc_info.value
        assert elapsed < 3.0, f"lock_timeout=300ms 未快速失败，实耗 {elapsed:.2f}s"
    finally:
        db_session.rollback()
        engine.dispose()


@pytest.mark.asyncio
async def test_async_lock_timeout_fails_fast_on_held_row_lock(db_session, monkeypatch):
    """独立连接持行锁时，本模块 async kwargs 的连接须在 lock_timeout 内报 55P03。"""
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "30000")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "300")
    _, async_url = _live_urls(db_session)

    locked_id = db_session.execute(
        text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
    ).scalar_one()
    assert locked_id is not None

    engine = create_async_engine(async_url, **get_async_engine_kwargs(async_url))
    try:
        started = time.monotonic()
        with pytest.raises(DBAPIError) as exc_info:
            async with engine.connect() as conn:
                (await conn.execute(
                    text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
                )).all()
        elapsed = time.monotonic() - started
        assert _sqlstate_of(exc_info.value) == "55P03", exc_info.value
        assert elapsed < 3.0, f"lock_timeout=300ms 未快速失败，实耗 {elapsed:.2f}s"
    finally:
        db_session.rollback()
        await engine.dispose()


@pytest.mark.asyncio
async def test_idle_in_transaction_timeout_kills_open_transaction(db_session, monkeypatch):
    """idle_in_transaction_session_timeout 到期由 PG 主动掐断空闲事务。

    驱动差异（实测）：
    - psycopg / libpq 同步读 socket，下一次语句直接读到 FATAL 报文，抛 SQLSTATE 25P03；
    - asyncpg 后台 reader 在非查询等待态收到 FATAL 时无 ReadyForQuery 收尾，协议层直接关闭
      连接（asyncpg _handle_waiter_on_connection_lost），后续语句抛连接已关闭
      InterfaceError（或 08003）而非 25P03——故 async 侧同时用独立监控连接在
      pg_stat_activity 中实证「事务确为 idle in transaction → 到期后后端 PID 被 PG 移除
      且原连接不可再用」，与 sync 侧的 25P03 共同证明同一 PG 超时机制在两端生效。
    """
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "300")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "5000")
    sync_url, async_url = _live_urls(db_session)

    # 1) sync：客户端直接拿到 SQLSTATE 25P03
    sync_engine = create_engine(sync_url, **get_sync_engine_kwargs(sync_url))
    conn = sync_engine.connect()
    try:
        conn.execute(text("SELECT 1"))
        time.sleep(1.0)
        with pytest.raises(DBAPIError) as exc_info:
            conn.execute(text("SELECT 1"))
        assert _sqlstate_of(exc_info.value) == "25P03", exc_info.value
    finally:
        with contextlib.suppress(Exception):
            conn.close()
        sync_engine.dispose()

    # 2) async：同一 kwargs 下 PG 把 idle in transaction 的后端 PID 掐掉
    async_engine = create_async_engine(async_url, **get_async_engine_kwargs(async_url))
    monitor = create_engine(sync_url)
    aconn = await async_engine.connect()
    try:
        pid = (await aconn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        await aconn.execute(text("SELECT 1"))
        with monitor.connect() as m:
            state = m.execute(
                text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
            ).scalar_one_or_none()
        assert state == "idle in transaction", f"前提：掐断前须处于 idle in transaction，实得 {state!r}"

        await asyncio.sleep(1.0)
        with monitor.connect() as m:
            still_there = m.execute(
                text("SELECT 1 FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
            ).scalar_one_or_none()
        assert still_there is None, "PG 未在 idle_in_transaction_session_timeout 到期后终止后端进程"

        with pytest.raises(DBAPIError) as exc_info:
            await aconn.exec_driver_sql("SELECT 42")
        assert _sqlstate_of(exc_info.value) in (None, "08003", "25P03")
    finally:
        with contextlib.suppress(Exception):
            await aconn.invalidate()
        await async_engine.dispose()
        monitor.dispose()
