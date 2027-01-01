"""R01-F10（#890）+ #703：scheduler leadership 的 fail-closed 策略与事务边界。

Postgres 多实例形态下连接 / 取锁失败 → ``yield False``（跳过本轮 tick）；显式禁用 /
``TESTING=1`` / 非 Postgres → fail-open 保留（文档化豁免：单进程形态无双跑）。

#703 追加的判据是**调用顺序**，不是调用次数：取锁之后必须立刻 ``commit()`` 结束那个事务
（否则它被 ``yield`` 挂在整个 job 体上，连接停在 ``idle in transaction``——2026-09-13
生产事故里排着 85 个等待会话的根会话就是这个形态），同时那条 ``Connection`` 必须被本
上下文独占持有到退出（session 级 advisory lock 绑后端进程、不随 commit 释放；连接一旦
归还池，锁就留在池里那条没人认领的连接上）。

顺序为什么用假 ``Connection`` 记录而不是真库：``tests/`` 是离线档（准入判据见
``tests/test_lock_order_pr_path_contract.py`` 头注），真 PG 语义由
``backend/tests/core/test_leader_election_txn.py`` 在 PostgreSQL 上证。
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import pytest

# backend.core.database 在导入期解析 DATABASE_URL（root tests 无 conftest 注入）；
# 各测试内会用 monkeypatch 覆盖 db_mod.DATABASE_URL 为目标形态。
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-leader-election.db")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-leader-election-32b")

import backend.core.database as db_mod
import backend.scheduler.app_scheduler as app_scheduler_mod
from backend.core.leader_election import (
    hold_scheduler_leadership,
    hold_scheduler_leadership_async,
)

_LOCK = "SELECT pg_try_advisory_lock(:k)"
_UNLOCK = "SELECT pg_advisory_unlock(:k)"


def _pg_env(monkeypatch):
    monkeypatch.setenv("TESTING", "0")
    monkeypatch.delenv("STP_SCHEDULER_LEADER_ELECTION", raising=False)
    monkeypatch.setattr(
        db_mod, "DATABASE_URL", "postgresql+psycopg://u:p@db:5432/stp"
    )


class _FakeConn:
    """假 ``Connection``：把 execute / commit / close 记成一条有序调用流。"""

    def __init__(self, *, acquired=True, dialect="postgresql", fail_on=None):
        self.calls: list[tuple[str, str]] = []
        self._acquired = acquired
        self.dialect = SimpleNamespace(name=dialect)
        # fail_on: 命中该 SQL 子串时抛错（"lock" = 取锁阶段，"unlock" = 释放阶段）
        self._fail_on = fail_on

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        self.calls.append(("execute", sql))
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError("connection reset")
        return SimpleNamespace(scalar=lambda: self._acquired)

    def commit(self):
        self.calls.append(("commit", ""))

    def close(self):
        self.calls.append(("close", ""))

    def invalidate(self):
        self.calls.append(("invalidate", ""))

    # 便于断言的可读视图
    @property
    def stages(self) -> list[str]:
        return [
            ("lock" if s == _LOCK else "unlock" if s == _UNLOCK else k)
            for k, s in self.calls
        ]


def _fake_engine(conn=None, connect_raises=None):
    def _connect():
        if connect_raises is not None:
            raise connect_raises
        return conn

    return SimpleNamespace(connect=_connect)


class TestFailClosedOnPostgresFailures:
    def test_connect_failure_skips_tick(self, monkeypatch):
        """#890 故障注入：取不到连接 → yield False（不再 fail-open）。"""
        _pg_env(monkeypatch)
        monkeypatch.setattr(
            db_mod, "engine", _fake_engine(connect_raises=RuntimeError("pool exhausted"))
        )
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is False

    def test_lock_acquire_failure_skips_tick(self, monkeypatch):
        """#890 故障注入：pg_try_advisory_lock 抛错 → yield False，且连接被归还。"""
        _pg_env(monkeypatch)
        conn = _FakeConn(fail_on="pg_try_advisory_lock")
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is False
        assert conn.stages == ["lock", "close"], conn.stages


