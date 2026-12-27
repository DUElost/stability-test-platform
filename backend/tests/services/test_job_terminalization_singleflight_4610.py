"""#4610 回归单测：TESTING=1 内联聚合单飞在 CancelledError 下的单飞与线性化保证。"""
from __future__ import annotations

import asyncio
import threading

import pytest

from backend.services import job_terminalization as jt
from backend.services import plan_run_finalization as prf


def test_inline_coalesced_cancel_preserves_singleflight_and_linearizability(monkeypatch):
    """#4610 核心回归：leader 被 CancelledError 取消时，
    1) 底层在途同步线程完成前，不得启动第二条同步排空线程（max_inflight == 1）；
    2) 等待同一轮的 follower 不得在在途线程结束前提前返回；
    3) 新到达的调用方（需要新一轮排空）必须在第一轮线程真正结束后再启动第二轮。
    """
    started_first = threading.Event()
    release_first = threading.Event()
    lock = threading.Lock()
    state = {"inflight": 0, "max_inflight": 0, "calls": 0, "first_finished": False}

    def fake_drain(plan_run_id: int) -> None:
        with lock:
            state["calls"] += 1
            call_no = state["calls"]
            state["inflight"] += 1
            if state["inflight"] > state["max_inflight"]:
                state["max_inflight"] = state["inflight"]
        try:
            if call_no == 1:
                started_first.set()
                assert release_first.wait(timeout=5.0), "第一轮排空等待放行超时"
                with lock:
                    state["first_finished"] = True
        finally:
            with lock:
                state["inflight"] -= 1

    monkeypatch.setattr(prf, "drain_plan_run_aggregation_sync", fake_drain)

    async def scenario() -> None:
        plan_run_id = 461001
        loop = asyncio.get_running_loop()

        # 1. 启动 leader，等同步线程真正进入第一轮排空
        leader = asyncio.create_task(jt._drain_plan_run_inline_coalesced(plan_run_id))
        await asyncio.to_thread(started_first.wait, 5.0)
        assert started_first.is_set()

        # 2. 启动 follower（进入时 started_epoch=1，needed_epoch=2，需等第一轮结束再跑第二轮）
        follower = asyncio.create_task(jt._drain_plan_run_inline_coalesced(plan_run_id))
        await asyncio.sleep(0.05)

        # 3. 取消 leader：此时第一轮同步线程仍在运行！
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader

        # 给事件循环多次调度机会，验证不会提前唤醒 follower，也不会并发起第二条线程
        await asyncio.sleep(0.1)
        assert not follower.done(), "leader 取消后，第一轮同步线程尚未结束，follower 不得提前完成"
        with lock:
            assert state["max_inflight"] == 1, (
                f"leader 取消触发并发双飞：max_inflight={state['max_inflight']}（预期严格为 1）"
            )
            assert state["calls"] == 1, (
                f"第一轮线程未结束即启动了第 {state['calls']} 轮排空"
            )

        # 4. 放行第一轮同步线程；follower 应顺利触发并完成第二轮后返回
        release_first.set()
        await asyncio.wait_for(follower, timeout=5.0)

        with lock:
            assert state["first_finished"] is True
            assert state["max_inflight"] == 1
            assert state["calls"] == 2

        # 5. 所有等待者与后台任务结束后，gate 必须从 WeakKeyDictionary 回收（零泄漏）
        gates = jt._INLINE_DRAIN_GATES.get(loop) or {}
        assert plan_run_id not in gates

    asyncio.run(scenario())


def test_inline_coalesced_all_waiters_cancelled_cleans_up_gate_after_thread_finishes(monkeypatch):
    """全部调用者都被取消时，后台在途线程完成后自动清理 gate，且期间新到达调用方不并发双飞。"""
    started_first = threading.Event()
    release_first = threading.Event()
    lock = threading.Lock()
    state = {"inflight": 0, "max_inflight": 0, "calls": 0}

    def fake_drain(plan_run_id: int) -> None:
        with lock:
            state["calls"] += 1
            call_no = state["calls"]
            state["inflight"] += 1
            state["max_inflight"] = max(state["max_inflight"], state["inflight"])
        try:
            if call_no == 1:
                started_first.set()
                assert release_first.wait(timeout=5.0)
        finally:
            with lock:
                state["inflight"] -= 1

    monkeypatch.setattr(prf, "drain_plan_run_aggregation_sync", fake_drain)

    async def scenario() -> None:
        plan_run_id = 461002
        loop = asyncio.get_running_loop()

        leader = asyncio.create_task(jt._drain_plan_run_inline_coalesced(plan_run_id))
        await asyncio.to_thread(started_first.wait, 5.0)
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader

        # 所有 waiter 均已退出，但后台线程仍在跑，gate 暂留防新来者双飞
        await asyncio.sleep(0.05)
        gates = jt._INLINE_DRAIN_GATES.get(loop) or {}
        assert plan_run_id in gates

        # 放行第一轮后台线程，等后台 task 的 finally 回收 gate
        release_first.set()
        for _ in range(50):
            if plan_run_id not in (jt._INLINE_DRAIN_GATES.get(loop) or {}):
                break
            await asyncio.sleep(0.02)
        assert plan_run_id not in (jt._INLINE_DRAIN_GATES.get(loop) or {})
        assert state["max_inflight"] == 1
        assert state["calls"] == 1

    asyncio.run(scenario())


def test_inline_coalesced_same_epoch_waiter_does_not_return_before_drain_finishes(monkeypatch):
    """同轮等待者（未取消）必须等到当前排空真正结束后才返回，并在 leader 被取消且异常时仍不死锁。"""
    started = threading.Event()
    release = threading.Event()

    def fake_drain_raises(plan_run_id: int) -> None:
        started.set()
        assert release.wait(timeout=5.0)
        raise RuntimeError("simulated transient drain failure")

    monkeypatch.setattr(prf, "drain_plan_run_aggregation_sync", fake_drain_raises)

    async def scenario() -> None:
        plan_run_id = 461003
        loop = asyncio.get_running_loop()

        # 先造一个在途 leader，立刻取消它，再放行让后台线程抛异常
        leader = asyncio.create_task(jt._drain_plan_run_inline_coalesced(plan_run_id))
        await asyncio.to_thread(started.wait, 5.0)
        follower = asyncio.create_task(jt._drain_plan_run_inline_coalesced(plan_run_id))
        await asyncio.sleep(0.05)

        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader

        release.set()
        # 异常被记录并正常推进 epoch，follower 不得死锁也不得外溢异常
        await asyncio.wait_for(follower, timeout=5.0)
        assert plan_run_id not in (jt._INLINE_DRAIN_GATES.get(loop) or {})

    asyncio.run(scenario())
