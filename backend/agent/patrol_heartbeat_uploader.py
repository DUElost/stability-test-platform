"""ADR-0022 — Agent-side patrol heartbeat uploader.

Per-cycle patrol aggregate uploads.  Replaces the per-step step_trace
write path for the patrol stage (init/teardown stays unchanged).

Design choices:
- **Synchronous send**: every patrol cycle is at least 1s long; the
  heartbeat HTTP call (~10ms typical, 5s worst) is cheap relative to
  the cycle and we need its ACK to read the pending ``manual_action``
  back from the server.  Returning the server response inline is much
  simpler than a polling loop.
- **No SQLite outbox**: GREATEST advances the cycle index, but success
  and failure deltas are additive. Never repeat a possibly committed POST.
- **Best-effort retries**: a failed POST logs and returns None; the
  next cycle retries naturally.  We do **not** block the patrol loop
  on network flakiness.
- **409 JOB_NOT_RUNNING**: only the same worker may retry the rejected
  heartbeat, once, after an explicit recovery decision (#4578).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional

import requests

from .patrol_recovery import HeartbeatRecovery, PatrolStop

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 10.0
_DEFAULT_BACKOFF_BASE = 60.0
_DEFAULT_BACKOFF_GROWTH = 2.0
_DEFAULT_BACKOFF_MAX = 3600.0

# Sentinel returned to pipeline_engine when backend rejects heartbeat because
# the job is no longer RUNNING (recycler/reconciler race).
JOB_NOT_RUNNING_SENTINEL: Dict[str, bool] = {"_job_not_running": True}


def _extract_error_code(resp: requests.Response) -> Optional[str]:
    try:
        body = resp.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        return detail.get("code")
    return None


class PatrolHeartbeatUploader:
    """Lightweight per-call HTTP poster for patrol heartbeats.

    Stateless aside from API config; safe to share across patrol loops
    on different jobs.  Returned dict mirrors the server's
    ``PatrolHeartbeatOut`` schema: callers can read
    ``manual_action`` to short-circuit patrol or pre-empt sleep.

    On a rejected heartbeat only a verified recovery can permit another cycle.
    """

    def __init__(
        self,
        api_url: str,
        agent_secret: str = "",
        on_job_not_running: Optional[HeartbeatRecovery] = None,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._agent_secret = agent_secret
        self._on_job_not_running = on_job_not_running

    def send(
        self,
        *,
        job_id: int,
        fencing_token: str,
        cycle_index: int,
        success_delta: int = 0,
        failed_delta: int = 0,
        current_step: Optional[str] = None,
        current_failure_streak: int = 0,
        next_retry_at: Optional[datetime] = None,
        watcher_capability: Optional[str] = None,
        manual_action_observed: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Send one patrol heartbeat.  Returns the server's response dict
        (containing ``manual_action`` etc.), ``JOB_NOT_RUNNING_SENTINEL``
        when the job is no longer RUNNING, or None on transient failure.

        A 409 is a hard stop unless the original worker receives a fresh ACK
        after a job-specific decision. Ordinary transport failures return None.
        """
        url = f"{self._api_url}/api/v1/agent/jobs/{job_id}/patrol-heartbeat"
        headers: Dict[str, str] = {}
        if self._agent_secret:
            headers["X-Agent-Secret"] = self._agent_secret

        payload: Dict[str, Any] = {
            "fencing_token":          fencing_token,
            "cycle_index":            cycle_index,
            "success_delta":          success_delta,
            "failed_delta":           failed_delta,
            "current_failure_streak": current_failure_streak,
        }
        if current_step is not None:
            payload["current_step"] = current_step
        if next_retry_at is not None:
            payload["next_retry_at"] = next_retry_at.isoformat()
        if watcher_capability:
            payload["watcher_capability"] = watcher_capability
        if manual_action_observed:
            payload["manual_action_observed"] = manual_action_observed

        def post() -> requests.Response:
            return requests.post(url, json=payload, headers=headers, timeout=_TIMEOUT_SECONDS)

        attempted = False
        accepted = None

        def retry() -> bool:
            # This is a single HTTP call, never another send/recovery. A lost ACK
            # may already have committed the additive deltas on the server.
            nonlocal attempted, accepted
            if attempted:
                return False
            attempted = True
            reply = post()
            if reply.status_code != 200:
                logger.warning("patrol_retry_rejected job=%d cycle=%d status=%d",
                               job_id, cycle_index, reply.status_code)
                return False
            body = reply.json()
            data = body.get("data") if isinstance(body, dict) and not body.get("error") else None
            if (not isinstance(data, dict) or type(data.get("job_id")) is not int
                    or type(data.get("patrol_cycle_count")) is not int
                    or data.get("job_id") != job_id or data.get("patrol_cycle_count") != cycle_index):
                return False
            accepted = data
            return True

        try:
            resp = post()
        except requests.RequestException as exc:
            logger.warning(
                "patrol_heartbeat_post_failed job=%d cycle=%d err=%s",
                job_id, cycle_index, exc,
            )
            return None

        if resp.status_code == 409:
            code = _extract_error_code(resp)
            decision = PatrolStop.FENCED
            if code == "JOB_NOT_RUNNING":
                logger.warning(
                    "patrol_heartbeat_job_not_running job=%d cycle=%d",
                    job_id, cycle_index,
                )
                if self._on_job_not_running is not None:
                    try:
                        result = self._on_job_not_running(job_id, fencing_token, retry)
                        if accepted is not None and result is None:
                            return accepted
                        if isinstance(result, PatrolStop):
                            decision = result
                    except Exception:
                        logger.exception(
                            "patrol_heartbeat_on_job_not_running_failed job=%d",
                            job_id,
                        )
            else:
                logger.warning(
                    "patrol_heartbeat_lease_invalid job=%d cycle=%d status=409",
                    job_id, cycle_index,
                )
                return {"_lease_invalid": True, "_patrol_stop": decision}
            return dict(JOB_NOT_RUNNING_SENTINEL, _patrol_stop=decision)

        if resp.status_code >= 400:
            logger.warning(
                "patrol_heartbeat_rejected job=%d cycle=%d status=%d body=%s",
                job_id, cycle_index, resp.status_code,
                resp.text[:300] if resp.text else "",
            )
            return None

        try:
            body = resp.json()
        except ValueError:
            logger.warning(
                "patrol_heartbeat_response_not_json job=%d cycle=%d body=%s",
                job_id, cycle_index, resp.text[:200] if resp.text else "",
            )
            return None

        # Unwrap ApiResponse envelope: {"data": {...}, "error": null, ...}
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else None

    def poll_control(
        self,
        *,
        job_id: int,
        fencing_token: str,
        cycle_index: int,
        current_step: Optional[str] = None,
        current_failure_streak: int = 0,
        next_retry_at: Optional[datetime] = None,
        watcher_capability: Optional[str] = None,
        manual_action_observed: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Poll/ACK controls during a long backoff without changing counters."""
        return self.send(
            job_id=job_id,
            fencing_token=fencing_token,
            cycle_index=cycle_index,
            success_delta=0,
            failed_delta=0,
            current_step=current_step,
            current_failure_streak=current_failure_streak,
            next_retry_at=next_retry_at,
            watcher_capability=watcher_capability,
            manual_action_observed=manual_action_observed,
        )


def compute_backoff_seconds(
    streak: int,
    *,
    base_seconds: float = _DEFAULT_BACKOFF_BASE,
    growth_factor: float = _DEFAULT_BACKOFF_GROWTH,
    max_seconds: float = _DEFAULT_BACKOFF_MAX,
) -> float:
    """ADR-0022 D4: ``min(base * growth^max(0, streak-2), max)``.

    streak 1-2 → base (no extra wait).
    streak 3   → base * growth (5min by default).
    streak 7+  → max (1h by default).

    Caller is responsible for handling streak == 0 (no backoff needed).
    """
    if streak <= 0:
        return 0.0
    if streak <= 2:
        return base_seconds
    raw = base_seconds * (growth_factor ** (streak - 2))
    return min(raw, max_seconds)