class TestElectionHappyPaths:
    def test_lock_acquired_yields_true(self, monkeypatch):
        _pg_env(monkeypatch)
        conn = _FakeConn(acquired=True)
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True
        # 释放在退出时：unlock + commit，然后 close（唯一的关闭出口）
        assert conn.stages == ["lock", "commit", "unlock", "commit", "close"], conn.stages

    def test_lock_not_acquired_yields_false(self, monkeypatch):
        _pg_env(monkeypatch)
        conn = _FakeConn(acquired=False)
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is False
        # 没抢到锁就不该有 unlock，也不该有多余的 commit
        assert conn.stages == ["lock", "close"], conn.stages

    def test_unlock_failure_invalidates_before_close(self, monkeypatch):
        """#703 残留①：释锁失败必须**作废**连接再关，而不是原样回池。

        原判据只钉 `stages[-1] == "close"`——它恰好把泄漏形态固化成了期望：
        unlock 抛错时这条连接仍可能持锁，直接 close = 锁随连接被池吞走，此后
        所有副本的同一 singleton job 永无 leader，且零告警。现在钉完整顺序：
        unlock 失败（抛错，无第二次 commit）→ invalidate → 唯一的 close 出口。
        """
        _pg_env(monkeypatch)
        conn = _FakeConn(fail_on="pg_advisory_unlock")
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True
        assert conn.stages == [
            "lock", "commit", "unlock", "invalidate", "close",
        ], conn.stages


class TestTransactionDoesNotOutliveTheAcquire:
    """#703：事务边界与连接归属。两条都是「静默降级」型，只能钉顺序。"""

    def test_acquire_transaction_is_closed_before_the_body_runs(self, monkeypatch):
        _pg_env(monkeypatch)
        conn = _FakeConn(acquired=True)
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True
            # 进入 job 体时，取锁那个事务必须已经 commit 掉；否则整轮 body 期间
            # 这条连接都是 idle in transaction（旧实现正是此处红）。
            assert conn.stages == ["lock", "commit"], conn.stages

    def test_connection_is_ours_until_exit(self, monkeypatch):
        """锁是 session 级的：commit 之后、退出之前都不许把连接还给池。"""
        _pg_env(monkeypatch)
        conn = _FakeConn(acquired=True)
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump"):
            assert "close" not in conn.stages, conn.stages
        assert conn.stages.count("close") == 1, conn.stages

    def test_dialect_probe_failure_path_closes(self, monkeypatch):
        """非 Postgres 方言兜底放行时也必须归还连接（旧分支只靠 GC 兜）。"""
        _pg_env(monkeypatch)
        conn = _FakeConn(dialect="sqlite")
        monkeypatch.setattr(db_mod, "engine", _fake_engine(conn))
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True
        assert conn.stages == ["close"], conn.stages


class TestDocumentedFailOpenExemptions:
    def _never_connect(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "engine",
            _fake_engine(connect_raises=AssertionError("豁免路径不得触达 DB")),
        )

    def test_disabled_election_is_fail_open_by_design(self, monkeypatch):
        """显式退出协调（遗留单进程）→ 恒 leader——fail-open 仅存于此豁免路径。"""
        monkeypatch.setenv("TESTING", "0")
        monkeypatch.setenv("STP_SCHEDULER_LEADER_ELECTION", "0")
        monkeypatch.setattr(db_mod, "DATABASE_URL", "postgresql+psycopg://u:p@db:5432/stp")
        self._never_connect(monkeypatch)
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True

    def test_testing_env_yields_true(self, monkeypatch):
        monkeypatch.setenv("TESTING", "1")
        monkeypatch.delenv("STP_SCHEDULER_LEADER_ELECTION", raising=False)
        self._never_connect(monkeypatch)
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True

    def test_non_postgres_yields_true(self, monkeypatch):
        monkeypatch.setenv("TESTING", "0")
        monkeypatch.delenv("STP_SCHEDULER_LEADER_ELECTION", raising=False)
        monkeypatch.setattr(db_mod, "DATABASE_URL", "sqlite:///./local.db")
        self._never_connect(monkeypatch)
        with hold_scheduler_leadership("admission_pump") as leader:
            assert leader is True


# ── #4745：hold_scheduler_leadership_async 离线调用序与 _with_leadership 选主接线 ──


def _pg_async_env(monkeypatch, url='postgresql+asyncpg://u:p@db:5432/stp'):
    monkeypatch.setenv("TESTING", "0")
    monkeypatch.delenv("STP_SCHEDULER_LEADER_ELECTION", raising=False)
    monkeypatch.setattr(db_mod, 'DATABASE_URL', url)


