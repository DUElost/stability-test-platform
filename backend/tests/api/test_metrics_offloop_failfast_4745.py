"""#4745 Unit P0-A：/metrics 移出事件循环、单飞防堆积与首错过载 fail-fast 熔断。
13 组同步刷新中每一组内部都 except SQLAlchemyError（或 Exception）吞掉池超时/过载异常。
metrics.py 通过透明 DB 代理在调用边界直接记录超时/过载（不依赖日志级别或传播链）。
本文件既覆盖直接抛出 TimeoutError、组内吞异常路径，也覆盖 STP_LOG_LEVEL=CRITICAL 与
logger 显式设为 CRITICAL 的边界，钉住「单轮 DB 等待不超过 1×pool_timeout + 极小开销、
剩余组跳过、仍返回 200 Prometheus 文本」。
"""
from __future__ import annotations
import asyncio
import inspect
import logging
import threading
import time
import asyncpg.exceptions
import httpx
import pytest
from sqlalchemy.exc import DBAPIError, SQLAlchemyError, TimeoutError as SQLAlchemyTimeoutError
from backend.api.routes import metrics as metrics_route
from backend.core.database import get_db
from backend.main import fastapi_app as app
from backend.services import db_growth_metrics as db_growth_module
_REFRESH_ATTR_NAMES = (
    "_refresh_fleet_gauges",
    "_refresh_host_device_adb_gauges",
    "_refresh_host_device_intent_gauges",
    "_refresh_host_health_gauges",
    "_refresh_host_health_probe_strike_gauges",
    "_refresh_script_presence_gauges",
    "_refresh_script_packages_mode_gauge",
    "_refresh_lock_wait_gauges",
    "_refresh_chain_coverage_gauges",
    "refresh_agent_heartbeat_timing_gauges",
    "refresh_db_growth_gauges",
    "refresh_device_return_debt_gauges",
    "_sweep_push_host_gauge_children",
)

@pytest.fixture(autouse=True)
def _metrics_harness(monkeypatch):
    monkeypatch.setenv("STP_METRICS_AUTH_REQUIRED", "0")
    monkeypatch.setattr(metrics_route.logger, "propagate", True)
    # 归一化日志级别，保证断言日志的用例不受环境变量 STP_LOG_LEVEL 干扰；
    # 专门验证 CRITICAL 边界的用例在测试体内显式改回 CRITICAL。
    monkeypatch.setattr(logging.getLogger("backend"), "level", logging.INFO)
    monkeypatch.setattr(metrics_route.logger, "level", logging.NOTSET)
    yield
    # 失败兜底：绝不把单飞锁泄漏给后续用例。
    while metrics_route._METRICS_REFRESH_LOCK.locked():
        try:
            metrics_route._METRICS_REFRESH_LOCK.release()
        except RuntimeError:
            break

def _patch_refresh_spies(monkeypatch, on_call=None):
    """用有序 spy 替换 13 组模块级刷新函数，返回记录调用名与顺序的列表。"""
    calls: list[str] = []
    lock = threading.Lock()
    assert len(_REFRESH_ATTR_NAMES) == 13

    for idx, attr in enumerate(_REFRESH_ATTR_NAMES):
        def _spy(db, _idx=idx, _attr=attr):
            with lock:
                calls.append(_attr)
            if on_call is not None:
                on_call(_idx, _attr, db)

        monkeypatch.setattr(metrics_route, attr, _spy)
    return calls

def _short_circuit_messages(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if "metrics_refresh_short_circuited" in r.getMessage()
    ]

def test_metrics_endpoint_is_sync_def_off_event_loop(client):
    assert not inspect.iscoroutinefunction(metrics_route.metrics)
    assert not inspect.iscoroutinefunction(metrics_route.verify_metrics_access)

    # 同步 def 端点也必须保持 GET /metrics 同步刷新语义的向后兼容。
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert resp.text.strip() != ""

