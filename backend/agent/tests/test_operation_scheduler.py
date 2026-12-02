"""ADR-0026 Step 5b — OperationScheduler unit tests."""
import threading
import time

import pytest

from backend.agent.operation_scheduler import (
    OperationScheduler,
    PermitDenied,
    SchedulerShutdown,
)



def test_wait_until_fails_loudly_on_timeout():
    """自证（#2595 同族）：有界轮询的**上界**必须真的会响。

    否则「把 sleep 换成 _wait_until」只是换个名字的空转——条件永不满足时测试会一路
    往下跑，竞争照旧（等到真正需要它的那一天才发现）。
    """
    with pytest.raises(pytest.fail.Exception):
        _wait_until(lambda: False, timeout=0.1, what="永假条件")


def _wait_until(pred, *, timeout: float = 2.0, what: str) -> None:
    """有界轮询（#2595 同族）：等**可观测条件**，不睡固定毫秒。

    本文件本来就有这个惯例（`while s.waiter_count == 0 and time.time() < deadline`），
    只是多数位置还写着 `time.sleep(0.1) # ensure ...` —— 机器忙时那 0.1s 不够就随机红，
    而这个套件在 **PR 路径**上（flake 直接卡合入）。超时即 fail 并说明等的是什么。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.005)
    pytest.fail(f"等待超时（{timeout}s）：{what}")

class TestOperationScheduler:
    def test_snapshot_retains_short_lived_contention_high_water_marks(self):
        s = OperationScheduler(max_concurrent=1)
        holder = s.acquire(1)
        acquired = []

        def waiter():
            permit = s.acquire(2, timeout=2)
            acquired.append(permit)

        thread = threading.Thread(target=waiter)
        thread.start()
        deadline = time.time() + 1
        while s.waiter_count == 0 and time.time() < deadline:
            time.sleep(0.005)
        assert s.waiter_count == 1

        holder.release()
        thread.join(timeout=2)
        assert not thread.is_alive()
        acquired[0].release()

        snap = s.concurrency_snapshot()
        assert snap["held"] == 0
        assert snap["waiting"] == 0
        assert snap["peak_held"] == 1
        assert snap["peak_waiting"] == 1
        assert snap["acquired_total"] == 2
        assert snap["queued_total"] == 1

    def test_acquire_up_to_cap(self):
        s = OperationScheduler(max_concurrent=2)
        p1 = s.acquire(1)
        p2 = s.acquire(2)
        assert s.held == 2
        p1.release()
        assert s.held == 1
        p2.release()
        assert s.held == 0

    def test_third_waits_then_proceeds(self):
        s = OperationScheduler(max_concurrent=2)
        p1 = s.acquire(1)
        p2 = s.acquire(2)

        result = []
        def waiter():
            p = s.acquire(3)
            result.append("got")
            p.release()

        t = threading.Thread(target=waiter)
        t.start()
        _wait_until(lambda: s.waiter_count == 1, what="等待者进入排队")
        assert result == []  # still waiting
        p1.release()
        t.join(timeout=2)
        assert not t.is_alive()
        assert result == ["got"]
        p2.release()

    def test_per_device_fairness(self):
        s = OperationScheduler(max_concurrent=1)
        s.acquire(1)  # hold the only slot

        # Second job on the SAME device must raise immediately
        # (before enqueue — otherwise it waits forever for itself).
        with pytest.raises(PermitDenied, match="already holds a permit"):
            s.acquire(1)

    def test_already_waiting_rejected(self):
        s = OperationScheduler(max_concurrent=1)
        s.acquire(1)  # fill cap so device 2 must queue

        started = threading.Event()
        result = []

        def waiter():
            started.set()
            try:
                s.acquire(2)
            except PermitDenied as exc:
                result.append(str(exc))

        t = threading.Thread(target=waiter)
        t.start()
        assert started.wait(timeout=2)
        _wait_until(lambda: 2 in s.waiting_devices, what="设备 2 进入排队")
        with pytest.raises(PermitDenied, match="already waiting"):
            s.acquire(2)
        s.cancel_device(2)
        t.join(timeout=2)
        assert not t.is_alive()
        assert result and "cancelled" in result[0]

    def test_cancel_device_wakes_waiter(self):
        s = OperationScheduler(max_concurrent=1)
        s.acquire(1)  # hold

        result = []
        def waiter():
            try:
                s.acquire(2)
            except PermitDenied:
                result.append("denied")

        t = threading.Thread(target=waiter)
        t.start()
        _wait_until(lambda: 2 in s.waiting_devices, what="设备 2 进入排队（取消前）")
        s.cancel_device(2)
        t.join(timeout=2)
        assert result == ["denied"]

    def test_cancel_after_promote_releases_slot(self):
        """Promote → cancel before acquire returns → slot must be released.

        Reproduces the Path-2 window: waiter is in _held_devices /
        _pending_handoff but has not yet received OperationPermit.
        """
        in_post_wake = threading.Event()
        allow_finish = threading.Event()

        class PausingEvent(threading.Event):
            def wait(self, timeout=None):
                ok = super().wait(timeout=timeout)
                if ok:
                    in_post_wake.set()
                    assert allow_finish.wait(timeout=5)
                return ok

        s = OperationScheduler(max_concurrent=1, event_factory=PausingEvent)
        holder = s.acquire(1)

        result = []

        def waiter():
            try:
                permit = s.acquire(40, timeout=5)
                result.append("got")
                permit.release()
            except PermitDenied:
                result.append("denied")

        t = threading.Thread(target=waiter)
        t.start()
        _wait_until(lambda: 40 in s.waiting_devices, what="设备 40 进入排队")

        holder.release()  # promotes 40 into _pending_handoff
        assert in_post_wake.wait(timeout=2)
        assert s.held == 1
        assert 40 in s.held_devices

        s.cancel_device(40)
        allow_finish.set()
        t.join(timeout=3)

        assert result == ["denied"]
        assert s.held == 0
        assert 40 not in s.held_devices
        # Cap still usable
        p = s.acquire(50, timeout=1)
        assert s.held == 1
        p.release()

    def test_cancel_while_holding_is_noop(self):
        """cancel_device after acquire returned must not release the slot."""
        s = OperationScheduler(max_concurrent=1)
        p = s.acquire(10)
        assert s.held == 1
        s.cancel_device(10)  # handoff complete — no-op
        assert s.held == 1
        assert 10 in s.held_devices
        p.release()
        assert s.held == 0

    def test_shutdown_wakes_all(self):
        s = OperationScheduler(max_concurrent=1)
        s.acquire(1)

        results = []
        def waiter(did):
            try:
                s.acquire(did)
            except PermitDenied:
                results.append(1)

        threads = [threading.Thread(target=waiter, args=(i + 2,)) for i in range(2)]
        for t in threads:
            t.start()
        _wait_until(lambda: s.waiter_count == 2, what="两个等待者都已排队")
        s.shutdown()
        for t in threads:
            t.join(timeout=3)
        assert sum(results) == 2

    def test_shutdown_has_terminal_reason(self):
        s = OperationScheduler(max_concurrent=1)
        s.shutdown()
        with pytest.raises(SchedulerShutdown):
            s.acquire(1)

    def test_reload_from_env_applies_new_cap(self, monkeypatch):
        s = OperationScheduler(max_concurrent=1)
        monkeypatch.setenv("STP_MAX_CONCURRENT_OPERATIONS", "7")
        assert s.reload_from_env() == 7
        assert s.max_concurrent == 7

    def test_hot_adjust_up_wakes_waiter(self):
        s = OperationScheduler(max_concurrent=1)
        p = s.acquire(1)

        result = []
        def waiter():
            p2 = s.acquire(2)
            result.append("got")
            p2.release()

        t = threading.Thread(target=waiter)
        t.start()
        _wait_until(lambda: s.waiter_count == 1, what="等待者进入排队（提额前）")
        s.set_max_concurrent(2)
        t.join(timeout=2)
        assert result == ["got"]
        p.release()

    def test_held_never_goes_negative(self):
        s = OperationScheduler(max_concurrent=1)
        p = s.acquire(1)
        p.release()
        p.release()  # double-release — benign
        assert s.held == 0

    def test_shrink_does_not_preempt(self):
        s = OperationScheduler(max_concurrent=3)
        p1 = s.acquire(1)
        p2 = s.acquire(2)
        p3 = s.acquire(3)
        assert s.held == 3
        s.set_max_concurrent(1)  # shrink — held permits stay
        assert s.held == 3
        p1.release()
        p2.release()
        p3.release()

    def test_on_poll_preserves_fifo_order_across_poll_ticks(self):
        """#4276 Direction C: poll wakes must keep the waiter's FIFO slot."""
        s = OperationScheduler(max_concurrent=1)
        holder = s.acquire(10)

        order: list[int] = []
        poll_hits = {"20": 0}
        twenty_polled = threading.Event()
        thirty_queued = threading.Event()
        forty_queued = threading.Event()

        def wait_20():
            def on_poll():
                poll_hits["20"] += 1
                if poll_hits["20"] >= 2:
                    twenty_polled.set()

            p = s.acquire(20, poll_interval=0.02, on_poll=on_poll)
            order.append(20)
            p.release()

        def wait_30():
            p = s.acquire(30, poll_interval=0.02, on_poll=lambda: None)
            order.append(30)
            p.release()

        def wait_40():
            p = s.acquire(40, poll_interval=0.02, on_poll=lambda: None)
            order.append(40)
            p.release()

        t20 = threading.Thread(target=wait_20)
        t20.start()
        _wait_until(lambda: 20 in s.waiting_devices, what="设备 20 先入队")
        assert twenty_polled.wait(timeout=2)

        t30 = threading.Thread(target=wait_30)
        t30.start()
        _wait_until(lambda: 30 in s.waiting_devices, what="设备 30 随后入队")
        thirty_queued.set()

        t40 = threading.Thread(target=wait_40)
        t40.start()
        _wait_until(lambda: 40 in s.waiting_devices, what="设备 40 最后入队")
        forty_queued.set()

        assert s.waiting_devices == [20, 30, 40]
        holder.release()
        for t in (t20, t30, t40):
            t.join(timeout=3)
            assert not t.is_alive()
        assert order == [20, 30, 40]

    def test_on_poll_exception_removes_waiter_without_leaking_slot(self):
        class _StopPoll(Exception):
            pass

        s = OperationScheduler(max_concurrent=1)
        holder = s.acquire(1)
        seen = []

        def waiter():
            try:
                s.acquire(2, poll_interval=0.02, on_poll=lambda: (_ for _ in ()).throw(_StopPoll()))
            except _StopPoll:
                seen.append("stopped")

        t = threading.Thread(target=waiter)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive()
        assert seen == ["stopped"]
        assert s.waiting_devices == []
        assert s.held == 1
        holder.release()
        assert s.held == 0