class _FakeAsyncConn:
    """假 ``AsyncConnection``：execute / commit / close / invalidate 全部为 async 方法。"""

    def __init__(self, *, acquired=True, dialect='postgresql', fail_on=None, cancel_on=None, cancel_on_invalidate=False, cancel_on_close=False):
        self.calls: list[tuple[str, str]] = []
        self._acquired = acquired
        self.dialect = SimpleNamespace(name=dialect)
        self._fail_on = fail_on
        self._cancel_on = cancel_on
        self._cancel_on_invalidate = cancel_on_invalidate
        self._cancel_on_close = cancel_on_close

    async def execute(self, statement, params=None):
        sql = ' '.join(str(statement).split())
        self.calls.append(('execute', sql))
        if self._cancel_on and self._cancel_on in sql:
            raise asyncio.CancelledError()
        if self._fail_on and self._fail_on in sql:
            raise RuntimeError('connection reset')
        return SimpleNamespace(scalar=lambda: self._acquired)

    async def commit(self):
        self.calls.append(('commit', ''))

    async def close(self):
        self.calls.append(('close', ''))
        if self._cancel_on_close:
            raise asyncio.CancelledError()

    async def invalidate(self):
        self.calls.append(('invalidate', ''))
        if self._cancel_on_invalidate:
            raise asyncio.CancelledError()

    @property
    def stages(self) -> list[str]:
        return [
            ('lock' if s == _LOCK else 'unlock' if s == _UNLOCK else k)
            for k, s in self.calls
        ]


def _fake_async_engine(conn=None, connect_raises=None):
    async def _connect():
        if connect_raises is not None:
            raise connect_raises
        return conn

    return SimpleNamespace(connect=_connect)