def test_slow_refresh_does_not_block_event_loop_health_live(db_session, monkeypatch):
    """慢刷新被挡在 worker 线程时，同一事件循环上的 /health/live 在 <100ms 完成且 loop 无停顿。
    若退回 ``async def metrics``（可逆变异目标）：同步 ``Event.wait`` 直接冻结事件循环
    约 1.2s，loop tick 间隔、/health/live 完成时机与 scrape_task 未完成断言全部变红。
    """
    started = threading.Event()
    release = threading.Event()

    def _slow_first(idx, _attr, _db):
        if idx == 0:
            started.set()
            release.wait(timeout=1.2)

    calls = _patch_refresh_spies(monkeypatch, on_call=_slow_first)

    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        async def _run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as ac:
                # 预热 /health/live：首次请求有一次性 ~175–230ms 路由/中间件初始化开销，
                # 预热后测慢刷新并发窗口内的热态延迟（稳态基线 ~1ms，阈值 100ms）。
                warm = await ac.get("/health/live")
                assert warm.status_code == 200
                max_tick_gap_ms = 0.0
                stop_ticker = asyncio.Event()

                async def _ticker():
                    nonlocal max_tick_gap_ms
                    prev = time.monotonic()
                    while not stop_ticker.is_set():
                        await asyncio.sleep(0.02)
                        now = time.monotonic()
                        max_tick_gap_ms = max(max_tick_gap_ms, (now - prev) * 1000.0)
                        prev = now

                ticker_task = asyncio.create_task(_ticker())
                scrape_task = asyncio.create_task(ac.get("/metrics"))
                try:
                    deadline = time.monotonic() + 5.0
                    while not started.is_set():
                        assert time.monotonic() < deadline, "首个刷新组未启动"
                        await asyncio.sleep(0.005)
                    # 在慢刷新仍阻塞期间让事件循环跑 ~0.15s 并发 tick
                    await asyncio.sleep(0.15)
                    assert not scrape_task.done(), "慢刷新尚未释放就已完成，测试前提不成立"
                    assert metrics_route._METRICS_REFRESH_LOCK.locked()

                    t0 = time.monotonic()
                    live = await asyncio.wait_for(ac.get("/health/live"), timeout=1.0)
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    assert live.status_code == 200
                    assert elapsed_ms < 100.0, (
                        f"慢刷新期间 /health/live 耗时 {elapsed_ms:.1f}ms >= 100ms"
                    )
                    assert max_tick_gap_ms < 100.0, (
                        f"慢刷新期间事件循环 tick 最大间隔 {max_tick_gap_ms:.1f}ms >= 100ms"
                    )
                finally:
                    release.set()
                    stop_ticker.set()
                    await asyncio.gather(scrape_task, ticker_task, return_exceptions=True)
                assert scrape_task.result().status_code == 200
        asyncio.run(_run())
    finally:
        release.set()
        app.dependency_overrides.pop(get_db, None)
    assert calls == list(_REFRESH_ATTR_NAMES), calls
    assert not metrics_route._METRICS_REFRESH_LOCK.locked()

def test_single_flight_second_concurrent_scrape_returns_immediately(client, monkeypatch, caplog):
    started = threading.Event()
    release = threading.Event()

    def _block_first(idx, _attr, _db):
        if idx == 0:
            started.set()
            release.wait(timeout=5.0)

    calls = _patch_refresh_spies(monkeypatch, on_call=_block_first)
    caplog.set_level(logging.INFO)
    results: dict[str, object] = {}

    def _scrape(key):
        results[key] = client.get("/metrics")

    t1 = threading.Thread(target=_scrape, args=("first",))
    t2 = threading.Thread(target=_scrape, args=("second",))
    t1.start()
    try:
        assert started.wait(timeout=5.0)
        t0 = time.monotonic()
        t2.start()
        # 关键判据：第一个刷新仍被挡住（release 未 set）时，第二个请求必须自行完成。
        t2.join(timeout=1.5)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert not t2.is_alive(), "第 2 个并发 /metrics 在单飞锁后排队等待，未立即返回"
        assert elapsed_ms < 1000.0
        assert results["second"].status_code == 200
        assert "metrics_refresh_skipped_inflight" in caplog.text
        assert calls == [_REFRESH_ATTR_NAMES[0]], (
            f"第 2 个并发抓取重复进入了 DB 刷新: {calls}"
        )
    finally:
        release.set()
        t1.join(timeout=5.0)
        if t2.ident is not None:
            t2.join(timeout=5.0)
    assert results["first"].status_code == 200
    assert results["second"].status_code == 200
    # 在途的第 1 轮完整跑完 13 组且每组只跑一次（第 2 个请求一组都没进）。
    assert calls == list(_REFRESH_ATTR_NAMES), calls

