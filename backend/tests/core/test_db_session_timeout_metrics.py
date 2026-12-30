"""#4259 — PG 会话级超时护栏（55P03 lock_timeout / 25P03 idle_in_tx）可观测性回归。

钉住四件事：
1. 分类边界：55P03 + lock timeout → lock_timeout；55P03 + NOWAIT 的
   ``could not obtain lock`` 必须返回 None（不得误计）；25P03 → idle_in_tx；
   异常链与无 sqlstate 文案兜底；其他 SQLSTATE 不计数；
2. handle_error 接线：命中记 ``stability_db_session_timeout_total{engine,kind}``
   并写一条含 ``db_session_timeout_detected`` 与 kind 的 warning；40P01 死锁路径
   行为保持不变；观测自身异常不传播；
3. 真实 PG 端到端：本模块 kwargs 建立的 async/sync 连接触发真实 lock_timeout
   （55P03）与 sync idle_in_transaction_session_timeout（25P03），对应标签精确 +1；
4. 告警规则存在性：有指标无规则等于无人盯。
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from prometheus_client import REGISTRY
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from backend.core import database
from backend.core.database import (
    _attach_db_error_metrics,
    _classify_db_session_timeout,
    get_async_engine_kwargs,
    get_sync_engine_kwargs,
    normalize_async_database_url,
    normalize_sync_database_url,
)

_PG_ONLY = pytest.mark.skipif(
    os.getenv("DATABASE_URL", "").startswith("sqlite"),
    reason="真实会话超时需要 PostgreSQL",
)

_METRIC = "stability_db_session_timeout_total"
_ALERTS = (
    Path(__file__).resolve().parents[3]
    / "deploy" / "prometheus" / "alerts-stability-platform.yml"
)


class _FakePgError(Exception):
    """模拟 asyncpg / psycopg 异常：异常对象上带 ``sqlstate``。"""

    def __init__(self, sqlstate: str | None, message: str = "database error"):
        super().__init__(message)
        if sqlstate is not None:
            self.sqlstate = sqlstate


def _ctx(orig, statement: str = "SELECT 1") -> SimpleNamespace:
    return SimpleNamespace(original_exception=orig, statement=statement)


def _counter(engine_label: str, kind: str) -> float:
    return REGISTRY.get_sample_value(
        _METRIC, {"engine": engine_label, "kind": kind}
    ) or 0.0


def _deadlock_counter(engine_label: str) -> float:
    return REGISTRY.get_sample_value(
        "stability_db_deadlock_total", {"engine": engine_label}
    ) or 0.0


@pytest.fixture()
def handler():
    """一次性引擎上挂回调，拿到可直接驱动的入口（证明注册 + 驱动）。"""
    engine = create_engine("sqlite://")
    fn = _attach_db_error_metrics(engine, "unittest-timeout")
    assert event.contains(engine, "handle_error", fn), "handle_error 监听器未注册"
    yield fn
    engine.dispose()


# ── 分类边界 ────────────────────────────────────────────────────────────────


def test_classify_lock_timeout_55p03():
    assert (
        _classify_db_session_timeout(
            _FakePgError("55P03", "canceling statement due to lock timeout")
        )
        == "lock_timeout"
    )


def test_classify_nowait_55p03_is_not_timeout():
    """55P03 还包含 FOR UPDATE NOWAIT 的 could not obtain lock —— 不得误计。"""
    assert (
        _classify_db_session_timeout(
            _FakePgError(
                "55P03",
                'could not obtain lock on row in relation "specialty"',
            )
        )
        is None
    )


def test_classify_idle_in_tx_25p03():
    assert (
        _classify_db_session_timeout(
            _FakePgError(
                "25P03",
                "terminating connection due to idle-in-transaction timeout",
            )
        )
        == "idle_in_tx"
    )


def test_classify_wrapped_in_cause_and_context_chain():
    inner_idle = _FakePgError(
        "25P03", "terminating connection due to idle-in-transaction timeout"
    )
    outer_idle = RuntimeError("wrapped")
    outer_idle.__cause__ = inner_idle
    assert _classify_db_session_timeout(outer_idle) == "idle_in_tx"

    inner_lock = _FakePgError("55P03", "canceling statement due to lock timeout")
    outer_lock = RuntimeError("wrapped")
    outer_lock.__context__ = inner_lock
    assert _classify_db_session_timeout(outer_lock) == "lock_timeout"

    inner_nowait = _FakePgError("55P03", "could not obtain lock on row")
    outer_nowait = RuntimeError("wrapped")
    outer_nowait.__cause__ = inner_nowait
    assert _classify_db_session_timeout(outer_nowait) is None


def test_classify_message_fallback_without_sqlstate():
    class _NoState(Exception):
        pass

    assert (
        _classify_db_session_timeout(
            _NoState("ERROR: canceling statement due to lock timeout")
        )
        == "lock_timeout"
    )
    assert (
        _classify_db_session_timeout(
            _NoState("FATAL: terminating connection due to idle-in-transaction timeout")
        )
        == "idle_in_tx"
    )
    assert (
        _classify_db_session_timeout(_NoState("could not obtain lock on row"))
        is None
    )


@pytest.mark.parametrize(
    "sqlstate,message",
    [
        ("40P01", "deadlock detected"),
        ("57014", "canceling statement due to user request"),
        ("40001", "could not serialize access"),
        ("23505", "duplicate key value violates unique constraint"),
    ],
)
def test_classify_other_sqlstate_not_counted(sqlstate, message):
    assert _classify_db_session_timeout(_FakePgError(sqlstate, message)) is None


def test_classify_none_orig_is_none():
    assert _classify_db_session_timeout(None) is None


# ── handle_error 回调与指标 ─────────────────────────────────────────────────


def test_wiring_on_real_engines():
    assert "sync" in database._db_error_handlers
    if not database._use_missing_async_runtime:
        assert "async" in database._db_error_handlers


def test_handler_increments_both_kinds(handler):
    before_lock = _counter("unittest-timeout", "lock_timeout")
    before_idle = _counter("unittest-timeout", "idle_in_tx")

    handler(_ctx(_FakePgError("55P03", "canceling statement due to lock timeout")))
    assert _counter("unittest-timeout", "lock_timeout") == before_lock + 1
    assert _counter("unittest-timeout", "idle_in_tx") == before_idle

    handler(
        _ctx(
            _FakePgError(
                "25P03", "terminating connection due to idle-in-transaction timeout"
            )
        )
    )
    assert _counter("unittest-timeout", "idle_in_tx") == before_idle + 1


def test_handler_does_not_count_nowait_55p03(handler):
    before = _counter("unittest-timeout", "lock_timeout")
    handler(
        _ctx(
            _FakePgError(
                "55P03", 'could not obtain lock on row in relation "specialty"'
            )
        )
    )
    assert _counter("unittest-timeout", "lock_timeout") == before


def test_handler_keeps_deadlock_path_unchanged(handler):
    before_deadlock = _deadlock_counter("unittest-timeout")
    before_timeout = _counter("unittest-timeout", "lock_timeout")
    handler(_ctx(_FakePgError("40P01", "deadlock detected")))
    assert _deadlock_counter("unittest-timeout") == before_deadlock + 1
    assert _counter("unittest-timeout", "lock_timeout") == before_timeout


def test_handler_logs_warning_with_kind_and_statement(handler, caplog):
    with caplog.at_level(logging.WARNING, logger="backend.core.database"):
        handler(
            _ctx(
                _FakePgError("55P03", "canceling statement due to lock timeout"),
                statement="UPDATE host SET extra = '{}' WHERE id = 'h1'",
            )
        )
    messages = [rec.getMessage() for rec in caplog.records]
    assert any(
        "db_session_timeout_detected" in m and "kind=lock_timeout" in m
        for m in messages
    ), messages
    assert any("UPDATE host" in m for m in messages), messages


def test_handler_metrics_failure_does_not_propagate(handler, monkeypatch):
    """观测不得改变错误传播：计数器后端异常必须被吞成 debug。"""

    def _boom(_label, _kind):
        raise RuntimeError("metrics backend down")

    monkeypatch.setattr("backend.core.metrics.record_db_session_timeout", _boom)
    handler(_ctx(_FakePgError("55P03", "canceling statement due to lock timeout")))


def test_record_helper_rejects_unknown_kind():
    from backend.core import metrics

    before_idle = _counter("unittest-kind", "idle_in_tx")
    metrics.record_db_session_timeout("unittest-kind", "bogus_kind")
    assert _counter("unittest-kind", "bogus_kind") == 0.0
    metrics.record_db_session_timeout("unittest-kind", "idle_in_tx")
    assert _counter("unittest-kind", "idle_in_tx") == before_idle + 1


def test_alert_rule_exists_for_session_timeout_metric():
    data = yaml.safe_load(_ALERTS.read_text(encoding="utf-8"))
    exprs = [
        (rule["alert"], rule["expr"])
        for group in data.get("groups", [])
        for rule in group.get("rules", [])
        if "alert" in rule
    ]
    matching = [name for name, expr in exprs if _METRIC in expr]
    assert "StabilityDbSessionTimeoutDetected" in matching, matching


# ── 真实 PG 端到端：触发器实际发生并计入对应标签 ─────────────────────────────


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
    raw = db_session.get_bind().url.render_as_string(hide_password=False)
    if raw.startswith("sqlite"):
        pytest.skip("需要 PostgreSQL")
    return normalize_sync_database_url(raw), normalize_async_database_url(raw)


@_PG_ONLY
def test_real_sync_lock_timeout_increments_counter(db_session, monkeypatch):
    """真实 sync lock_timeout（55P03）经 handle_error 计入 engine=sync, kind=lock_timeout。"""
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "30000")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "300")
    sync_url, _ = _live_urls(db_session)

    locked_id = db_session.execute(
        text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
    ).scalar_one()
    assert locked_id is not None

    engine = create_engine(sync_url, **get_sync_engine_kwargs(sync_url))
    previous = database._db_error_handlers.get("sync")
    _attach_db_error_metrics(engine, "sync")
    before = _counter("sync", "lock_timeout")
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
        assert _counter("sync", "lock_timeout") == before + 1, (
            "真实 sync lock_timeout 未计入 "
            "stability_db_session_timeout_total{engine=\"sync\",kind=\"lock_timeout\"}"
        )
    finally:
        db_session.rollback()
        if previous is not None:
            database._db_error_handlers["sync"] = previous
        engine.dispose()


@_PG_ONLY
@pytest.mark.asyncio
async def test_real_async_lock_timeout_increments_counter(db_session, monkeypatch):
    """真实 async lock_timeout（55P03）经 handle_error 计入 engine=async, kind=lock_timeout。"""
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "30000")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "300")
    _, async_url = _live_urls(db_session)

    locked_id = db_session.execute(
        text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
    ).scalar_one()
    assert locked_id is not None

    engine = create_async_engine(async_url, **get_async_engine_kwargs(async_url))
    previous = database._db_error_handlers.get("async")
    _attach_db_error_metrics(engine.sync_engine, "async")
    before = _counter("async", "lock_timeout")
    try:
        started = time.monotonic()
        with pytest.raises(DBAPIError) as exc_info:
            async with engine.connect() as conn:
                (
                    await conn.execute(
                        text("SELECT id FROM specialty WHERE key = 'ops' FOR UPDATE")
                    )
                ).all()
        elapsed = time.monotonic() - started
        assert _sqlstate_of(exc_info.value) == "55P03", exc_info.value
        assert elapsed < 3.0, f"lock_timeout=300ms 未快速失败，实耗 {elapsed:.2f}s"
        assert _counter("async", "lock_timeout") == before + 1, (
            "真实 async lock_timeout 未计入 "
            "stability_db_session_timeout_total{engine=\"async\",kind=\"lock_timeout\"}"
        )
    finally:
        db_session.rollback()
        if previous is not None:
            database._db_error_handlers["async"] = previous
        await engine.dispose()


@_PG_ONLY
def test_real_sync_idle_in_tx_increments_counter(db_session, monkeypatch):
    """真实 sync idle_in_transaction_session_timeout（25P03）计入 kind=idle_in_tx。"""
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "300")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "5000")
    sync_url, _ = _live_urls(db_session)

    engine = create_engine(sync_url, **get_sync_engine_kwargs(sync_url))
    previous = database._db_error_handlers.get("sync")
    _attach_db_error_metrics(engine, "sync")
    before = _counter("sync", "idle_in_tx")
    conn = engine.connect()
    try:
        conn.execute(text("SELECT 1"))
        time.sleep(1.0)
        with pytest.raises(DBAPIError) as exc_info:
            conn.execute(text("SELECT 1"))
        assert _sqlstate_of(exc_info.value) == "25P03", exc_info.value
        assert _counter("sync", "idle_in_tx") == before + 1, (
            "真实 sync idle_in_transaction_session_timeout 未计入 "
            "stability_db_session_timeout_total{engine=\"sync\",kind=\"idle_in_tx\"}"
        )
    finally:
        with contextlib.suppress(Exception):
            conn.close()
        if previous is not None:
            database._db_error_handlers["sync"] = previous
        engine.dispose()
