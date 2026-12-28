from backend.core.database import (
    get_async_engine_kwargs,
    get_sync_engine_kwargs,
    normalize_async_database_url,
    normalize_sync_database_url,
)


def test_normalize_sync_database_url_for_postgres_drivers():
    assert (
        normalize_sync_database_url("postgresql+asyncpg://user:pass@localhost:5432/stp")
        == "postgresql+psycopg://user:pass@localhost:5432/stp"
    )
    assert (
        normalize_sync_database_url("postgresql+psycopg2://user:pass@localhost:5432/stp")
        == "postgresql+psycopg://user:pass@localhost:5432/stp"
    )
    assert (
        normalize_sync_database_url("postgresql://user:pass@localhost:5432/stp")
        == "postgresql+psycopg://user:pass@localhost:5432/stp"
    )


def test_normalize_async_database_url_for_postgres_drivers():
    assert (
        normalize_async_database_url("postgresql+psycopg://user:pass@localhost:5432/stp")
        == "postgresql+asyncpg://user:pass@localhost:5432/stp"
    )
    assert (
        normalize_async_database_url("postgresql+psycopg2://user:pass@localhost:5432/stp")
        == "postgresql+asyncpg://user:pass@localhost:5432/stp"
    )
    assert (
        normalize_async_database_url("postgresql://user:pass@localhost:5432/stp")
        == "postgresql+asyncpg://user:pass@localhost:5432/stp"
    )


def test_normalize_database_urls_for_sqlite():
    assert normalize_sync_database_url("sqlite+aiosqlite:///:memory:") == "sqlite:///:memory:"
    assert normalize_async_database_url("sqlite:///:memory:") == "sqlite+aiosqlite:///:memory:"


def test_get_async_engine_kwargs_for_postgres_keeps_pool_settings(monkeypatch):
    monkeypatch.delenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("STP_DB_LOCK_TIMEOUT_MS", raising=False)
    assert get_async_engine_kwargs("postgresql+asyncpg://user:pass@localhost:5432/stp") == {
        "pool_pre_ping": True,
        "pool_size": 20,
        # ADR-0074 D2 第一阶段：异步主池默认 20+10=30。
        "max_overflow": 10,
        "pool_recycle": 1800,
        # ADR-0047 v1.1 D2：显式 2s，不再回退 SQLAlchemy 默认 30s。
        "pool_timeout": 2,
        # #2632：asyncpg 的 application_name 走 server_settings（不是顶层参数）；
        # #4259：超时护栏同走 server_settings，字符串毫秒值，0 表示禁用。
        # 套件内 TESTING=1（conftest），故期望值是 tests 名——名字映射由
        # backend/tests/core/test_db_application_name.py 钉住。
        "connect_args": {
            "server_settings": {
                "application_name": "stability-tests",
                "idle_in_transaction_session_timeout": "30000",
                "lock_timeout": "5000",
            }
        },
    }


def test_get_async_engine_kwargs_for_sqlite_omits_queue_pool_settings():
    assert get_async_engine_kwargs("sqlite+aiosqlite:///:memory:") == {}


# ── ADR-0074 D2 第一阶段：非对称连接池拆分（async 20+10=30，sync 5+5=10） ──────


def test_get_sync_engine_kwargs_for_postgres_sets_pool_capacity(monkeypatch):
    monkeypatch.delenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("STP_DB_LOCK_TIMEOUT_MS", raising=False)
    assert get_sync_engine_kwargs("postgresql+psycopg://user:pass@localhost:5432/stp") == {
        "future": True,
        "pool_pre_ping": True,
        "pool_size": 5,
        "max_overflow": 5,
        "pool_recycle": 1800,
        "pool_timeout": 2,
        # #2632：psycopg 直接吃顶层 application_name；
        # #4259：psycopg v3 不支持 server_settings，超时走 libpq options。
        "connect_args": {
            "application_name": "stability-tests",
            "options": (
                "-c idle_in_transaction_session_timeout=30000"
                " -c lock_timeout=5000"
            ),
        },
    }