def test_first_group_timeout_raises_short_circuits_remaining_groups(client, monkeypatch, caplog):
    def _on_call(idx, _attr, _db):
        if idx == 0:
            raise SQLAlchemyTimeoutError(
                "QueuePool limit of size 5 overflow 5 reached, connection timed out, timeout 2.00"
            )

    calls = _patch_refresh_spies(monkeypatch, on_call=_on_call)
    with caplog.at_level(logging.WARNING, logger="backend.api.routes.metrics"):
        resp = client.get("/metrics")

    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert resp.text.strip() != ""
    assert calls == [_REFRESH_ATTR_NAMES[0]]
    msgs = _short_circuit_messages(caplog)
    assert len(msgs) == 1, caplog.text
    assert f"failed_group={_REFRESH_ATTR_NAMES[0]}" in msgs[0]
    assert "skipped_groups=12" in msgs[0]

def test_swallowed_pool_timeout_inside_refresh_still_short_circuits_within_one_pool_timeout(
    client, db_session, monkeypatch, caplog
):
    """真实形态：组内 DB 调用抛 TimeoutError，被组内 except SQLAlchemyError 吞掉并返回。"""
    simulated_pool_timeout_s = 0.25

    def _on_call(_idx, _attr, db):
        # 通过传入的 db（代理）真实发起查询并在组内吞异常（与 13 个真实刷新函数同构）。
        time.sleep(simulated_pool_timeout_s)
        try:
            db.query("simulated_select_1")
        except SQLAlchemyError:
            logging.getLogger("backend.services.fake_refresh").warning(
                "simulated_group_refresh_failed", exc_info=True
            )

    calls = _patch_refresh_spies(monkeypatch, on_call=_on_call)
    prev = _override_db_for_client(
        client, _DbFaultInjector(db_session, lambda: _make_failfast_exc("pool_timeout"))
    )
    backend_logger = logging.getLogger("backend")
    before_handlers = list(backend_logger.handlers)
    try:
        with caplog.at_level(logging.WARNING, logger="backend"):
            t0 = time.monotonic()
            resp = client.get("/metrics")
            elapsed = time.monotonic() - t0
    finally:
        _restore_db_override(prev)

    assert resp.status_code == 200
    assert calls == [_REFRESH_ATTR_NAMES[0]], calls
    assert elapsed < simulated_pool_timeout_s * 2.5, (
        f"首错熔断未在 1×pool_timeout + 极小开销内返回：elapsed={elapsed:.3f}s"
    )
    msgs = _short_circuit_messages(caplog)
    assert len(msgs) == 1
    assert "skipped_groups=12" in msgs[0]
    # B1：熔断机制不挂载/摘除任何 logger handler，与日志基础设施零耦合。
    assert backend_logger.handlers == before_handlers

def test_real_fleet_gauge_swallowing_timeout_does_not_run_remaining_real_groups(
    client, monkeypatch, caplog
):
    """保留真实 _refresh_fleet_gauges，仅注入 session 级 QueuePool TimeoutError。
    证明不改组内代码、靠 metrics.py 内机制即可识别组内吞掉的池超时并停止后续 12 组。
    """
    monkeypatch.setenv("STP_METRICS_AUTH_REQUIRED", "0")

    class _PoolTimeoutSession:
        def query(self, *args, **kwargs):
            raise SQLAlchemyTimeoutError(
                "QueuePool limit of size 5 overflow 5 reached, connection timed out, timeout 2.00"
            )

    def _override_get_db():
        yield _PoolTimeoutSession()

    app.dependency_overrides[get_db] = _override_get_db
    calls = []
    try:
        # 第 2..13 组 spy 计数（第 1 组保持真实 _refresh_fleet_gauges 不动）
        for attr in _REFRESH_ATTR_NAMES[1:]:
            monkeypatch.setattr(
                metrics_route, attr, lambda db, _a=attr: calls.append(_a)
            )
        with caplog.at_level(logging.WARNING, logger="backend"):
            resp = client.get("/metrics")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 200
    assert resp.text.strip() != ""
    assert "metrics_fleet_gauge_refresh_failed" in caplog.text
    assert calls == [], f"后续组未被熔断跳过: {calls}"
    msgs = _short_circuit_messages(caplog)
    assert len(msgs) == 1 and "skipped_groups=12" in msgs[0]

