"""Unit tests for #4259 Agent periodic loop and reconnect jitter."""

from __future__ import annotations

import threading

from backend.agent.jitter import jittered_interval, reconnect_backoff_with_jitter
from backend.agent.lease_renewer import LeaseRenewer


def test_jittered_interval_stays_within_bounds() -> None:
    samples = [jittered_interval(60.0, ratio=0.15) for _ in range(200)]
    assert all(51.0 <= s <= 69.0 for s in samples)
    assert len(set(round(s, 4) for s in samples)) > 10


def test_jittered_interval_respects_max_seconds() -> None:
    samples = [jittered_interval(120.0, ratio=0.15, max_seconds=125.0) for _ in range(100)]
    assert all(102.0 <= s <= 125.0 for s in samples)


def test_reconnect_backoff_with_jitter_spreads_delay() -> None:
    samples = [reconnect_backoff_with_jitter(1.0, max_extra_seconds=4.0) for _ in range(200)]
    assert all(1.0 <= s <= 5.0 for s in samples)
    assert len(set(round(s, 4) for s in samples)) > 10


def test_lease_renewer_next_wait_respects_half_ttl_cap() -> None:
    renewer = LeaseRenewer(
        api_url="http://127.0.0.1:8000",
        active_jobs_lock=threading.Lock(),
        active_job_ids=set(),
        lock_renewal_stop_event=threading.Event(),
        host_id="test-host",
    )
    renewer._renewal_interval = 120
    renewer._lease_ttl = 260  # half = 130, cap = 129.0
    waits = [renewer._next_wait_seconds() for _ in range(100)]
    assert all(102.0 <= w <= 129.0 for w in waits)