def test_get_sync_engine_kwargs_for_sqlite_omits_queue_pool_settings():
    assert get_sync_engine_kwargs("sqlite:///:memory:") == {"future": True}


# ── #4259：运行期 PG 会话级超时护栏（默认 / 覆盖 / 0 禁用 / 非法回退 / SQLite 跳过） ──


def _timeout_values_from_kwargs(url: str) -> tuple[str, str]:
    kwargs = get_async_engine_kwargs(url) if "asyncpg" in url else get_sync_engine_kwargs(url)
    connect_args = kwargs["connect_args"]
    if "server_settings" in connect_args:
        settings = connect_args["server_settings"]
        # 协议面守卫：asyncpg 的 server_settings 值必须是字符串
        assert all(isinstance(v, str) for v in settings.values())
        return settings["idle_in_transaction_session_timeout"], settings["lock_timeout"]
    assert "server_settings" not in connect_args
    import shlex

    argv = shlex.split(connect_args["options"])
    # options 格式固定为两个 '-c key=value' 参数，不得混入未校验的额外内容
    assert len(argv) == 4 and argv[0] == "-c" and argv[2] == "-c", argv
    idle_kv = argv[1].split("=", 1)
    lock_kv = argv[3].split("=", 1)
    assert idle_kv[0] == "idle_in_transaction_session_timeout"
    assert lock_kv[0] == "lock_timeout"
    return idle_kv[1], lock_kv[1]


def test_session_timeout_defaults_and_env_override(monkeypatch):
    urls = (
        "postgresql+asyncpg://user:pass@localhost:5432/stp",
        "postgresql+psycopg://user:pass@localhost:5432/stp",
    )
    monkeypatch.delenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("STP_DB_LOCK_TIMEOUT_MS", raising=False)
    for url in urls:
        assert _timeout_values_from_kwargs(url) == ("30000", "5000")

    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", " 120000 ")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "1500")
    for url in urls:
        assert _timeout_values_from_kwargs(url) == ("120000", "1500")


def test_session_timeout_zero_disables_each_guard_independently(monkeypatch):
    urls = (
        "postgresql+asyncpg://user:pass@localhost:5432/stp",
        "postgresql+psycopg://user:pass@localhost:5432/stp",
    )
    # 0 是合法显式值：向 PG 下发 0（PG 语义即关闭该超时），不得回退默认。
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "0")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "800")
    for url in urls:
        assert _timeout_values_from_kwargs(url) == ("0", "800")

    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "45000")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "0")
    for url in urls:
        assert _timeout_values_from_kwargs(url) == ("45000", "0")


def test_session_timeout_invalid_negative_or_overflow_falls_back(monkeypatch):
    urls = (
        "postgresql+asyncpg://user:pass@localhost:5432/stp",
        "postgresql+psycopg://user:pass@localhost:5432/stp",
    )
    for raw in ("abc", "", "   ", "-1", "-60000", "12.5", "0x10", "99999999999999999999", "2147483648"):
        monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", raw)
        monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", raw)
        for url in urls:
            assert _timeout_values_from_kwargs(url) == ("30000", "5000"), (
                f"raw={raw!r} 未回退默认"
            )

    # 单边非法只回退该边，不影响另一边已配置的合法值（含 0）。
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "bad")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "0")
    for url in urls:
        assert _timeout_values_from_kwargs(url) == ("30000", "0")


def test_session_timeout_sqlite_omits_pg_connect_args(monkeypatch):
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "1234")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "567")
    assert get_async_engine_kwargs("sqlite+aiosqlite:///:memory:") == {}
    assert get_sync_engine_kwargs("sqlite:///:memory:") == {"future": True}
    assert "connect_args" not in get_async_engine_kwargs("sqlite+aiosqlite:///tmp/a.db")
    assert "connect_args" not in get_sync_engine_kwargs("sqlite:///tmp/a.db")


