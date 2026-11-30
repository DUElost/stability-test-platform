"""Bounded jitter helpers for Agent periodic loops and reconnect backoff (#4259).

Why:
- On control-plane restart or fleet-wide startup, Agent hosts reconnect within
  a narrow window and lock-step periodic RPCs (lease renewal, coordinator
  heartbeat, periodic recovery sync, host heartbeat), repeatedly slamming the
  control-plane ``async_engine`` QueuePool in synchronized waves.
- Symmetric jitter spreads phase-locked ticks without drifting average cadence;
  reconnect jitter spreads thundering-herd reconnects over several seconds.
"""

from __future__ import annotations

import random
from typing import Optional


def jittered_interval(
    base_seconds: float,
    *,
    ratio: float = 0.15,
    min_seconds: Optional[float] = None,
    max_seconds: Optional[float] = None,
) -> float:
    """Return ``base_seconds`` perturbed uniformly by ``±(base_seconds * ratio)``.

    Defaults ``min_seconds`` to ``min(1.0, base_seconds * 0.5)`` so real intervals
    stay >= 1s while sub-second unit test intervals remain fast.
    """
    base = float(base_seconds)
    floor = float(min_seconds) if min_seconds is not None else min(1.0, max(base * 0.5, 0.0))
    if base <= 0:
        return floor
    r = max(float(ratio), 0.0)
    delta = base * r
    val = base + random.uniform(-delta, delta) if delta > 0 else base
    if val < floor:
        val = floor
    if max_seconds is not None and val > max_seconds:
        val = float(max_seconds)
    return val


def reconnect_backoff_with_jitter(
    backoff_seconds: float,
    *,
    max_extra_seconds: float = 4.0,
) -> float:
    """Add bounded positive jitter to Socket.IO reconnect delay (#4259).

    Prevents all Agent hosts from reconnecting and firing ``recovery/sync``
    inside the same 1-second window after a control-plane restart.
    """
    base = max(float(backoff_seconds), 0.0)
    extra_cap = max(float(max_extra_seconds), 0.0)
    return base + random.uniform(0.0, extra_cap)
