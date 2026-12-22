"""#4610 回归单测：_acquire_debt_lease 先查后自增代次（I5）与 unretire 无宿主欠账拦截（I3）。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from backend.services import device_return as dr
from backend.services import device_retirement as dret
from backend.services.errors import Conflict


def _fake_device(*, device_id: int = 10, host_id: str | None = "host-1", retired: bool = False):
    return SimpleNamespace(
        id=device_id,
        serial=f"SER-{device_id}",
        host_id=host_id,
        status="ONLINE",
        retired_at=datetime.now(timezone.utc) if retired else None,
        retired_by="admin" if retired else None,
        retire_reason="maintenance" if retired else None,
        retire_alerted_at=None,
        lease_generation=3,
    )


def test_acquire_debt_lease_sync_checks_active_lease_before_bumping_generation(monkeypatch):
    """#4610 I5：存在 ACTIVE 租约时不得提前推进 device.lease_generation。"""
    bumped: list[int] = []
    device = _fake_device()

    monkeypatch.setattr(dr, "_active_lease_sync", lambda db, did: SimpleNamespace(id=99))
    monkeypatch.setattr(dr, "_bump_generation_sync", lambda db, dev: bumped.append(dev.id) or 4)

    res = dr._acquire_debt_lease_sync(db=object(), device=device, now=datetime.now(timezone.utc))
    assert res is None
    assert bumped == [], "已有 ACTIVE 租约时调用了 _bump_generation_sync，破坏代际对齐"


def test_acquire_debt_lease_async_checks_active_lease_before_bumping_generation(monkeypatch):
    """#4610 I5（async）：存在 ACTIVE 租约时不得提前推进 device.lease_generation。"""
    bumped: list[int] = []
    device = _fake_device()

    async def _fake_active(db, did):
        return SimpleNamespace(id=99)

    async def _fake_bump(db, dev):
        bumped.append(dev.id)
        return 4

    monkeypatch.setattr(dr, "_active_lease_async", _fake_active)
    monkeypatch.setattr(dr, "_bump_generation_async", _fake_bump)

    res = asyncio.run(
        dr._acquire_debt_lease_async(db=object(), device=device, now=datetime.now(timezone.utc))
    )
    assert res is None
    assert bumped == [], "已有 ACTIVE 租约时调用了 _bump_generation_async，破坏代际对齐"


def test_acquire_debt_lease_sync_uses_savepoint_on_integrity_error(monkeypatch):
    """并发冲突触发 IntegrityError 时，savepoint 回滚且返回 None，不向外泄漏异常。"""
    events: list[str] = []
    device = _fake_device()

    class _FakeSyncSession:
        @contextmanager
        def begin_nested(self):
            events.append("savepoint_enter")
            try:
                yield
            except Exception:
                events.append("savepoint_rollback")
                raise
            events.append("savepoint_commit")

        def add(self, obj):
            events.append("add")

        def flush(self):
            events.append("flush_conflict")
            raise IntegrityError("INSERT", {}, Exception("uq_device_leases_active_per_device"))

    monkeypatch.setattr(dr, "_active_lease_sync", lambda db, did: None)
    monkeypatch.setattr(dr, "_bump_generation_sync", lambda db, dev: events.append("bump") or 4)

    res = dr._acquire_debt_lease_sync(
        db=_FakeSyncSession(), device=device, now=datetime.now(timezone.utc)
    )
    assert res is None
    assert events == ["savepoint_enter", "bump", "add", "flush_conflict", "savepoint_rollback"]


def test_acquire_debt_lease_async_uses_savepoint_on_integrity_error(monkeypatch):
    """async 并发冲突触发 IntegrityError 时，savepoint 回滚且返回 None。"""
    events: list[str] = []
    device = _fake_device()

    class _FakeAsyncSession:
        @asynccontextmanager
        async def begin_nested(self):
            events.append("savepoint_enter")
            try:
                yield
            except Exception:
                events.append("savepoint_rollback")
                raise
            events.append("savepoint_commit")

        def add(self, obj):
            events.append("add")

        async def flush(self):
            events.append("flush_conflict")
            raise IntegrityError("INSERT", {}, Exception("uq_device_leases_active_per_device"))

    async def _fake_active(db, did):
        return None

    async def _fake_bump(db, dev):
        events.append("bump")
        return 4

    monkeypatch.setattr(dr, "_active_lease_async", _fake_active)
    monkeypatch.setattr(dr, "_bump_generation_async", _fake_bump)

    res = asyncio.run(
        dr._acquire_debt_lease_async(
            db=_FakeAsyncSession(), device=device, now=datetime.now(timezone.utc)
        )
    )
    assert res is None
    assert events == ["savepoint_enter", "bump", "add", "flush_conflict", "savepoint_rollback"]


def test_unretire_rejects_open_debt_device_without_host_id(monkeypatch):
    """#4610 I3：带未关闭欠账且 host_id=None 的退役设备，unretire 必须 409 拒绝且保持退役态。"""
    device = _fake_device(host_id=None, retired=True)
    orig_retired_at = device.retired_at
    committed = []

    class _FakeSession:
        def commit(self):
            committed.append(True)

        def refresh(self, obj):
            return None

    monkeypatch.setattr(dret, "_locked_device", lambda db, did: device)
    monkeypatch.setattr(dret, "open_debts_for_device_sync", lambda db, did: [SimpleNamespace(id=1)])

    with pytest.raises(Conflict, match="host_id 为空"):
        dret.unretire_device(
            _FakeSession(),
            device_id=device.id,
            reason="re-enable",
            actor_id=1,
            actor_username="admin",
        )
    assert device.retired_at == orig_retired_at
    assert committed == []


def test_unretire_allows_clean_device_without_host_id(monkeypatch):
    """无未关闭欠账且 host_id=None 的退役设备仍允许正常解除退役（不扩大阻断面）。"""
    device = _fake_device(host_id=None, retired=True)
    committed = []

    class _FakeSession:
        def commit(self):
            committed.append(True)

        def refresh(self, obj):
            return None

    monkeypatch.setattr(dret, "_locked_device", lambda db, did: device)
    monkeypatch.setattr(dret, "open_debts_for_device_sync", lambda db, did: [])
    monkeypatch.setattr(dret, "restore_debt_lease_on_unretire_sync", lambda db, dev: None)
    monkeypatch.setattr(dret, "record_audit", lambda *args, **kwargs: None)

    out = dret.unretire_device(
        _FakeSession(),
        device_id=device.id,
        reason="re-enable",
        actor_id=1,
        actor_username="admin",
    )
    assert out.retired_at is None
    assert committed == [True]