def test_session_timeout_guardrails_do_not_change_pool_capacity_defaults(monkeypatch):
    for name in (
        "STP_DB_POOL_SIZE",
        "STP_DB_MAX_OVERFLOW",
        "STP_DB_SYNC_POOL_SIZE",
        "STP_DB_SYNC_MAX_OVERFLOW",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "1000")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "200")
    from backend.core.database import pool_capacity

    cap = pool_capacity()
    assert (cap["async_pool_size"], cap["async_max_overflow"]) == (20, 10)
    assert (cap["sync_pool_size"], cap["sync_max_overflow"]) == (5, 5)


def test_asymmetric_pool_env_drives_async_and_sync_independently(monkeypatch):
    """ADR-0074 D2：异步与同步池独立定容，共享 pool_recycle 与 pool_timeout。"""
    monkeypatch.setenv("STP_DB_POOL_SIZE", "24")
    monkeypatch.setenv("STP_DB_MAX_OVERFLOW", "12")
    monkeypatch.setenv("STP_DB_SYNC_POOL_SIZE", "8")
    monkeypatch.setenv("STP_DB_SYNC_MAX_OVERFLOW", "4")
    monkeypatch.setenv("STP_DB_POOL_RECYCLE", "600")
    monkeypatch.setenv("STP_DB_POOL_TIMEOUT", "7")

    async_kwargs = get_async_engine_kwargs("postgresql+asyncpg://user:pass@localhost:5432/stp")
    sync_kwargs = get_sync_engine_kwargs("postgresql+psycopg://user:pass@localhost:5432/stp")

    assert async_kwargs["pool_size"] == 24
    assert async_kwargs["max_overflow"] == 12
    assert async_kwargs["pool_recycle"] == 600
    assert async_kwargs["pool_timeout"] == 7

    assert sync_kwargs["pool_size"] == 8
    assert sync_kwargs["max_overflow"] == 4
    assert sync_kwargs["pool_recycle"] == 600
    assert sync_kwargs["pool_timeout"] == 7


def test_pool_env_invalid_or_non_positive_falls_back_to_default(monkeypatch):
    """容量误配（非数字 / 空串 / 0 / 负数）回退各自默认，不得退化成零容量池。"""
    for raw in ("abc", "", "0", "-5"):
        monkeypatch.setenv("STP_DB_POOL_SIZE", raw)
        monkeypatch.setenv("STP_DB_MAX_OVERFLOW", raw)
        monkeypatch.setenv("STP_DB_SYNC_POOL_SIZE", raw)
        monkeypatch.setenv("STP_DB_SYNC_MAX_OVERFLOW", raw)
        async_kwargs = get_async_engine_kwargs("postgresql+asyncpg://user:pass@localhost:5432/stp")
        sync_kwargs = get_sync_engine_kwargs("postgresql+psycopg://user:pass@localhost:5432/stp")
        assert async_kwargs["pool_size"] == 20, f"async pool_size raw={raw!r} 未回退默认"
        assert async_kwargs["max_overflow"] == 10, f"async max_overflow raw={raw!r} 未回退默认"
        assert sync_kwargs["pool_size"] == 5, f"sync pool_size raw={raw!r} 未回退默认"
        assert sync_kwargs["max_overflow"] == 5, f"sync max_overflow raw={raw!r} 未回退默认"


# ── ADR-0047 v1.1 D1 / ADR-0074 D2：非对称池容量的单一读数口与预算口径 ─────────


