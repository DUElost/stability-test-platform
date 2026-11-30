"""Control-plane DB overload and startup disruption window tracker (#4253).

Tracks monotonic timestamps for events during which healthy Agents cannot reach
or persist heartbeats to the control plane:
  - SQLAlchemy QueuePool checkout failures (``timeout`` / ``slots_exhausted``)
  - Terminal bulkhead rejections (``503 DB_OVERLOADED``)
  - Live APScheduler startup/restart reconnect window

``recycler`` consults this state to defer false ``patrol_stall`` / timeout
transitions while Agents recover and resume normal heartbeat cadence.
Never persisted and intentionally stays ``None`` in unit tests unless driven.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

_lock = threading.Lock()
_last_db_overload_mono: Optional[float] = None
_last_db_overload_source: Optional[str] = None
_scheduler_started_mono: Optional[float] = None


def record_db_overload(
    source: str = "db_pool_overload",
    *,
    now_mono: Optional[float] = None,
) -> None:
    """Record a control-plane DB overload event (monotonic clock)."""
    global _last_db_overload_mono, _last_db_overload_source
    ts = time.monotonic() if now_mono is None else float(now_mono)
    with _lock:
        if _last_db_overload_mono is None or ts >= _last_db_overload_mono:
            _last_db_overload_mono = ts
            _last_db_overload_source = source or "db_pool_overload"


def record_control_plane_scheduler_started(
    *,
    now_mono: Optional[float] = None,
) -> None:
    """Record live APScheduler startup for post-restart reconnect grace."""
    global _scheduler_started_mono
    ts = time.monotonic() if now_mono is None else float(now_mono)
    with _lock:
        _scheduler_started_mono = ts


def recent_liveness_disruption(
    *,
    now_mono: Optional[float] = None,
) -> Optional[tuple[float, str]]:
    """Return ``(age_seconds, source)`` for the most recent active disruption."""
    current = time.monotonic() if now_mono is None else float(now_mono)
    with _lock:
        overload_ts = _last_db_overload_mono
        overload_src = _last_db_overload_source or "db_pool_overload"
        started_ts = _scheduler_started_mono

    candidates: list[tuple[float, str]] = []
    if overload_ts is not None:
        candidates.append((max(0.0, current - overload_ts), overload_src))
    if started_ts is not None:
        candidates.append((max(0.0, current - started_ts), "control_plane_startup"))
    if not candidates:
        return None
    return min(candidates, key=lambda item: item[0])


def should_defer_liveness_check(
    grace_seconds: float,
    *,
    now_mono: Optional[float] = None,
) -> tuple[bool, Optional[float], Optional[str]]:
    """Return ``(defer, age_seconds, source)`` when a disruption is still within grace."""
    info = recent_liveness_disruption(now_mono=now_mono)
    if info is None:
        return False, None, None
    age, source = info
    return age < max(0.0, float(grace_seconds)), age, source


def reset_disruption_state_for_tests() -> None:
    """Clear process-local disruption state (tests only)."""
    global _last_db_overload_mono, _last_db_overload_source, _scheduler_started_mono
    with _lock:
        _last_db_overload_mono = None
        _last_db_overload_source = None
        _scheduler_started_mono = None