def test_db_overload_53300_in_external_group_short_circuits(client, db_session, monkeypatch, caplog):
    def _on_call(idx, _attr, db):
        if idx == 10:  # refresh_db_growth_gauges 位置：经 db 执行触发 53300 过载并在组内吞掉
            try:
                db.execute("SELECT 1")
            except SQLAlchemyError:
                logging.getLogger("backend.services.db_growth_metrics").warning(
                    "db_growth_metrics_refresh_failed", exc_info=True
                )

    calls = _patch_refresh_spies(monkeypatch, on_call=_on_call)
    prev = _override_db_for_client(
        client, _DbFaultInjector(db_session, lambda: _make_failfast_exc("overload_53300"))
    )
    try:
        with caplog.at_level(logging.WARNING, logger="backend"):
            resp = client.get("/metrics")
    finally:
        _restore_db_override(prev)

    assert resp.status_code == 200
    assert len(calls) == 11, calls
    msgs = _short_circuit_messages(caplog)
    assert len(msgs) == 1
    assert "skipped_groups=2" in msgs[0]

def test_non_overload_sqlalchemy_error_keeps_running_remaining_groups(client, monkeypatch, caplog):
    """非过载 SQL 错误（如 catalog 缺列）不得熔断后续组（保持既有向后兼容语义）。"""
    def _on_call(idx, _attr, _db):
        if idx == 0:
            try:
                raise SQLAlchemyError("simulated non-overload SQL failure")
            except SQLAlchemyError:
                logging.getLogger("backend.api.routes.metrics").warning(
                    "metrics_fleet_gauge_refresh_failed", exc_info=True
                )

    calls = _patch_refresh_spies(monkeypatch, on_call=_on_call)
    with caplog.at_level(logging.WARNING, logger="backend"):
        resp = client.get("/metrics")

    assert resp.status_code == 200
    assert len(calls) == 13, calls
    assert _short_circuit_messages(caplog) == []


class _DbFaultInjector:
    """包在真实 session 外的故障注入器：query / execute 抛指定异常，其余方法（如 rollback）委托真库。"""

    def __init__(self, real_db, exc_factory):
        self._real_db = real_db
        self._exc_factory = exc_factory

    def query(self, *args, **kwargs):
        raise self._exc_factory()

    def execute(self, *args, **kwargs):
        raise self._exc_factory()

    def __getattr__(self, name):
        return getattr(self._real_db, name)


def _make_failfast_exc(kind: str) -> SQLAlchemyError:
    if kind == "pool_timeout":
        return SQLAlchemyTimeoutError(
            "QueuePool limit of size 5 overflow 5 reached, connection timed out, timeout 2.00"
        )
    orig = asyncpg.exceptions.TooManyConnectionsError(
        "remaining connection slots are reserved"
    )
    err = DBAPIError("SELECT 1", {}, orig)
    err.__cause__ = orig
    return err


def _override_db_for_client(client, db):
    prev = app.dependency_overrides.get(get_db)

    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    return prev


def _restore_db_override(prev):
    if prev is None:
        app.dependency_overrides.pop(get_db, None)
    else:
        app.dependency_overrides[get_db] = prev