def test_pool_capacity_single_source_of_truth(monkeypatch):
    """`pool_capacity()` 是门禁与引擎共用的一份算术（默认 async 20+10=30 + sync 5+5=10 = 40）。"""
    from backend.core.database import DB_POOL_ENGINES, pool_capacity

    for name in (
        "STP_DB_POOL_SIZE",
        "STP_DB_MAX_OVERFLOW",
        "STP_DB_SYNC_POOL_SIZE",
        "STP_DB_SYNC_MAX_OVERFLOW",
        "STP_DB_POOL_RECYCLE",
        "STP_DB_POOL_TIMEOUT",
    ):
        monkeypatch.delenv(name, raising=False)

    cap = pool_capacity()
    assert cap == {
        "pool_size": 20,
        "max_overflow": 10,
        "pool_timeout": 2,
        "async_pool_size": 20,
        "async_max_overflow": 10,
        "async_max": 30,
        "sync_pool_size": 5,
        "sync_max_overflow": 5,
        "sync_max": 10,
        "per_engine": 30,
        "engines": DB_POOL_ENGINES,
        "app_total": 40,
    }
    # 两侧引擎 kwargs 必须与读数口一致——否则门禁校验的就不是真正生效的池。
    async_kwargs = get_async_engine_kwargs("postgresql+asyncpg://user:pass@localhost:5432/stp")
    sync_kwargs = get_sync_engine_kwargs("postgresql+psycopg://user:pass@localhost:5432/stp")
    assert async_kwargs["pool_size"] + async_kwargs["max_overflow"] == cap["async_max"]
    assert sync_kwargs["pool_size"] + sync_kwargs["max_overflow"] == cap["sync_max"]
    assert cap["async_max"] + cap["sync_max"] == cap["app_total"]


def test_pool_capacity_follows_env(monkeypatch):
    """env 改一处 ⇒ 读数口的分引擎上限与 app_total 同步变化（门禁才能拦住误配）。"""
    from backend.core.database import pool_capacity

    monkeypatch.setenv("STP_DB_POOL_SIZE", "30")
    monkeypatch.setenv("STP_DB_MAX_OVERFLOW", "60")
    monkeypatch.setenv("STP_DB_SYNC_POOL_SIZE", "10")
    monkeypatch.setenv("STP_DB_SYNC_MAX_OVERFLOW", "5")

    cap = pool_capacity()
    assert cap["async_max"] == 90
    assert cap["sync_max"] == 15
    assert cap["per_engine"] == 90
    assert cap["app_total"] == 105


def test_attach_pool_metrics_skips_sqlite_and_is_idempotent_safe():
    """#703：SQLite 不挂池 Gauge；Postgres 引擎可安全挂 checkout/checkin 监听。"""
    from sqlalchemy import create_engine

    from backend.core.database import _attach_pool_metrics

    sqlite = create_engine("sqlite:///:memory:")
    _attach_pool_metrics(sqlite, "sync")  # 不得抛

    # 无真实 PG 时用 NullPool 语义的内存引擎验证监听可注册
    pgish = create_engine(
        "postgresql+psycopg://user:pass@127.0.0.1:1/stp",
        pool_pre_ping=False,
        pool_size=1,
        max_overflow=0,
    )
    try:
        _attach_pool_metrics(pgish, "sync")
    finally:
        pgish.dispose()



# ── #703 第 3 面：池 checkout 的**等待/超时**观测（此前只有 checked_out/overflow 两个状态）──
def _probe_registry():
    """读默认注册表里的样本；缺序列按 0 计（首次写入前 prometheus 不建子序列）。"""
    from prometheus_client import REGISTRY

    def get(name: str, labels: dict | None = None) -> float:
        return REGISTRY.get_sample_value(name, labels or {}) or 0.0

    return get


def _make_probe_pool(*, size: int = 1, overflow: int = 0, timeout: float = 0.05):
    """一条**不连真实库**的 QueuePool：creator 给 sqlite3 连接，只为让排队/超时成立。

    为什么不走 testcontainers PG：本用例要的是「池满了会怎样」，与后端方言无关；
    用真库反而要让 timeout=0.05 与容器往返争时间，测到的可能是网络而不是排队。
    """
    import sqlite3

    from sqlalchemy import create_engine
    from sqlalchemy.pool import QueuePool

    def _creator():
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE IF NOT EXISTS probe (x int)")
        return conn

    return create_engine(
        "sqlite+pysqlite://",
        creator=_creator,
        poolclass=QueuePool,
        pool_size=size,
        max_overflow=overflow,
        pool_timeout=timeout,
        pool_pre_ping=False,
    )


