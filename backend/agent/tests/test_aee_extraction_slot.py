"""#740 — host-level AEE extraction slot."""

from __future__ import annotations

import threading
import time

import pytest

from backend.agent.aee.extraction_slot import (
    get_bugreport_limit,
    get_extraction_limit,
    host_bugreport_slot,
    host_extraction_slot,
    reset_extraction_slot_for_tests,
)


@pytest.fixture(autouse=True)
def _reset_slot(monkeypatch):
    monkeypatch.delenv("STP_AEE_MAX_CONCURRENT_PULLS", raising=False)
    monkeypatch.delenv("STP_AEE_MAX_CONCURRENT_BUGREPORTS", raising=False)
    reset_extraction_slot_for_tests()
    yield
    reset_extraction_slot_for_tests()


def test_default_limit_is_two():
    assert get_extraction_limit() == 2


def test_env_overrides_limit(monkeypatch):
    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_PULLS", "3")
    reset_extraction_slot_for_tests()
    assert get_extraction_limit() == 3


def test_bad_env_falls_back(monkeypatch):
    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_PULLS", "nope")
    reset_extraction_slot_for_tests()
    assert get_extraction_limit() == 2


def test_concurrent_pulls_queue_beyond_limit(monkeypatch):
    """第三路必须等前两路释放——证明主机级排队而非无界并发。"""
    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_PULLS", "2")
    reset_extraction_slot_for_tests()

    gate = threading.Event()
    entered = []
    lock = threading.Lock()
    done = []

    def worker(name: str) -> None:
        with host_extraction_slot(purpose=name):
            with lock:
                entered.append(name)
            gate.wait(timeout=2.0)
        with lock:
            done.append(name)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b", "c")]
    for th in threads:
        th.start()
    # 给前两路时间抢槽
    time.sleep(0.1)
    with lock:
        assert len(entered) == 2, entered
        assert "c" not in entered
    gate.set()
    for th in threads:
        th.join(timeout=2.0)
    assert sorted(done) == ["a", "b", "c"]


def test_bugreport_slot_defaults_and_env_override(monkeypatch):
    assert get_bugreport_limit() == 2

    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_BUGREPORTS", "3")
    reset_extraction_slot_for_tests()
    assert get_bugreport_limit() == 3

    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_BUGREPORTS", "0")
    reset_extraction_slot_for_tests()
    assert get_bugreport_limit() == 2


def test_bugreport_slot_is_independent_from_extraction_slot(monkeypatch):
    """#4521: 占满 bugreport 槽不得阻塞 HDD pull 槽，反之亦然。"""
    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_PULLS", "1")
    monkeypatch.setenv("STP_AEE_MAX_CONCURRENT_BUGREPORTS", "1")
    reset_extraction_slot_for_tests()

    pull_entered = threading.Event()
    release_bugreport = threading.Event()

    def _hold_bugreport():
        with host_bugreport_slot(purpose="hold"):
            release_bugreport.wait(timeout=2.0)

    def _try_pull():
        with host_extraction_slot(purpose="fast-dbg"):
            pull_entered.set()

    t_br = threading.Thread(target=_hold_bugreport)
    t_br.start()
    time.sleep(0.05)

    t_pull = threading.Thread(target=_try_pull)
    t_pull.start()
    assert pull_entered.wait(timeout=1.0), "bugreport 槽占满时 .dbg pull 槽必须可立即进入"
    release_bugreport.set()
    t_pull.join(timeout=2.0)
    t_br.join(timeout=2.0)