class TestAsyncElectionOfflineSequence:
    def test_happy_path_commit_before_body_and_exclusive_until_close(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(acquired=True)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            async with hold_scheduler_leadership_async('device_lease_reconciler') as leader:
                assert leader is True
                # ① 进入 job 体前取锁事务必须已 commit（不得停在 idle in transaction）
                assert conn.stages == ['lock', 'commit'], conn.stages
                # ② 整个 job 体期间独占该连接，不得 close 回池
                assert 'close' not in conn.stages

        asyncio.run(_run())
        assert conn.stages == ['lock', 'commit', 'unlock', 'commit', 'close'], conn.stages
        assert conn.stages.count('close') == 1

    def test_accepts_psycopg_url_and_uses_async_engine_not_sync_pool(self, monkeypatch):
        _pg_async_env(monkeypatch, url='postgresql+psycopg://u:p@db:5432/stp')
        conn = _FakeAsyncConn(acquired=True)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))
        monkeypatch.setattr(
            db_mod, 'engine',
            _fake_engine(connect_raises=AssertionError('不得触碰同步 engine'))
        )

        async def _run():
            async with hold_scheduler_leadership_async('cron_check') as leader:
                assert leader is True

        asyncio.run(_run())
        assert conn.stages == ['lock', 'commit', 'unlock', 'commit', 'close']

    def test_not_acquired_yields_false_without_unlock(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(acquired=False)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            async with hold_scheduler_leadership_async('cron_check') as leader:
                assert leader is False

        asyncio.run(_run())
        assert conn.stages == ['lock', 'close'], conn.stages

    def test_unlock_failure_invalidates_before_close(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(acquired=True, fail_on='pg_advisory_unlock')
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            async with hold_scheduler_leadership_async('script_presence_sweep') as leader:
                assert leader is True

        asyncio.run(_run())
        assert conn.stages == [
            'lock', 'commit', 'unlock', 'invalidate', 'close',
        ], conn.stages
        assert conn.stages.count('close') == 1

    def test_connect_failure_fail_closed(self, monkeypatch, caplog):
        _pg_async_env(monkeypatch)
        monkeypatch.setattr(
            db_mod, 'async_engine',
            _fake_async_engine(connect_raises=RuntimeError('async pool exhausted'))
        )

        async def _run():
            with caplog.at_level('WARNING', logger='backend.core.leader_election'):
                async with hold_scheduler_leadership_async('cron_check') as leader:
                    assert leader is False

        asyncio.run(_run())
        assert 'scheduler_leadership_fail_closed' in caplog.text

    def test_lock_acquire_failure_fail_closed_and_closes(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(fail_on='pg_try_advisory_lock')
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            async with hold_scheduler_leadership_async('cron_check') as leader:
                assert leader is False

        asyncio.run(_run())
        assert conn.stages == ['lock', 'close'], conn.stages

    def test_non_postgres_dialect_probe_still_closes(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(dialect='sqlite')
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            async with hold_scheduler_leadership_async('cron_check') as leader:
                assert leader is True

        asyncio.run(_run())
        assert conn.stages == ['close'], conn.stages


class TestAsyncElectionExemptions:
    def _never_connect(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, 'async_engine',
            _fake_async_engine(
                connect_raises=AssertionError('豁免路径不得触达 async_engine')
            )
        )

    def test_disabled_election_yields_true(self, monkeypatch):
        self._never_connect(monkeypatch)
        monkeypatch.setenv('TESTING', '0')
        monkeypatch.setenv('STP_SCHEDULER_LEADER_ELECTION', '0')
        monkeypatch.setattr(db_mod, 'DATABASE_URL', 'postgresql+asyncpg://u:p@db:5432/stp')

        async def _run():
            async with hold_scheduler_leadership_async('x') as leader:
                assert leader is True

        asyncio.run(_run())

    def test_testing_env_yields_true(self, monkeypatch):
        self._never_connect(monkeypatch)
        monkeypatch.setenv('TESTING', '1')
        monkeypatch.delenv('STP_SCHEDULER_LEADER_ELECTION', raising=False)
        monkeypatch.setattr(db_mod, 'DATABASE_URL', 'postgresql+asyncpg://u:p@db:5432/stp')

        async def _run():
            async with hold_scheduler_leadership_async('x') as leader:
                assert leader is True

        asyncio.run(_run())

    @pytest.mark.parametrize('url', ['sqlite:///./local.db', 'sqlite+aiosqlite:///./local.db', 'mysql+pymysql://u:p@h/db'])
    def test_non_postgres_url_yields_true(self, monkeypatch, url):
        self._never_connect(monkeypatch)
        monkeypatch.setenv('TESTING', '0')
        monkeypatch.delenv('STP_SCHEDULER_LEADER_ELECTION', raising=False)
        monkeypatch.setattr(db_mod, 'DATABASE_URL', url)

        async def _run():
            async with hold_scheduler_leadership_async('x') as leader:
                assert leader is True

        asyncio.run(_run())


class TestWithLeadershipWiring:
    def test_async_job_uses_async_leadership_only(self, monkeypatch):
        events: list[str] = []
        allow = {'leader': True}

        @asynccontextmanager
        async def _fake_async_leadership(job_name):
            events.append(f'enter:{job_name}')
            try:
                yield allow['leader']
            finally:
                events.append(f'exit:{job_name}')

        def _sync_forbidden(_name):
            raise AssertionError('async_guard 不得调用同步 hold_scheduler_leadership')

        monkeypatch.setattr(
            app_scheduler_mod, 'hold_scheduler_leadership_async', _fake_async_leadership
        )
        monkeypatch.setattr(
            'backend.core.leader_election.hold_scheduler_leadership', _sync_forbidden
        )
        ran: list[int] = []

        async def _job(x):
            ran.append(x)
            return {'ran': x}

        wrapped = app_scheduler_mod._with_leadership('cron_check', _job)
        assert asyncio.iscoroutinefunction(wrapped)

        allow['leader'] = False
        out1 = asyncio.run(wrapped(7))
        assert out1 == {'skipped_not_leader': 1}
        assert ran == []

        allow['leader'] = True
        out2 = asyncio.run(wrapped(7))
        assert out2 == {'ran': 7}
        assert ran == [7]
        assert events == [
            'enter:cron_check', 'exit:cron_check',
            'enter:cron_check', 'exit:cron_check',
        ]

    def test_sync_job_still_uses_sync_leadership(self, monkeypatch):
        events: list[str] = []

        @contextmanager
        def _fake_sync_leadership(job_name):
            events.append(f'sync-enter:{job_name}')
            try:
                yield True
            finally:
                events.append(f'sync-exit:{job_name}')

        @asynccontextmanager
        async def _async_forbidden(_name):
            raise AssertionError('sync_guard 不得使用 async leadership')
            yield  # pragma: no cover

        monkeypatch.setattr(
            'backend.core.leader_election.hold_scheduler_leadership', _fake_sync_leadership
        )
        monkeypatch.setattr(
            app_scheduler_mod, 'hold_scheduler_leadership_async', _async_forbidden
        )

        def _job():
            return {'ok': 1}

        wrapped = app_scheduler_mod._with_leadership('recycler', _job)
        assert not asyncio.iscoroutinefunction(wrapped)
        assert wrapped() == {'ok': 1}
        assert events == ['sync-enter:recycler', 'sync-exit:recycler']

class TestAsyncElectionCancellationCleanup:
    """#4745 B2：unlock 或 job 体遇到 CancelledError 时必须完成 invalidate/close 并原样传播取消。"""

    def test_unlock_cancelled_invalidates_and_closes_and_propagates(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(cancel_on='pg_advisory_unlock')
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            with pytest.raises(asyncio.CancelledError):
                async with hold_scheduler_leadership_async('cron_check') as leader:
                    assert leader is True

        asyncio.run(_run())
        assert conn.stages == [
            'lock', 'commit', 'unlock', 'invalidate', 'close',
        ], conn.stages
        assert conn.stages.count('close') == 1

    def test_unlock_and_invalidate_both_cancelled_still_closes_and_propagates(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(cancel_on='pg_advisory_unlock', cancel_on_invalidate=True)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            with pytest.raises(asyncio.CancelledError):
                async with hold_scheduler_leadership_async('device_lease_reconciler') as leader:
                    assert leader is True

        asyncio.run(_run())
        assert conn.stages == [
            'lock', 'commit', 'unlock', 'invalidate', 'close',
        ], conn.stages
        assert conn.stages.count('close') == 1

    def test_body_cancelled_still_unlocks_and_closes_and_propagates(self, monkeypatch):
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(acquired=True)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))

        async def _run():
            with pytest.raises(asyncio.CancelledError):
                async with hold_scheduler_leadership_async('cron_check') as leader:
                    assert leader is True
                    raise asyncio.CancelledError()

        asyncio.run(_run())
        assert conn.stages == [
            'lock', 'commit', 'unlock', 'commit', 'close',
        ], conn.stages
        assert conn.stages.count('close') == 1

    def test_not_leader_close_cancel_propagates_not_returns_normally(self, monkeypatch):
        """R2-B2：未获锁（yield False）退出无原取消时，close 首次收到 CancelledError 必须传播。"""
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(acquired=False, cancel_on_close=True)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))
        outcome = {}

        async def _direct():
            try:
                async with hold_scheduler_leadership_async('cron_check') as leader:
                    raise AssertionError(f'非 leader 不应进入 job 体，leader={leader}')
                outcome['ret'] = 'continued-after-cancellation'
            except asyncio.CancelledError as exc:
                outcome['exc'] = exc
                raise

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(_direct())
        assert 'ret' not in outcome, 'close 收到取消后上下文竟正常返回'
        assert isinstance(outcome.get('exc'), asyncio.CancelledError)
        assert conn.stages == ['lock', 'close'], conn.stages
        assert conn.stages.count('close') == 1

    def test_normal_exit_close_cancel_propagates_not_returns_normally(self, monkeypatch):
        """R2-B2：正常获锁退出无原取消时，close 抛 CancelledError 也必须原样向上传播。"""
        _pg_async_env(monkeypatch)
        conn = _FakeAsyncConn(acquired=True, cancel_on_close=True)
        monkeypatch.setattr(db_mod, 'async_engine', _fake_async_engine(conn))
        outcome = {}

        async def _direct():
            try:
                async with hold_scheduler_leadership_async('cron_check') as leader:
                    assert leader is True
                outcome['ret'] = 'continued-after-cancellation'
            except asyncio.CancelledError as exc:
                outcome['exc'] = exc
                raise

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(_direct())
        assert 'ret' not in outcome, 'close 收到取消后上下文竟正常返回'
        assert isinstance(outcome.get('exc'), asyncio.CancelledError)
        assert conn.stages == [
            'lock', 'commit', 'unlock', 'commit', 'close',
        ], conn.stages
        assert conn.stages.count('close') == 1