def test_pool_checkout_records_wait_and_timeout():
    """池触顶：等待时长要进直方图、超时要单独成一条 kind=timeout 的序列。

    这是 #703 现场那一条（`QueuePool limit of size 30 overflow 60`）在指标上唯一
    留得下痕的形式——两个状态 gauge 在「满且忙」与「满且排队」之间是同形的。
    """
    import pytest
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    from backend.core.database import _instrument_pool_connect

    get = _probe_registry()
    engine = _make_probe_pool(size=1, overflow=0, timeout=0.05)
    _instrument_pool_connect(engine.pool, "probe")

    count_before = get("stability_db_pool_checkout_seconds_count", {"engine": "probe"})
    sum_before = get("stability_db_pool_checkout_seconds_sum", {"engine": "probe"})
    timeout_before = get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "timeout"}
    )
    error_before = get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "error"}
    )

    held = engine.pool.connect()
    try:
        with pytest.raises(SATimeoutError):
            engine.pool.connect()  # 第二条借不到 → 排队到 pool_timeout 后抛
    finally:
        held.close()
        engine.dispose()

    assert get("stability_db_pool_checkout_seconds_count", {"engine": "probe"}) == count_before + 2, (
        "成功与超时都必须各留一次观测：只记成功就看不见『等了多久才失败』"
    )
    # 关键判据：超时那一次的**等待时长进了直方图**（≥ pool_timeout），
    # 恢复前这里恒为 0 —— 那就是「池耗尽只能翻日志」的原状。
    assert get("stability_db_pool_checkout_seconds_sum", {"engine": "probe"}) - sum_before >= 0.05, (
        "排队等待没被计时：这条序列退化成『只数成功次数』，#703 的前兆信号仍然不存在"
    )
    assert get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "timeout"}
    ) == timeout_before + 1
    assert get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "error"}
    ) == error_before, "超时不得混进 error——两类成因的处置完全不同"


def test_pool_checkout_classifies_non_timeout_as_error():
    """非 TimeoutError 的取连接失败 → kind=error（分类只看异常类型，不依赖池实现）。"""
    import pytest

    from backend.core.database import _instrument_pool_connect

    class _Boom:
        def connect(self, *args, **kwargs):
            raise RuntimeError("driver down")

    boom = _Boom()
    _instrument_pool_connect(boom, "probe")
    get = _probe_registry()
    error_before = get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "error"}
    )
    timeout_before = get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "timeout"}
    )
    with pytest.raises(RuntimeError):
        boom.connect()
    assert get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "error"}
    ) == error_before + 1
    assert get(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "timeout"}
    ) == timeout_before


def test_pool_checkout_instrumentation_is_installed_once():
    """重复安装不得叠加计时：否则同一次借连接记两遍，p99 与超时数都会失真。"""
    from backend.core.database import _instrument_pool_connect

    engine = _make_probe_pool(size=2, overflow=0, timeout=5)
    _instrument_pool_connect(engine.pool, "probe")
    _instrument_pool_connect(engine.pool, "probe")
    get = _probe_registry()
    before = get("stability_db_pool_checkout_seconds_count", {"engine": "probe"})
    conn = engine.pool.connect()
    conn.close()
    engine.dispose()
    assert get("stability_db_pool_checkout_seconds_count", {"engine": "probe"}) == before + 1


def test_attach_pool_metrics_installs_checkout_probe_on_pg_engine():
    """接线在场断言：生产路径（`_attach_pool_metrics`）必须真的把计时装到池上。

    单独测 `_instrument_pool_connect` 不够——它被谁调用是 AST 追不到的那一跳
    （与 `_MANUAL_WIRED_METRICS` 同一教训）。这里用**不连库**的 PG 引擎走真实入口。
    """
    from sqlalchemy import create_engine

    from backend.core.database import _attach_pool_metrics

    sqlite = create_engine("sqlite:///:memory:")
    _attach_pool_metrics(sqlite, "sync")  # SQLite 不装（池耗尽语义不成立）
    assert getattr(sqlite.pool, "_stp_checkout_instrumented", False) is False, (
        "SQLite 也装探针 = 给不存在的『池耗尽』造一条恒零序列（假绿）"
    )

    pgish = create_engine(
        "postgresql+psycopg://user:pass@127.0.0.1:1/stp",
        pool_pre_ping=False,
        pool_size=1,
        max_overflow=0,
    )
    try:
        assert getattr(pgish.pool, "_stp_checkout_instrumented", False) is False
        _attach_pool_metrics(pgish, "sync")
        assert getattr(pgish.pool, "_stp_checkout_instrumented", False) is True
    finally:
        pgish.dispose()


