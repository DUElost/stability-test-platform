"""#4469：UnisocUniviewReconciler 退出前有界末次补扫与 extra 摘要透传测试。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

from backend.agent.aee.collectors.unisoc import UnisocPlatformCollector
from backend.agent.aee.unisoc_reconciler import UnisocUniviewReconciler


_UVLO_INFO = (
    '{"sn":"SER183","software_version":"trunk-16-261205V406"}\n'
    '{"event_id":"103000002","event_type":"FAULT","event_level":"GENERAL","event_name":"Boot Category"}\n'
    '{"kick_datetime":"2026-12-11_22:30:20.824","event_time":1796999420824,'
    '"reboot_reason":"uvlo pwroff","pwroff_reason":"uvlo pwroff","reboot_reason":"Sudden momentary power loss"}\n'
)


def test_request_final_sweep_interrupts_long_sleep_and_emits_late_event(tmp_path: Path):
    """即使处于 180s baseline 休眠期，退出前 request_final_sweep 必须立刻补扫并落盘摘要。"""
    tick_calls = 0
    first_tick_done = threading.Event()
    emitted_signals: list[dict] = []

    def fake_prepare(**kwargs):
        env = {"seq_no": 1, "extra": dict(kwargs.get("extra") or {})}
        emitted_signals.append(env)
        return 1, env

    emitter = MagicMock()
    emitter.prepare.side_effect = fake_prepare

    event_ready = threading.Event()

    def fake_shell(cmd: str, _timeout: int) -> str:
        nonlocal tick_calls
        if "ls -l" in cmd:
            if not event_ready.is_set():
                return "__STP_RC__:0\n"
            return "drwxrwxrwx 2 root root 4096 2026-12-11 22:30 Reboot.103000002\n__STP_RC__:0\n"
        if "unievent_info" in cmd:
            return "/data/ylog/uniview_exception/Reboot.103000002/unievent_info\n"
        if "du -sk" in cmd:
            return "12\t/data/ylog/uniview_exception/Reboot.103000002\n"
        return ""

    def fake_pull(_remote: str, local: str, _timeout: int) -> bool:
        p = Path(local)
        p.mkdir(parents=True, exist_ok=True)
        (p / "unievent_info").write_text(_UVLO_INFO, encoding="utf-8")
        return True

    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=None,
        serial="SER183",
        job_id=215358,
        host_id="h1",
        local_root=tmp_path,
        run_date_stamp="1211",
        baseline_interval_seconds=180.0,
        platform_collector=UnisocPlatformCollector(),
        shell_fn=fake_shell,
        pull_fn=fake_pull,
    )
    orig_tick = rec.tick_once

    def wrapped_tick() -> int:
        nonlocal tick_calls
        tick_calls += 1
        res = orig_tick()
        first_tick_done.set()
        return res

    rec.tick_once = wrapped_tick  # type: ignore[method-assign]

    rec.start()
    try:
        assert first_tick_done.wait(timeout=3.0)
        assert tick_calls == 1
        assert len(emitted_signals) == 0

        # 模拟 Job 失败前 1 秒设备刚写入 Reboot.103000002（正常需等 180s）
        event_ready.set()
        t0 = time.monotonic()
        completed = rec.request_final_sweep(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert completed is True
        assert elapsed < 2.5
        assert tick_calls == 2
        assert len(emitted_signals) == 1
        extra = emitted_signals[0]["extra"]
        assert extra["pwroff_reason"] == "uvlo pwroff"
        assert extra["hint_category"] == "environment_power"
        assert "低电欠压断电" in extra["event_summary"]
    finally:
        rec.stop(timeout=2.0)


def test_request_final_sweep_returns_false_when_not_started(tmp_path: Path):
    rec = UnisocUniviewReconciler(
        signal_emitter=MagicMock(),
        state_store=None,
        serial="SER000",
        job_id=1,
        host_id="h1",
        local_root=tmp_path,
    )
    assert rec.request_final_sweep(timeout=0.5) is False
