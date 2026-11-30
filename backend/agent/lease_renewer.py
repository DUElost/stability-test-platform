"""DeviceLease 续租器 —— 后台线程定期续期活跃 Job 的 device lease。

提取自 backend.agent.main，供 main.py barrel re-export。

ADR-0019 Phase 3b: LockRenewalManager 重命名为 LeaseRenewer，补齐 409 清理闭环，
统一结构化日志，明确 renew_interval < lease_ttl/2 配置关系。
"""

import logging
import os
import threading
from typing import Any, Callable, Dict, Optional, Set

import requests

from .jitter import jittered_interval
from .settings import get_lease_settings

logger = logging.getLogger(__name__)


class LeaseRenewer:
    """DeviceLease 续租器 —— 后台线程定期续期活跃 Job 的 device lease."""

    def __init__(
        self,
        api_url: str,
        active_jobs_lock: threading.Lock,
        active_job_ids: Set[int],
        lock_renewal_stop_event: threading.Event,
        agent_instance_id: str = "",  # ADR-0019 Phase 3a
        on_lease_lost: Optional[Callable[[int, Optional[int]], None]] = None,  # Phase 3b
        host_id: str = "",
        coordinator: Any = None,  # ADR-0026 Step 5b: per-job execution_state snapshots
    ):
        self._api_url = api_url
        self._jobs_lock = active_jobs_lock
        self._job_ids = active_job_ids
        self._stop_event = lock_renewal_stop_event
        self._thread: Optional[threading.Thread] = None
        self._agent_secret = os.getenv("AGENT_SECRET", "")  # 凭据保持裸读（ADR-0042 D5 边界）
        # 续约旋钮来自分域 Settings（ADR-0042 P1 试点）；钳制语义保持在调用点。
        _lease_settings = get_lease_settings()
        self._post_retries = max(int(_lease_settings.agent_post_retries), 1)
        self._post_retry_base_delay = float(_lease_settings.agent_post_retry_base_delay)
        self._renewal_interval = int(_lease_settings.agent_lock_renewal_interval)
        self._fencing_tokens: Dict[int, str] = {}  # ADR-0019 Phase 2b
        self._local_worker_tokens: Dict[int, str] = {}
        self._device_ids: Dict[int, int] = {}      # Phase 3b: job_id → device_id
        self._agent_instance_id = agent_instance_id
        self._on_lease_lost = on_lease_lost
        self._host_id = host_id
        self._coordinator = coordinator  # ADR-0026 Step 5b
        # One batch request renews the whole host per tick (P0 scale reduction).
        # Chunked so a large host stays under the backend's per-request cap.
        self._batch_chunk = max(int(_lease_settings.agent_lease_extend_batch_chunk), 1)

        # Phase 3b: validate renew_interval < lease_ttl / 2
        lease_ttl_env = int(_lease_settings.agent_lease_ttl)
        self._lease_ttl = lease_ttl_env
        if self._renewal_interval >= lease_ttl_env / 2:
            logger.warning("lease_renewal_interval_too_long", extra={
                "agent_instance_id": self._agent_instance_id,
                "renewal_interval": self._renewal_interval,
                "lease_ttl": lease_ttl_env,
                "required_max": lease_ttl_env / 2,
                "reason": "renewal_interval should be < lease_ttl/2 to ensure at least one renewal before expiration",
            })

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._renewal_loop, daemon=True)
        self._thread.start()
        logger.info("lease_renewer_thread_started", extra={
            "agent_instance_id": self._agent_instance_id,
        })

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        logger.info("lease_renewer_thread_stopped", extra={
            "agent_instance_id": self._agent_instance_id,
        })

    def _next_wait_seconds(self) -> float:
        """Jitter renewal wait within ±15% while staying strictly below lease_ttl/2 (#4259)."""
        lease_ttl = getattr(self, "_lease_ttl", 0)
        cap = max(1.0, lease_ttl / 2.0 - 1.0) if lease_ttl > 2 else None
        return jittered_interval(self._renewal_interval, max_seconds=cap)

    def _renewal_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._jobs_lock:
                # ADR-0019 Phase 3b 审计 #4: fencing_token 与 _active_job_ids 一致性 watchdog。
                # Why: 异常路径若漏调 _deregister_active_job,token 会残留导致死租约持续续期。
                # How to apply: 每个 tick 开始前扫描差集,主动清理孤立 token。
                orphan_tokens = [
                    jid for jid in self._fencing_tokens
                    if jid not in self._job_ids
                ]
                for jid in orphan_tokens:
                    device_id = self._device_ids.pop(jid, None)
                    self._fencing_tokens.pop(jid, None)
                    self._local_worker_tokens.pop(jid, None)
                    logger.warning("lease_renewer_orphan_token_purged", extra={
                        "agent_instance_id": self._agent_instance_id,
                        "job_id": jid,
                        "device_id": device_id,
                        "reason": "token_held_without_active_job_id",
                    })
                token_jobs = list(self._fencing_tokens.keys())

            if not token_jobs:
                self._stop_event.wait(self._next_wait_seconds())
                continue

            if not self._host_id:
                # Batch renewal is host-scoped; without host identity there is
                # no renewal path (misconfiguration — surfaced, not hidden).
                logger.error("lease_renewal_missing_host_id", extra={
                    "agent_instance_id": self._agent_instance_id,
                    "active_jobs": len(token_jobs),
                })
                self._stop_event.wait(self._next_wait_seconds())
                continue

            try:
                self._extend_batch(token_jobs)
            except Exception as e:
                logger.warning("lease_renewal_batch_tick_failed", extra={
                    "agent_instance_id": self._agent_instance_id,
                    "error": str(e),
                })

            self._stop_event.wait(self._next_wait_seconds())

    def set_fencing_token(
        self,
        job_id: int,
        token: str,
        device_id: Optional[int] = None,
        local_worker_token: str = "",
    ) -> None:
        """Store fencing_token and device_id for a job.

        ADR-0019 Phase 2b: token storage.
        Phase 3b: added device_id tracking.
        """
        effective_worker_token = local_worker_token or token
        with self._jobs_lock:
            self._fencing_tokens[job_id] = token
            self._local_worker_tokens[job_id] = effective_worker_token
            if device_id is not None:
                self._device_ids[job_id] = device_id
            else:
                self._device_ids.pop(job_id, None)  # 防 job_id 异常复用时残留旧 device_id

    def get_fencing_token(self, job_id: int) -> Optional[str]:
        """Read the job's lease token without changing worker ownership."""
        with self._jobs_lock:
            return self._fencing_tokens.get(job_id)

    def clear_fencing_token(self, job_id: int) -> Optional[int]:
        """Remove fencing_token and device_id for a job. Returns the device_id if any.

        ADR-0019 Phase 2b: token removal.
        Phase 3b: returns device_id for clean _active_device_ids removal.
        """
        with self._jobs_lock:
            self._fencing_tokens.pop(job_id, None)
            self._local_worker_tokens.pop(job_id, None)
            return self._device_ids.pop(job_id, None)

    def clear_fencing_token_if_current(
        self,
        job_id: int,
        token: str,
        local_worker_token: str = "",
    ) -> Optional[int]:
        """Remove token only when it still matches the current active token.

        Empty token means unconditional clear for explicit local cleanup paths
        such as control abort / submit failure before worker fully starts.
        """
        with self._jobs_lock:
            current = self._fencing_tokens.get(job_id)
            current_worker = self._local_worker_tokens.get(job_id, current or "")
            expected_worker = local_worker_token or token
            if token and current and current != token:
                return None
            if expected_worker and current_worker and current_worker != expected_worker:
                return None
            self._fencing_tokens.pop(job_id, None)
            self._local_worker_tokens.pop(job_id, None)
            return self._device_ids.pop(job_id, None)

    def _handle_lease_lost(self, job_id: int, token: str, *, reason: str, status_code) -> None:
        """Definitive lease loss for *job_id* (409 token rejected / 404 gone /
        batch stale_token / lease_missing / job_not_running).

        Shared by the per-job and batch renewal paths. The stale-token guard
        keeps a superseded worker's loss from tearing down a freshly re-claimed
        job that reused the same job_id under a rotated token.
        """
        with self._jobs_lock:
            current = self._fencing_tokens.get(job_id)
            if token and current and current != token:
                logger.info("lease_lost_stale_token_ignored", extra={
                    "agent_instance_id": self._agent_instance_id,
                    "job_id": job_id,
                    "status_code": status_code,
                })
                return
            self._job_ids.discard(job_id)
            self._fencing_tokens.pop(job_id, None)
            self._local_worker_tokens.pop(job_id, None)
            device_id = self._device_ids.pop(job_id, None)
        if self._on_lease_lost:
            self._on_lease_lost(job_id, device_id)
        logger.warning("lease_lost", extra={
            "agent_instance_id": self._agent_instance_id,
            "job_id": job_id,
            "status_code": status_code,
            "reason": reason,
        })

    # Batch outcomes that mean "this Agent no longer owns the job" — mirror the
    # per-job 409/404 teardown. ``lease_missing`` is included: a running job with
    # no ACTIVE lease has been reconciled away and must not keep renewing.
    _BATCH_LOST_STATUSES = {"stale_token", "job_not_running", "lease_missing"}

    def _extend_batch(self, job_ids: list) -> None:
        """Renew all of this host's leases in one request (chunked).

        Snapshots each job's token under the lock so the request reflects the
        token the loop intended to renew; per-item results are dispatched to
        ``_handle_lease_lost`` (which re-checks the token before teardown, so a
        concurrent re-claim is not clobbered). Network/5xx errors leave state
        intact — the next tick retries, exactly like the per-job path.
        """
        url = f"{self._api_url}/api/v1/agent/leases/extend-batch"
        headers = {"X-Agent-Secret": self._agent_secret} if self._agent_secret else {}

        for start in range(0, len(job_ids), self._batch_chunk):
            if self._stop_event.is_set():
                return
            chunk = job_ids[start:start + self._batch_chunk]
            with self._jobs_lock:
                leases = [
                    {"job_id": jid, "fencing_token": self._fencing_tokens[jid]}
                    for jid in chunk
                    if jid in self._fencing_tokens
                ]
            if not leases:
                continue
            # ADR-0026 Step 5b: enrich with per-job signals from coordinator
            if self._coordinator is not None:
                for item in leases:
                    jv = self._coordinator.register_job(item["job_id"])
                    snap = jv.snapshot()
                    if snap.get("disarm_evidence"):
                        item["disarm_evidence"] = snap["disarm_evidence"]
                    if snap.get("execution_state"):
                        item["execution_state"] = snap["execution_state"]
                        item["progress_marker"] = {}
                        if snap.get("last_progress_at"):
                            item["progress_marker"]["last_progress_at"] = snap[
                                "last_progress_at"
                            ]
            sent_tokens = {item["job_id"]: item["fencing_token"] for item in leases}

            try:
                resp = requests.post(
                    url,
                    json={
                        "host_id": self._host_id,
                        "agent_instance_id": self._agent_instance_id,
                        "leases": leases,
                    },
                    headers=headers,
                    timeout=15,
                )
                if resp.status_code in (404, 405):
                    # #291: no per-job fallback. A missing batch endpoint means
                    # an Agent/backend version mismatch — surface it and retry
                    # next tick; lease state stays intact.
                    logger.error("lease_extend_batch_endpoint_missing", extra={
                        "agent_instance_id": self._agent_instance_id,
                        "status_code": resp.status_code,
                    })
                    return
                resp.raise_for_status()
                payload = resp.json()
            except Exception as e:
                logger.warning("lease_extend_batch_http_error", extra={
                    "agent_instance_id": self._agent_instance_id,
                    "chunk_size": len(leases),
                    "error": str(e),
                })
                continue  # leave state intact; next tick retries

            data = payload.get("data") if isinstance(payload, dict) else None
            results = (data or {}).get("results", []) if isinstance(data, dict) else []
            for item in results:
                jid = item.get("job_id")
                status = item.get("status")
                if jid is None:
                    continue
                if status == "renewed":
                    logger.info("lease_extended", extra={
                        "agent_instance_id": self._agent_instance_id,
                        "job_id": jid,
                        "expires_at": item.get("expires_at"),
                    })
                elif status in self._BATCH_LOST_STATUSES:
                    self._handle_lease_lost(
                        jid, sent_tokens.get(jid, ""),
                        reason=f"batch_{status}", status_code=status,
                    )
