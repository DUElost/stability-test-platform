"""Agent-side atomic_commit critical-section gate (ADR-0065 / B12 U5 / #4206).

Owns:
- single-process mutex arbitration of ``abort`` vs ``enter``
- Unix-domain-socket ``enter → grant/deny`` / ``exit`` IPC for scripts
- control-plane finishing-guard handshake client
- ≤15s liveness heartbeat after grant (absolute-period scheduling)
- per-``job_id`` terminal CAS for graceful shutdown

IPC protocol (line-delimited JSON over ``AF_UNIX`` stream socket):

- Script → Agent: ``{"op":"enter","request_id":...,"min_critical_section_seconds":N,
  "step_key":...,"step_timeout_seconds":N}``
- Agent → Script: ``{"op":"grant","request_id":...,"D_atomic":...}`` or
  ``{"op":"deny","request_id":...,"reason":...}``
- Script → Agent: ``{"op":"exit","request_id":...}``

Env: ``STP_CRITICAL_SECTION_SOCK`` + ``STP_CRITICAL_SECTION_REQUIRED=1``
(set by PipelineEngine when Job negotiated ``atomic_commit``).

Fail-closed: channel error / timeout / deny ⇒ script must not write hardware.
``grant_sent`` flips only after a successful UDS write; delivery-uncertain
write failures must not call cancel-pre-registration.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import requests

from .contracts.device_return import ONBOARDED
from .contracts.finishing_guard import (
    ATOMIC_LIVENESS_FRESH_SECONDS,
    FINISHING_KIND_ATOMIC_COMMIT,
    PRE_REG_GRACE_SECONDS,
)
from .contracts.vbus_flash import deferred_flash_init_prefix_len

logger = logging.getLogger(__name__)

# Local safety margin after activate_permit before delivering grant (seconds).
# Covers RTT + scheduling; must leave room inside the 60s liveness window.
LOCAL_GRANT_SAFETY_MARGIN_SECONDS = 15.0

# Script enter wait budget (fail-closed).
ENTER_HANDSHAKE_TIMEOUT_SECONDS = float(PRE_REG_GRACE_SECONDS)

# Liveness heartbeat interval after grant (ADR-0065 D4.18: ≤15s).
LIVENESS_HEARTBEAT_INTERVAL_SECONDS = 10.0

ENV_CRITICAL_SECTION_SOCK = "STP_CRITICAL_SECTION_SOCK"
ENV_CRITICAL_SECTION_REQUIRED = "STP_CRITICAL_SECTION_REQUIRED"

# U4b cancel-pre-registration non_delivery_reason vocabulary.
NON_DELIVERY_PRE_REGISTER_TIMEOUT = "pre_register_timeout"
NON_DELIVERY_ACTIVATE_TIMEOUT = "activate_timeout"
NON_DELIVERY_LOCAL_MARGIN = "local_margin_insufficient"
NON_DELIVERY_ABORTED_BEFORE_GRANT = "aborted_before_grant"
NON_DELIVERY_UDS_CLIENT_GONE = "uds_client_gone_before_grant"

# device_return init-check transient retry window (see device_return._RETRY_SECONDS).
_VBUS_RETURN_CHECK_RETRY_BUDGET_SECONDS = 30 * 60


# ── terminal CAS (D4.38–D4.41 / C10) ─────────────────────────────────────────


class TerminalCasRegistry:
    """Per-job single-winner terminal settlement slot."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed: dict[int, str] = {}

    def try_claim(self, job_id: int, claimant: str) -> bool:
        jid = int(job_id)
        with self._lock:
            existing = self._claimed.get(jid)
            if existing is None:
                self._claimed[jid] = claimant
                return True
            return existing == claimant

    def owner(self, job_id: int) -> Optional[str]:
        with self._lock:
            return self._claimed.get(int(job_id))

    def release(self, job_id: int, claimant: str) -> None:
        jid = int(job_id)
        with self._lock:
            if self._claimed.get(jid) == claimant:
                self._claimed.pop(jid, None)


_GLOBAL_TERMINAL_CAS = TerminalCasRegistry()


def terminal_cas() -> TerminalCasRegistry:
    return _GLOBAL_TERMINAL_CAS


# ── freeze helpers ───────────────────────────────────────────────────────────