def test_attach_pool_metrics_survives_engine_dispose(monkeypatch):
    """#3247：``Engine.dispose()`` 以 ``pool.recreate()`` 换新池后，两类池观测都不得失明。

    曾经的形态（CI 全量里 async 池峰恒读 0.0、本地单跑读 17）：
    - Gauge 回调读闭包里的**旧池** → dispose 之后 ``checked_out`` 恒 0；
    - ``connect`` 计时/失败包装装在**旧池实例**上，新池没有 → 取连接超时、槽耗尽从此不计数。
    生产只在关停时 dispose，但测试进程里前序用例 dispose 过 async 引擎后，#3243 的验收线
    ①（取连接失败=0）与④（池不越预算）就在量一只已经拔掉的表。
    """
    import pytest
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    from backend.core import database

    engine = _make_probe_pool(size=1, overflow=0, timeout=0.05)
    # 只为走真实接线入口：本用例验「换池后仍接线」，与方言无关（同 `_make_probe_pool` 的理由）
    monkeypatch.setattr(database, "is_sqlite_url", lambda url: False)
    database._attach_pool_metrics(engine, "probe_dispose")
    old_pool = engine.pool
    engine.dispose()
    assert engine.pool is not old_pool, "前提：dispose 必须真的换了池，否则本用例测不到什么"

    get = _probe_registry()
    timeout_labels = {"engine": "probe_dispose", "kind": "timeout"}
    timeout_before = get("stability_db_pool_checkout_failures_total", timeout_labels)
    held = engine.pool.connect()
    try:
        assert get("stability_db_pool_checked_out", {"engine": "probe_dispose"}) == 1.0, (
            "换池后 Gauge 仍在读旧池"
        )
        with pytest.raises(SATimeoutError):
            engine.pool.connect()
    finally:
        held.close()
        engine.dispose()
    assert get("stability_db_pool_checkout_failures_total", timeout_labels) == timeout_before + 1, (
        "换池后取连接超时不再计数：connect 包装没随新池重装"
    )


# ── #2959：取连接失败的成因分类（连接槽耗尽必须与"其它 DBAPI 错误"分得开）──────────
def _probe_failures():
    """覆盖三类成因的真实形状：两个驱动直抛、被 SQLAlchemy 包一层、纯消息、排队超时。"""
    import asyncpg
    import psycopg.errors as pe
    from sqlalchemy.exc import TimeoutError as SATimeoutError

    from backend.core.database import classify_pool_checkout_failure as classify

    class _Wrapped(Exception):
        pass

    outer = _Wrapped("DBAPI wrap")
    outer.__cause__ = pe.TooManyConnections(
        "remaining connection slots are reserved for roles with the SUPERUSER attribute"
    )
    cases = {
        "asyncpg 直抛": classify(
            asyncpg.exceptions.TooManyConnectionsError('too many connections for role "stp"')
        ),
        "psycopg 直抛": classify(
            pe.TooManyConnections("remaining connection slots are reserved")
        ),
        "被 SQLAlchemy 包一层": classify(outer),
        "只有消息无 sqlstate": classify(
            RuntimeError("FATAL: remaining connection slots are reserved for SUPERUSER")
        ),
        "QueuePool 排队超时": classify(
            SATimeoutError("QueuePool limit of size 30 overflow 60 reached", None, None)
        ),
        "无关 DBAPI 错误": classify(
            asyncpg.exceptions.UndefinedTableError('relation "nope" does not exist')
        ),
    }
    return cases


