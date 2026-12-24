"""Host-level AEE extraction & bugreport concurrency (#740, #4521).

Each JobSession runs its own Reconciler thread; without a process-wide gate,
20+ devices crashing together hammer mechanical HDD with concurrent
``adb pull`` / mobilelog writes. EventUploader already limits upload
concurrency; this module mirrors that for the edge pull path, and separates
phone-side ``adb bugreport`` dumpstate waits into ``host_bugreport_slot`` so
a 60–120s dumpstate never stalls other devices' fast ``.dbg`` pulls (#4521).
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Iterator, Optional

logger = logging.getLogger(__name__)

_DEFAULT_MAX_CONCURRENT_PULLS = 2
_DEFAULT_MAX_CONCURRENT_BUGREPORTS = 2

_lock = threading.Lock()
_sem: Optional[threading.Semaphore] = None
_limit: int = _DEFAULT_MAX_CONCURRENT_PULLS
_bugreport_sem: Optional[threading.Semaphore] = None
_bugreport_limit: int = _DEFAULT_MAX_CONCURRENT_BUGREPORTS


def _parse_positive_limit(raw_value: Optional[str], default: int, log_prefix: str) -> int:
    raw = (raw_value or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "%s_invalid_limit value=%r falling back to %d",
            log_prefix, raw, default,
        )
        return default
    if value < 1:
        logger.warning(
            "%s_non_positive value=%r falling back to %d",
            log_prefix, raw, default,
        )
        return default
    return value


def _parse_limit() -> int:
    return _parse_positive_limit(
        os.getenv("STP_AEE_MAX_CONCURRENT_PULLS"),
        _DEFAULT_MAX_CONCURRENT_PULLS,
        "aee_extraction_slot",
    )


def _parse_bugreport_limit() -> int:
    return _parse_positive_limit(
        os.getenv("STP_AEE_MAX_CONCURRENT_BUGREPORTS"),
        _DEFAULT_MAX_CONCURRENT_BUGREPORTS,
        "aee_bugreport_slot",
    )


def get_extraction_limit() -> int:
    """Current configured host-level pull concurrency (lazy-init)."""
    _ensure_sem()
    return _limit


def get_bugreport_limit() -> int:
    """Current configured host-level adb bugreport concurrency (lazy-init)."""
    _ensure_bugreport_sem()
    return _bugreport_limit


def _ensure_sem() -> threading.Semaphore:
    global _sem, _limit
    with _lock:
        if _sem is None:
            _limit = _parse_limit()
            _sem = threading.Semaphore(_limit)
            logger.info("aee_extraction_slot_initialized limit=%d", _limit)
        return _sem


def _ensure_bugreport_sem() -> threading.Semaphore:
    global _bugreport_sem, _bugreport_limit
    with _lock:
        if _bugreport_sem is None:
            _bugreport_limit = _parse_bugreport_limit()
            _bugreport_sem = threading.Semaphore(_bugreport_limit)
            logger.info("aee_bugreport_slot_initialized limit=%d", _bugreport_limit)
        return _bugreport_sem


def reset_extraction_slot_for_tests() -> None:
    """Drop the process semaphores so the next acquire re-reads env."""
    global _sem, _limit, _bugreport_sem, _bugreport_limit
    with _lock:
        _sem = None
        _limit = _DEFAULT_MAX_CONCURRENT_PULLS
        _bugreport_sem = None
        _bugreport_limit = _DEFAULT_MAX_CONCURRENT_BUGREPORTS


@contextmanager
def host_extraction_slot(*, purpose: str = "pull") -> Iterator[None]:
    """Acquire a host-wide AEE extraction slot (blocking).

    Hold across ``adb pull`` and correlated mobilelog HDD writes so
    concurrent devices queue instead of thrashing the HDD.
    """
    sem = _ensure_sem()
    logger.debug("aee_extraction_slot_wait purpose=%s limit=%d", purpose, _limit)
    sem.acquire()
    logger.debug("aee_extraction_slot_acquired purpose=%s", purpose)
    try:
        yield
    finally:
        sem.release()
        logger.debug("aee_extraction_slot_released purpose=%s", purpose)


@contextmanager
def host_bugreport_slot(*, purpose: str = "bugreport") -> Iterator[None]:
    """Acquire a host-wide ``adb bugreport`` slot (blocking, #4521).

    Separated from ``host_extraction_slot`` so phone-side ``dumpstate`` waits
    (60–120s) do not stall other devices' fast ``.dbg`` pulls.
    """
    sem = _ensure_bugreport_sem()
    logger.debug("aee_bugreport_slot_wait purpose=%s limit=%d", purpose, _bugreport_limit)
    sem.acquire()
    logger.debug("aee_bugreport_slot_acquired purpose=%s", purpose)
    try:
        yield
    finally:
        sem.release()
        logger.debug("aee_bugreport_slot_released purpose=%s", purpose)


__all__ = [
    "get_bugreport_limit",
    "get_extraction_limit",
    "host_bugreport_slot",
    "host_extraction_slot",
    "reset_extraction_slot_for_tests",
]