@pytest.mark.parametrize("exc_kind", ["pool_timeout", "overload_53300"])
def test_critical_log_level_real_fleet_gauge_still_short_circuits_remaining_12(
    client, db_session, monkeypatch, caplog, exc_kind
):
    """B1 回归：STP_LOG_LEVEL=CRITICAL + 真实 _refresh_fleet_gauges 内部吞 TimeoutError。
    warning 日志在 CRITICAL 下被过滤（连 LogRecord 都不产生），但后 12 组调用计数必须严格为 0。
    """
    monkeypatch.setenv("STP_LOG_LEVEL", "CRITICAL")
    monkeypatch.setattr(logging.getLogger("backend"), "level", logging.CRITICAL)
    monkeypatch.setattr(metrics_route.logger, "level", logging.CRITICAL)

    remaining_calls: list[str] = []
    # 第 1 组 _refresh_fleet_gauges 保持真实不动，第 2..13 组全部替换为计数 spy。
    for attr in _REFRESH_ATTR_NAMES[1:]:
        monkeypatch.setattr(
            metrics_route, attr, lambda db, _a=attr: remaining_calls.append(_a)
        )

    prev = _override_db_for_client(
        client, _DbFaultInjector(db_session, lambda: _make_failfast_exc(exc_kind))
    )
    try:
        with caplog.at_level(logging.CRITICAL, logger="backend"):
            resp = client.get("/metrics")
    finally:
        _restore_db_override(prev)

    assert logging.getLogger("backend").level == logging.CRITICAL
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert resp.text.strip() != ""
    assert remaining_calls == [], f"CRITICAL 下首错后仍执行了剩余组: {remaining_calls}"
    assert "metrics_fleet_gauge_refresh_failed" not in caplog.text
    assert "metrics_refresh_short_circuited" not in caplog.text


@pytest.mark.parametrize(
    ("external_attr", "exc_kind"),
    [
        ("refresh_agent_heartbeat_timing_gauges", "pool_timeout"),
        ("refresh_db_growth_gauges", "overload_53300"),
        ("refresh_device_return_debt_gauges", "overload_53300"),
    ],
)
def test_critical_log_level_real_external_refresh_still_short_circuits(
    client, db_session, monkeypatch, caplog, external_attr, exc_kind
):
    """B1 回归：外部真实刷新函数（不改外部文件）在 CRITICAL 下同样触发首错熔断。"""
    monkeypatch.setenv("STP_LOG_LEVEL", "CRITICAL")
    monkeypatch.setattr(logging.getLogger("backend"), "level", logging.CRITICAL)
    monkeypatch.setattr(metrics_route.logger, "level", logging.CRITICAL)

    real_fn = getattr(metrics_route, external_attr)
    external_logger = logging.getLogger(real_fn.__module__)
    monkeypatch.setattr(external_logger, "level", logging.CRITICAL)

    if external_attr == "refresh_db_growth_gauges":
        # 解除 5 分钟采样节流，确保真实 DB 查询每轮必跑。
        monkeypatch.setattr(db_growth_module, "_LAST_SAMPLE_MONOTONIC", None)

    idx = _REFRESH_ATTR_NAMES.index(external_attr)
    # 前置组替换为成功 no-op（不触发真实 DB 查询），目标外部组保持真实，后置组计数。
    for attr in _REFRESH_ATTR_NAMES[:idx]:
        monkeypatch.setattr(metrics_route, attr, lambda db: None)
    remaining_calls: list[str] = []
    for attr in _REFRESH_ATTR_NAMES[idx + 1:]:
        monkeypatch.setattr(
            metrics_route, attr, lambda db, _a=attr: remaining_calls.append(_a)
        )

    prev = _override_db_for_client(
        client, _DbFaultInjector(db_session, lambda: _make_failfast_exc(exc_kind))
    )
    try:
        with caplog.at_level(logging.CRITICAL, logger="backend"):
            resp = client.get("/metrics")
    finally:
        _restore_db_override(prev)

    assert external_logger.level == logging.CRITICAL
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert resp.text.strip() != ""
    expected_remaining = 12 - idx
    assert len(remaining_calls) == 0, (
        f"{external_attr} 首错后仍有 {len(remaining_calls)}/{expected_remaining} 个后续组执行: {remaining_calls}"
    )
    assert "metrics_refresh_short_circuited" not in caplog.text