def step_identity(step: Mapping[str, Any]) -> str:
    for key in ("step_key", "script_name", "step_id", "id"):
        value = step.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    action = step.get("action")
    if isinstance(action, str) and action.startswith("script:"):
        return action.split(":", 1)[1]
    return ""


def expand_vbus_return_check_members() -> list[dict[str, Any]]:
    """Expand real per-family return_check freeze members from device_return.

    Carries script name/version, step timeout and allowed retry budget so
    pre_register / D_atomic budgets match ADR-0063 D5.3 runtime probes.
    """
    members: list[dict[str, Any]] = []
    for family, spec in ONBOARDED.items():
        if not isinstance(spec, dict):
            continue
        if spec.get("init_check_enabled") is False:
            continue
        script = str(spec.get("disarm_script") or "").strip()
        version = str(spec.get("disarm_min_version") or "").strip()
        try:
            timeout_i = int(spec.get("disarm_budget_seconds") or 0)
        except (TypeError, ValueError):
            timeout_i = 0
        if not script:
            continue
        members.append({
            "step_key": f"return_check.{family}",
            "timeout_seconds": timeout_i,
            "source": "vbus_return_check",
            "script_name": script,
            "script_version": version,
            "allow_retry_budget_seconds": int(_VBUS_RETURN_CHECK_RETRY_BUDGET_SECONDS),
            "family": family,
        })
    return members


def build_atomic_group_frozen(
    init_steps: list[Any],
    *,
    return_check_timeout_seconds: int = 600,
) -> list[dict[str, Any]]:
    """Build ordered second-layer freeze list for pre_register.

    Static ``atomic_group`` members from init, with real VBUS/deferred-flash
    ``return_check.<family>`` members inserted after the deferred flash prefix
    (ADR-0063 D5.3). ``return_check_timeout_seconds`` is only a fallback when
    ONBOARDED yields no enabled families.
    """
    del return_check_timeout_seconds  # kept for call-site compatibility
    steps = [s for s in init_steps if isinstance(s, dict) and s.get("enabled") is not False]
    atomic = [s for s in steps if s.get("atomic_group")]
    frozen: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _append(member: Mapping[str, Any]) -> None:
        key = str(member.get("step_key") or "").strip()
        if not key or key in seen:
            return
        seen.add(key)
        entry = dict(member)
        entry["step_key"] = key
        try:
            entry["timeout_seconds"] = int(entry.get("timeout_seconds") or 0)
        except (TypeError, ValueError):
            entry["timeout_seconds"] = 0
        frozen.append(entry)

    for step in atomic:
        _append({
            "step_key": step_identity(step),
            "timeout_seconds": step.get("timeout_seconds"),
            "source": "snapshot",
            "script_name": step_identity(step),
            "script_version": str(step.get("version") or ""),
            "skip_satisfies_delivery": bool(step.get("skip_satisfies_delivery") is True),
        })

    prefix = deferred_flash_init_prefix_len(steps)
    if prefix > 0:
        insert_at = 0
        prefix_keys = {step_identity(s) for s in steps[:prefix]}
        for i, member in enumerate(frozen):
            if member["step_key"] in prefix_keys:
                insert_at = i + 1
        for rc in expand_vbus_return_check_members():
            key = rc["step_key"]
            if key in seen:
                continue
            frozen.insert(insert_at, dict(rc))
            seen.add(key)
            insert_at += 1

    return frozen


def skipped_fails_atomic_delivery(
    step: Mapping[str, Any],
    *,
    skipped: bool,
    version_evidence: Optional[Mapping[str, Any]] = None,
) -> bool:
    """True when skipped=true must be treated as FAILED inside atomic_group.

    ``skip_satisfies_delivery=True`` is accepted only when concrete target-version
    evidence is present; otherwise fail closed.
    """
    if not skipped:
        return False
    if step.get("atomic_group") in (None, "", False):
        return False
    if step.get("skip_satisfies_delivery") is not True:
        return True
    evidence = version_evidence if isinstance(version_evidence, Mapping) else {}
    target = (
        evidence.get("target_version")
        or evidence.get("script_version")
        or evidence.get("version")
    )
    observed = (
        evidence.get("observed_version")
        or evidence.get("device_version")
        or evidence.get("current_version")
    )
    if not target or not observed:
        return True
    return str(target).strip() != str(observed).strip()


# ── HTTP client ──────────────────────────────────────────────────────────────