def test_classify_pool_checkout_failure_separates_three_causes():
    """槽耗尽 ≠ 排队超时 ≠ 其它错误——三者处置不同，混一类等于没埋（#2959 缺口①）。"""
    cases = _probe_failures()
    assert cases["asyncpg 直抛"] == "slots_exhausted"
    assert cases["psycopg 直抛"] == "slots_exhausted"
    assert cases["被 SQLAlchemy 包一层"] == "slots_exhausted", (
        "SQLAlchemy 会把 DBAPI 异常包一层；只判最外层的结果就是分类永远不命中"
    )
    assert cases["只有消息无 sqlstate"] == "slots_exhausted"
    assert cases["QueuePool 排队超时"] == "timeout"
    assert cases["无关 DBAPI 错误"] == "error"


def test_classifier_output_domain_matches_metrics_whitelist():
    """分类器产出的 kind 集合必须 ⊆ metrics 侧白名单，否则会被**静默折叠回 error**。

    两侧各自演进是这个契约唯一的失效方式（我加 kind 时踩过一次），所以钉成门禁：
    新 kind 只在一边加 → 这里红，而不是等到线上发现"告警从不响"。
    """
    from backend.core.metrics import _DB_POOL_CHECKOUT_FAILURE_KINDS

    produced = set(_probe_failures().values())
    assert produced <= set(_DB_POOL_CHECKOUT_FAILURE_KINDS), (
        f"分类器产出 {sorted(produced)}，白名单 {sorted(_DB_POOL_CHECKOUT_FAILURE_KINDS)} —— "
        "缺席的 kind 会被折叠成 error，按 kind 分派的告警随之失效"
    )
    assert {"slots_exhausted", "timeout"} <= produced, "两类主要成因都得有实际样本可达"


def test_metric_label_is_not_folded_for_new_kind():
    """白名单放行时，Prometheus 上真的出现 kind="slots_exhausted" 的子序列。"""
    from backend.core import metrics

    if not metrics.PROMETHEUS_AVAILABLE:
        import pytest

        pytest.skip("prometheus_client 不可用")
    from prometheus_client import REGISTRY

    def count() -> float:
        return REGISTRY.get_sample_value(
            "stability_db_pool_checkout_failures_total",
            {"engine": "probe", "kind": "slots_exhausted"},
        ) or 0.0

    before = count()
    metrics.record_db_pool_checkout_failure("probe", "slots_exhausted")
    assert count() == before + 1, "被折叠成 error 时这里为 0（子序列不存在）"
    # 越界值仍必须收敛进 error（基数纪律，#1927）
    metrics.record_db_pool_checkout_failure("probe", "totally-new-kind")
    assert (REGISTRY.get_sample_value(
        "stability_db_pool_checkout_failures_total", {"engine": "probe", "kind": "error"}
    ) or 0.0) >= 1


def test_pool_connect_wrapper_records_classified_kind_end_to_end(monkeypatch):
    """从 `Pool.connect()` 包装到 `_record_pool_checkout` 的 kind 参数，走一遍真链路。

    只测 `classify_*` 不够：生产上真正决定告警响不响的是**包装点有没有把分类结果传下去**。
    """
    from backend.core import database as dbmod

    recorded: list[tuple[str, float, str | None]] = []
    monkeypatch.setattr(
        dbmod, "_record_pool_checkout",
        lambda label, elapsed, failure: recorded.append((label, elapsed, failure)),
    )

    class _Pool:
        def connect(self, *args, **kwargs):
            raise RuntimeError("FATAL: remaining connection slots are reserved")

    pool = _Pool()
    dbmod._instrument_pool_connect(pool, "async")
    try:
        pool.connect()
    except RuntimeError:
        pass
    assert recorded and recorded[-1][2] == "slots_exhausted", (
        f"包装点没把成因传下去：{recorded}"
    )
