"""Reconcile a rejected patrol heartbeat on the original worker only (#4578)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class PatrolStop(Enum):
    FENCED = auto()
    ABORT = auto()
    FORCE_ABORT = auto()


Retry = Callable[[], bool]
HeartbeatRecovery = Callable[[int, str, Retry], Optional[PatrolStop]]


@dataclass(frozen=True)
class PatrolWorker:
    job_id: int
    device_id: int
    device_serial: str
    fencing_token: str = field(repr=False)
    stopped: Callable[[], Optional[PatrolStop]]


def build_patrol_job_not_running_handler(
    *,
    api_url: str,
    host_id: str,
    agent_instance_id: str,
    boot_id: str,
    local_db: Any,
    lease_renewer: Any,
) -> Callable[[PatrolWorker, Retry], Optional[PatrolStop]]:
    """One attempt per job. Never submit a RESUME from the running thread."""
    attempted: set[int] = set()
    lock = threading.Lock()

    def handler(worker: PatrolWorker, retry: Retry) -> Optional[PatrolStop]:
        from .api_client import sync_recovery

        job_id = worker.job_id
        with lock:
            if job_id in attempted:
                logger.warning("patrol_recovery_skip_duplicate job=%d", job_id)
                return PatrolStop.FENCED
            attempted.add(job_id)

        if not all(
            (
                host_id,
                agent_instance_id,
                boot_id,
                worker.device_id,
                worker.device_serial,
                worker.fencing_token,
            )
        ):
            return PatrolStop.FENCED
        entry = dict(
            job_id=job_id,
            device_id=worker.device_id,
            device_serial=worker.device_serial,
            fencing_token=worker.fencing_token,
        )

        def stopped() -> Optional[PatrolStop]:
            # Include acknowledged terminal facts. The pending outbox alone is insufficient.
            if local_db.has_terminal_fact(job_id):
                return PatrolStop.FENCED
            rows = [j for j in local_db.get_active_jobs() if j["job_id"] == job_id]
            if rows != [entry] or lease_renewer.get_fencing_token(job_id) != worker.fencing_token:
                return PatrolStop.FENCED
            return worker.stopped()

        if stop := stopped():
            return stop

        # A batch success, a different job's action or an outbox NOOP is not authority
        # to continue. Startup/periodic sync still owns dispatch and outbox draining.
        logger.info("patrol_recovery_sync_triggered job=%d", job_id)
        response = sync_recovery(
            api_url,
            host_id,
            agent_instance_id,
            boot_id,
            active_jobs=[entry],
            pending_outbox=[],
        )
        if not isinstance(response, dict) or response.get("outbox_actions", []) != []:
            return PatrolStop.FENCED
        actions = response.get("actions")
        if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
            return PatrolStop.FENCED
        action = actions[0]
        if (
            type(action.get("job_id")) is not int
            or type(action.get("device_id")) is not int
            or any(action.get(key) != value for key, value in entry.items())
        ):
            return PatrolStop.FENCED

        stop = stopped()
        if stop in (PatrolStop.FENCED, PatrolStop.FORCE_ABORT):
            return stop
        if action.get("action") == "ABORT_LOCAL" and action.get("reason") == "abort_requested":
            force = (action.get("job_payload") or {}).get("force", False)
            logger.info("patrol_recovery_decision job=%d action=ABORT_LOCAL", job_id)
            return PatrolStop.FORCE_ABORT if force else PatrolStop.ABORT
        if (
            action.get("action") != "NOOP"
            or action.get("reason") != "same_instance_worker_already_owned"
        ):
            return PatrolStop.FENCED
        logger.info("patrol_recovery_decision job=%d action=NOOP", job_id)
        if stop:
            return stop

        # JOB_NOT_RUNNING is issued before the counter update or after its rollback.
        # Re-submit that exact delta once. An ambiguous response must never be retried.
        if not retry():
            return PatrolStop.FENCED
        return stopped()

    return handler