@dataclass
class FinishingGuardHttpClient:
    api_url: str
    agent_secret: str = ""
    host_id: str = ""
    boot_id: str = ""
    timeout_seconds: float = 10.0
    session_factory: Callable[[], Any] = field(default=requests.Session)

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.agent_secret:
            headers["x-agent-secret"] = self.agent_secret
        return headers

    def _url(self, job_id: int, suffix: str) -> str:
        base = (self.api_url or "").rstrip("/")
        return f"{base}/api/v1/agent/jobs/{int(job_id)}/finishing-guard/{suffix}"

    def pre_register(self, job_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        resp = self.session_factory().post(
            self._url(job_id, "pre-register"),
            json=dict(payload),
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        body = resp.json()
        return body.get("data", body) if isinstance(body, dict) else {}

    def activate_permit(
        self, job_id: int, payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        params = {"host_id": self.host_id} if self.host_id else {}
        resp = self.session_factory().post(
            self._url(job_id, "activate-permit"),
            params=params,
            json=dict(payload),
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        body = resp.json()
        return body.get("data", body) if isinstance(body, dict) else {}

    def cancel_pre_registration(
        self,
        job_id: int,
        request_id: str,
        *,
        permit_id: Optional[str] = None,
        step_id: Optional[str] = None,
        fencing_token: Optional[str] = None,
        grant_never_dispatched: bool = False,
        script_exited: bool = False,
        non_delivery_reason: Optional[str] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"request_id": request_id}
        if permit_id:
            payload["permit_id"] = permit_id
        if step_id:
            payload["step_id"] = step_id
        if fencing_token:
            payload["fencing_token"] = fencing_token
        if grant_never_dispatched:
            payload["grant_never_dispatched"] = True
        if script_exited:
            payload["script_exited"] = True
        if non_delivery_reason:
            payload["non_delivery_reason"] = non_delivery_reason
        resp = self.session_factory().post(
            self._url(job_id, "cancel-pre-registration"),
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        body = resp.json()
        return body.get("data", body) if isinstance(body, dict) else {}

    def heartbeat(
        self,
        job_id: int,
        *,
        request_id: str,
        progress_seq: Optional[int] = None,
        client_time: Optional[float] = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "request_id": request_id,
            "liveness": True,
            "client_time": client_time if client_time is not None else time.time(),
        }
        if progress_seq is not None:
            payload["progress_seq"] = progress_seq
        resp = self.session_factory().post(
            self._url(job_id, "heartbeat"),
            json=payload,
            headers=self._headers(),
            timeout=self.timeout_seconds,
        )
        resp.raise_for_status()
        body = resp.json()
        return body.get("data", body) if isinstance(body, dict) else {}


# ── arbitration + IPC ────────────────────────────────────────────────────────


@dataclass
class GrantDecision:
    granted: bool
    request_id: str
    reason: str = ""
    D_atomic: Optional[float] = None
    permit_id: Optional[str] = None
    # Authorized by control plane but not yet written to UDS.
    authorized: bool = False


class CriticalSectionGate:
    """Single mutex arbitration point for abort ↔ enter (ADR-0065 D3.21)."""

    def __init__(
        self,
        *,
        job_id: int,
        http: Optional[FinishingGuardHttpClient] = None,
        safety_margin_seconds: float = LOCAL_GRANT_SAFETY_MARGIN_SECONDS,
        now_fn: Callable[[], float] = time.time,
        lease_remaining_provider: Optional[Callable[[], Optional[float]]] = None,
        fencing_token: str = "",
    ) -> None:
        self.job_id = int(job_id)
        self._http = http
        self._safety = float(safety_margin_seconds)
        self._now = now_fn
        self._lease_remaining_provider = lease_remaining_provider
        self.fencing_token = fencing_token or ""
        self._lock = threading.RLock()
        self.abort_requested = False
        self.force_abort = False
        # Local protection state — flipped only after successful UDS grant write.
        self.granted = False
        self.grant_sent = False
        self._grant_dispatch_attempted = False
        self.hardware_exited = False
        self.request_id: Optional[str] = None
        self.permit_id: Optional[str] = None
        self.D_atomic: Optional[float] = None
        self.progress_seq = 0
        self.atomic_group_completed = False
        self.completed_during_abort_drain = False
        self._protection_released = False
        self._liveness_stop = threading.Event()
        self._liveness_thread: Optional[threading.Thread] = None
        self._sock_path: Optional[str] = None
        self._server_sock: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._accept_stop = threading.Event()
        self._frozen_members: list[dict[str, Any]] = []
        self._step_started_at: Optional[float] = None
        self._member_results: list[dict[str, Any]] = []
        self._pending_cancel: Optional[dict[str, Any]] = None
        self._authorized_pending: Optional[GrantDecision] = None

    # —— abort arbitration ——

    def signal_abort(self, *, force: bool = False) -> None:
        with self._lock:
            self.abort_requested = True
            if force:
                self.force_abort = True

    def should_protect_from_ordinary_kill(self) -> bool:
        with self._lock:
            return (
                self.granted
                and not self.force_abort
                and not self._protection_released
            )

    def should_skip_patrol_after_atomic(self) -> bool:
        with self._lock:
            return (
                self.granted
                and self.abort_requested
                and not self.force_abort
            )

    def release_protection(self) -> None:
        """Exit critical_section protection after natural atomic_group completion."""
        with self._lock:
            self._protection_released = True
        self.stop_liveness()

    # —— freeze / step bookkeeping ——

    def set_frozen_members(self, members: list[dict[str, Any]]) -> None:
        with self._lock:
            self._frozen_members = list(members)

    def frozen_members(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._frozen_members)

    def mark_step_started(self) -> None:
        with self._lock:
            self._step_started_at = self._now()

    def note_progress(self, seq: Optional[int] = None) -> int:
        with self._lock:
            if seq is not None and seq > self.progress_seq:
                self.progress_seq = int(seq)
            else:
                self.progress_seq += 1
            return self.progress_seq

    def record_member_result(
        self,
        *,
        step_key: str,
        success: bool,
        script_version: str = "",
        skipped: bool = False,
        skip_satisfies_delivery: bool = False,
        delivery_evidence: Optional[Mapping[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._member_results.append({
                "step_key": step_key,
                "success": bool(success),
                "script_version": script_version,
                "skipped": bool(skipped),
                "skip_satisfies_delivery": bool(skip_satisfies_delivery),
                "delivery_evidence": dict(delivery_evidence or {}),
            })

    def mark_atomic_group_completed(self, *, during_abort_drain: bool) -> None:
        with self._lock:
            self.atomic_group_completed = True
            if during_abort_drain:
                self.completed_during_abort_drain = True
        # Natural / drain completion must leave protection before later init/patrol.
        self.release_protection()

    def terminal_fields(self) -> dict[str, Any]:
        with self._lock:
            if not self.granted and not self.atomic_group_completed:
                return {}
            return {
                "atomic_group_completed": bool(self.atomic_group_completed),
                "completed_during_abort_drain": bool(self.completed_during_abort_drain),
                "finishing_kind": FINISHING_KIND_ATOMIC_COMMIT,
                "abort_mode": (
                    "force" if self.force_abort
                    else ("graceful" if self.abort_requested else "none")
                ),
                "atomic_group_evidence": {
                    "request_id": self.request_id,
                    "frozen": list(self._frozen_members),
                    "members": list(self._member_results),
                    "hardware_exited": self.hardware_exited,
                    "protection_released": self._protection_released,
                    "grant_sent": self.grant_sent,
                },
            }

    # —— enter handshake ——

    def handle_enter(
        self,
        *,
        request_id: Optional[str] = None,
        min_critical_section_seconds: int = 0,
        step_key: str = "",
        step_timeout_seconds: Optional[int] = None,
        atomic_group_frozen: Optional[list[dict[str, Any]]] = None,
    ) -> GrantDecision:
        rid = (request_id or "").strip() or str(uuid.uuid4())
        with self._lock:
            if self.force_abort or self.abort_requested:
                return GrantDecision(
                    granted=False, request_id=rid, reason="abort_already_pending",
                )
            if self.granted:
                # Reuse only when request_id matches exactly (B4).
                if self.request_id and self.request_id != rid:
                    return GrantDecision(
                        granted=False,
                        request_id=rid,
                        reason="request_id_mismatch",
                    )
                return GrantDecision(
                    granted=True,
                    authorized=True,
                    request_id=self.request_id or rid,
                    D_atomic=self.D_atomic,
                    permit_id=self.permit_id,
                    reason="already_granted",
                )
            frozen = list(atomic_group_frozen or self._frozen_members)
            elapsed = 0.0
            if self._step_started_at is not None:
                elapsed = max(0.0, self._now() - self._step_started_at)

        if self._http is None:
            return GrantDecision(granted=False, request_id=rid, reason="no_http_client")

        pre_payload = {
            "request_id": rid,
            "min_critical_section_seconds": int(min_critical_section_seconds or 0),
            "atomic_group_frozen": frozen,
            "current_step_key": step_key or None,
            "step_timeout_seconds": step_timeout_seconds,
            "elapsed_pre_arm_seconds": elapsed,
            "client_boot_id": self._http.boot_id or "",
        }
        try:
            pre = self._http.pre_register(self.job_id, pre_payload)
        except Exception as exc:
            logger.warning(
                "critical_section_pre_register_failed job=%d: %s", self.job_id, exc,
            )
            self._queue_or_cancel(
                rid,
                reason=NON_DELIVERY_PRE_REGISTER_TIMEOUT,
                step_id=step_key or None,
                immediate=True,
            )
            return GrantDecision(granted=False, request_id=rid, reason="pre_register_failed")

        d_atomic = pre.get("D_atomic")
        permit_id = None
        guard = pre.get("finishing_guard") if isinstance(pre, dict) else None
        if isinstance(guard, dict):
            permit_id = guard.get("permit_id") or guard.get("request_id")
            if d_atomic is None:
                d_atomic = guard.get("D_atomic")

        with self._lock:
            if self.force_abort or self.abort_requested:
                self._queue_or_cancel(
                    rid,
                    reason=NON_DELIVERY_ABORTED_BEFORE_GRANT,
                    permit_id=str(permit_id) if permit_id else None,
                    step_id=step_key or None,
                    immediate=True,
                )
                return GrantDecision(
                    granted=False, request_id=rid, reason="abort_during_handshake",
                )

        activate_started = self._now()
        try:
            act = self._http.activate_permit(
                self.job_id,
                {
                    "request_id": rid,
                    "client_boot_id": self._http.boot_id or "",
                },
            )
        except Exception as exc:
            logger.warning(
                "critical_section_activate_failed job=%d: %s", self.job_id, exc,
            )
            self._queue_or_cancel(
                rid,
                reason=NON_DELIVERY_ACTIVATE_TIMEOUT,
                permit_id=str(permit_id) if permit_id else None,
                step_id=step_key or None,
                immediate=True,
            )
            return GrantDecision(granted=False, request_id=rid, reason="activate_failed")
        activate_rtt = max(0.0, self._now() - activate_started)

        if not self._local_margin_ok(act, d_atomic=d_atomic, rtt_seconds=activate_rtt):
            self._queue_or_cancel(
                rid,
                reason=NON_DELIVERY_LOCAL_MARGIN,
                permit_id=str(permit_id) if permit_id else None,
                step_id=step_key or None,
                # activate already committed granted on control plane — need
                # never-dispatched proof; defer until script_exited when possible.
                immediate=True,
                never_dispatched=True,
            )
            return GrantDecision(
                granted=False, request_id=rid, reason="insufficient_local_margin",
            )

        with self._lock:
            if self.force_abort or self.abort_requested:
                self._queue_or_cancel(
                    rid,
                    reason=NON_DELIVERY_ABORTED_BEFORE_GRANT,
                    permit_id=str(permit_id) if permit_id else None,
                    step_id=step_key or None,
                    immediate=True,
                    never_dispatched=True,
                )
                return GrantDecision(
                    granted=False, request_id=rid, reason="abort_before_grant",
                )
            # Authorized but NOT yet granted/sent — wait for successful UDS write.
            if frozen:
                self._frozen_members = list(frozen)
            decision = GrantDecision(
                granted=True,
                authorized=True,
                request_id=rid,
                D_atomic=float(d_atomic) if type(d_atomic) in (int, float) else None,
                permit_id=str(permit_id or rid),
            )
            self._authorized_pending = decision
            self.request_id = rid
            self.permit_id = decision.permit_id
            self.D_atomic = decision.D_atomic
            return decision

    def commit_grant_after_uds_send(self, decision: GrantDecision) -> None:
        """Flip local granted + start liveness only after UDS sendall succeeded."""
        with self._lock:
            self.granted = True
            self.grant_sent = True
            self._grant_dispatch_attempted = True
            self.request_id = decision.request_id
            self.permit_id = decision.permit_id
            self.D_atomic = decision.D_atomic
            self._authorized_pending = None
            self._pending_cancel = None
            self._protection_released = False
        self._start_liveness()

    def mark_grant_dispatch_attempted(self) -> None:
        """Record that grant bytes were attempted — cancel with never_dispatched forbidden."""
        with self._lock:
            self._grant_dispatch_attempted = True

    def _local_margin_ok(
        self,
        activate_resp: Mapping[str, Any],
        *,
        d_atomic: Any,
        rtt_seconds: float = 0.0,
    ) -> bool:
        now = self._now()
        margin = self._safety
        rtt = max(0.0, float(rtt_seconds))
        lease_rem = activate_resp.get("lease_remaining_seconds")
        host_rem = activate_resp.get("host_heartbeat_remaining_seconds")
        # B4: missing lease / host remaining ⇒ fail-closed (no grant).
        if type(lease_rem) not in (int, float):
            return False
        if type(host_rem) not in (int, float):
            return False
        if float(lease_rem) - rtt < margin:
            return False
        if float(host_rem) - rtt < margin:
            return False
        if type(d_atomic) in (int, float) and float(d_atomic) - now - rtt < margin:
            return False
        if self._lease_remaining_provider is not None:
            try:
                local_lease = self._lease_remaining_provider()
            except Exception:
                local_lease = None
            if local_lease is not None and float(local_lease) - rtt < margin:
                return False
        if margin > float(ATOMIC_LIVENESS_FRESH_SECONDS):
            return False
        return True

    def _queue_or_cancel(
        self,
        request_id: str,
        *,
        reason: str,
        permit_id: Optional[str] = None,
        step_id: Optional[str] = None,
        immediate: bool = False,
        never_dispatched: bool = False,
        script_exited: bool = True,
    ) -> None:
        with self._lock:
            if self._grant_dispatch_attempted or self.grant_sent:
                # Delivery uncertain or already sent — never revoke as never-dispatched.
                return
            pending = {
                "request_id": request_id,
                "reason": reason,
                "permit_id": permit_id or self.permit_id,
                "step_id": step_id,
                "never_dispatched": never_dispatched or reason in {
                    NON_DELIVERY_LOCAL_MARGIN,
                    NON_DELIVERY_ABORTED_BEFORE_GRANT,
                    NON_DELIVERY_UDS_CLIENT_GONE,
                },
            }
            self._pending_cancel = pending
        if immediate:
            self._flush_pending_cancel(script_exited=script_exited)

    def _flush_pending_cancel(self, *, script_exited: bool) -> None:
        with self._lock:
            if self._grant_dispatch_attempted or self.grant_sent:
                self._pending_cancel = None
                return
            pending = self._pending_cancel
            self._pending_cancel = None
        if pending is None:
            return
        if not script_exited:
            # Re-queue until script exit is confirmed.
            with self._lock:
                self._pending_cancel = pending
            return
        self._safe_cancel(
            pending["request_id"],
            permit_id=pending.get("permit_id"),
            step_id=pending.get("step_id"),
            grant_never_dispatched=bool(pending.get("never_dispatched")),
            script_exited=True,
            non_delivery_reason=str(pending.get("reason") or ""),
        )

    def _safe_cancel(
        self,
        request_id: str,
        *,
        permit_id: Optional[str] = None,
        step_id: Optional[str] = None,
        grant_never_dispatched: bool = False,
        script_exited: bool = False,
        non_delivery_reason: Optional[str] = None,
    ) -> None:
        if self._http is None:
            return
        with self._lock:
            if self.grant_sent or self._grant_dispatch_attempted:
                if grant_never_dispatched:
                    logger.warning(
                        "critical_section_refuse_fake_never_dispatched job=%d rid=%s",
                        self.job_id, request_id,
                    )
                    return
        try:
            self._http.cancel_pre_registration(
                self.job_id,
                request_id,
                permit_id=permit_id,
                step_id=step_id,
                fencing_token=self.fencing_token or None,
                grant_never_dispatched=grant_never_dispatched,
                script_exited=script_exited,
                non_delivery_reason=non_delivery_reason,
            )
        except Exception as exc:
            logger.warning(
                "critical_section_cancel_failed job=%d rid=%s: %s",
                self.job_id, request_id, exc,
            )

    def cancel_undelivered_grant(
        self,
        request_id: str,
        *,
        script_exited: bool = True,
        reason: str = NON_DELIVERY_UDS_CLIENT_GONE,
        permit_id: Optional[str] = None,
        step_id: Optional[str] = None,
    ) -> None:
        """Revoke only when grant bytes were never attempted and script exited."""
        with self._lock:
            if self.grant_sent or self._grant_dispatch_attempted:
                return
            if self.granted and self.request_id == request_id:
                # Local granted without dispatch attempt should not happen; refuse.
                return
        self._safe_cancel(
            request_id,
            permit_id=permit_id or self.permit_id,
            step_id=step_id,
            grant_never_dispatched=True,
            script_exited=script_exited,
            non_delivery_reason=reason,
        )

    def note_hardware_exit(self, request_id: Optional[str] = None) -> None:
        with self._lock:
            if request_id and self.request_id and request_id != self.request_id:
                return
            self.hardware_exited = True

    # —— liveness ——

    def _start_liveness(self) -> None:
        if self._liveness_thread is not None:
            return
        self._liveness_stop.clear()
        interval = float(LIVENESS_HEARTBEAT_INTERVAL_SECONDS)

        def _loop() -> None:
            # Absolute-period scheduling: next_tick += interval so slow HTTP
            # cannot stretch the send gap beyond interval + request latency
            # into a >15s idle hole relative to the planned cadence.
            next_tick = time.monotonic()
            while not self._liveness_stop.is_set():
                next_tick += interval
                delay = max(0.0, next_tick - time.monotonic())
                if self._liveness_stop.wait(delay):
                    return
                with self._lock:
                    if not self.granted or self._http is None or not self.request_id:
                        return
                    if self._protection_released:
                        return
                    if self.D_atomic is not None and self._now() >= float(self.D_atomic):
                        logger.warning(
                            "critical_section_d_atomic_reached job=%d", self.job_id,
                        )
                        return
                    rid = self.request_id
                    seq = self.progress_seq
                try:
                    self._http.heartbeat(
                        self.job_id, request_id=rid, progress_seq=seq,
                    )
                except Exception as exc:
                    logger.warning(
                        "critical_section_liveness_failed job=%d: %s",
                        self.job_id, exc,
                    )
                # If HTTP was slow, catch up without stacking gaps > interval.
                now_m = time.monotonic()
                while next_tick + interval <= now_m:
                    next_tick += interval

        self._liveness_thread = threading.Thread(
            target=_loop,
            name=f"cs-liveness-{self.job_id}",
            daemon=True,
        )
        self._liveness_thread.start()

    def stop_liveness(self) -> None:
        self._liveness_stop.set()
        thread = self._liveness_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._liveness_thread = None

    # —— UDS IPC server ——

    def start_ipc_server(self, sock_dir: Optional[str] = None) -> str:
        """Bind a fresh AF_UNIX socket; return path for ``STP_CRITICAL_SECTION_SOCK``."""
        self.stop_ipc_server()
        directory = sock_dir or tempfile.gettempdir()
        path = str(
            Path(directory) / f"stp-cs-{self.job_id}-{uuid.uuid4().hex[:8]}.sock"
        )
        if os.path.exists(path):
            os.unlink(path)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(8)
        server.settimeout(0.5)
        self._server_sock = server
        self._sock_path = path
        self._accept_stop.clear()

        def _accept_loop() -> None:
            while not self._accept_stop.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(
                    target=self._serve_conn,
                    args=(conn,),
                    name=f"cs-ipc-{self.job_id}",
                    daemon=True,
                ).start()

        self._accept_thread = threading.Thread(
            target=_accept_loop, name=f"cs-accept-{self.job_id}", daemon=True,
        )
        self._accept_thread.start()
        return path

    def stop_ipc_server(self) -> None:
        self._accept_stop.set()
        sock = self._server_sock
        self._server_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        path = self._sock_path
        self._sock_path = None
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        thread = self._accept_thread
        self._accept_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    def _serve_conn(self, conn: socket.socket) -> None:
        undelivered_rid: Optional[str] = None
        undelivered_permit: Optional[str] = None
        script_exited = False
        try:
            conn.settimeout(ENTER_HANDSHAKE_TIMEOUT_SECONDS)
            buf = b""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    script_exited = True
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send(conn, {"op": "deny", "reason": "bad_json"})
                        return
                    op = msg.get("op")
                    if op == "enter":
                        decision = self.handle_enter(
                            request_id=str(msg.get("request_id") or "") or None,
                            min_critical_section_seconds=int(
                                msg.get("min_critical_section_seconds") or 0
                            ),
                            step_key=str(msg.get("step_key") or ""),
                            step_timeout_seconds=(
                                int(msg["step_timeout_seconds"])
                                if msg.get("step_timeout_seconds") is not None
                                else None
                            ),
                        )
                        if decision.granted and decision.authorized:
                            undelivered_rid = decision.request_id
                            undelivered_permit = decision.permit_id
                            payload = {
                                "op": "grant",
                                "request_id": decision.request_id,
                                "D_atomic": decision.D_atomic,
                                "permit_id": decision.permit_id,
                            }
                            # Attempt boundary: any write attempt forbids
                            # grant_never_dispatched cancel (B1/B3).
                            self.mark_grant_dispatch_attempted()
                            try:
                                self._send(conn, payload)
                            except OSError:
                                # Delivery uncertain — keep control-plane granted.
                                undelivered_rid = None
                                return
                            self.commit_grant_after_uds_send(decision)
                            undelivered_rid = None
                        else:
                            self._send(conn, {
                                "op": "deny",
                                "request_id": decision.request_id,
                                "reason": decision.reason,
                            })
                    elif op == "exit":
                        self.note_hardware_exit(str(msg.get("request_id") or "") or None)
                        self._send(conn, {"op": "ack", "request_id": msg.get("request_id")})
                        script_exited = True
                    else:
                        self._send(conn, {"op": "deny", "reason": "unknown_op"})
        except Exception as exc:
            logger.warning("critical_section_ipc_conn_failed job=%d: %s", self.job_id, exc)
            script_exited = True
        finally:
            try:
                conn.close()
            except OSError:
                pass
            script_exited = True
            if undelivered_rid and not self._grant_dispatch_attempted:
                self.cancel_undelivered_grant(
                    undelivered_rid,
                    script_exited=True,
                    reason=NON_DELIVERY_UDS_CLIENT_GONE,
                    permit_id=undelivered_permit,
                )
            else:
                self._flush_pending_cancel(script_exited=script_exited)

    @staticmethod
    def _send(conn: socket.socket, payload: Mapping[str, Any]) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        conn.sendall(data)

    def close(self) -> None:
        self.stop_liveness()
        self.stop_ipc_server()


def script_client_request_enter(
    sock_path: str,
    *,
    request_id: Optional[str] = None,
    min_critical_section_seconds: int = 0,
    step_key: str = "",
    step_timeout_seconds: Optional[int] = None,
    timeout_seconds: float = ENTER_HANDSHAKE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Helper for tests / U6 scripts: blocking enter over the UDS protocol.

    Requires a complete ``\\n``-delimited JSON frame; EOF before ``\\n`` is deny.
    """
    rid = request_id or str(uuid.uuid4())
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout_seconds)
    try:
        conn.connect(sock_path)
        CriticalSectionGate._send(conn, {
            "op": "enter",
            "request_id": rid,
            "min_critical_section_seconds": min_critical_section_seconds,
            "step_key": step_key,
            "step_timeout_seconds": step_timeout_seconds,
        })
        line = b""
        while b"\n" not in line:
            chunk = conn.recv(4096)
            if not chunk:
                # B4: incomplete frame before newline is not a grant.
                return {
                    "op": "deny",
                    "request_id": rid,
                    "reason": "incomplete_frame",
                }
            line += chunk
        frame = line.split(b"\n", 1)[0]
        if not frame.strip():
            return {"op": "deny", "request_id": rid, "reason": "empty_response"}
        msg = json.loads(frame.decode("utf-8"))
        if not isinstance(msg, dict):
            return {"op": "deny", "request_id": rid, "reason": "bad_json"}
        if msg.get("op") == "grant" and str(msg.get("request_id") or "") != rid:
            return {
                "op": "deny",
                "request_id": rid,
                "reason": "request_id_mismatch",
            }
        return msg
    finally:
        try:
            conn.close()
        except OSError:
            pass
