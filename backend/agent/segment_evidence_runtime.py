"""Agent-side B14 segment evidence runtime (D1 identity, intents, recovery, and throttling).

Used by ``PipelineEngine`` and ``pipeline_runner``; imports only stdlib,
``.contracts.segment_evidence``, and ``.registry.local_db``.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .contracts.segment_evidence import (
    COVERAGE_COVERED,
    EVIDENCE_KIND_ACTION_CONFIRMED,
    EVIDENCE_KIND_ATTRIBUTION_CONFLICT,
    PROGRESS_MERGE_WINDOW_SECONDS,
    build_segment_evidence_envelope,
    compute_observation_digest,
    derive_trace_event_id,
    extract_frozen_segments_from_pipeline_def,
)

logger = logging.getLogger(__name__)

# Readback callback: (intent_dict) -> ("confirmed", outcome_dict) | ("not_executed", None) | ("uncertain", reason_str)
ActionReadbackFn = Callable[[Dict[str, Any]], Tuple[str, Optional[Dict[str, Any]]]]


class SegmentEvidenceRuntime:
    """Manages durable segment registration, pre-action intents, and D1 traces for one job."""

    def __init__(
        self,
        *,
        job_id: int,
        pipeline_def: Mapping[str, Any],
        local_db: Any,
        fencing_token: str = "",
        mq_producer: Optional[Any] = None,
        segment_bindings: Optional[List[Dict[str, Any]]] = None,
        server_watermarks: Optional[Mapping[str, int]] = None,
        readback_fn: Optional[ActionReadbackFn] = None,
    ) -> None:
        self._job_id = int(job_id)
        self._pipeline_def = pipeline_def
        self._local_db = local_db
        self._fencing_token = str(fencing_token or "")
        self._mq = mq_producer
        self._readback_fn = readback_fn

        bindings = (
            list(segment_bindings)
            if segment_bindings is not None
            else extract_frozen_segments_from_pipeline_def(self._job_id, pipeline_def)
        )
        self._covered_by_slot: Dict[str, Dict[str, Any]] = {
            str(b["slot_key"]): dict(b)
            for b in bindings
            if b.get("coverage_status") == COVERAGE_COVERED
        }
        self._step_to_slot: Dict[str, str] = {
            str(b.get("setup_step_id") or b["slot_key"]): str(b["slot_key"])
            for b in self._covered_by_slot.values()
        }
        self._server_watermarks = {
            str(k): int(v) for k, v in (server_watermarks or {}).items()
        }

    @property
    def has_covered_segments(self) -> bool:
        return bool(self._covered_by_slot)

    def slot_for_step(self, step: Mapping[str, Any]) -> Optional[str]:
        """Resolve frozen slot_key for a lifecycle step if it belongs to a covered segment."""
        explicit = str(step.get("slot_key") or step.get("step_key") or "").strip()
        if explicit and explicit in self._covered_by_slot:
            return explicit
        step_id = str(step.get("step_id") or "").strip()
        if step_id in self._covered_by_slot:
            return step_id
        if step_id in self._step_to_slot:
            return self._step_to_slot[step_id]
        # Single covered segment fallback for patrol/teardown specialty steps
        if len(self._covered_by_slot) == 1:
            action = str(step.get("action") or "")
            if action.startswith(("script:powercycle_", "script:aging_ddr_")):
                return next(iter(self._covered_by_slot))
        return None

    def prepare_before_init(self) -> Tuple[bool, Optional[str]]:
        """Register frozen segments and reconcile any pending pre-crash action intents.

        Returns ``(ok, stop_reason)``. When ``ok`` is False, the caller MUST stop
        without executing destructive device actions.
        """
        if self._local_db is None or not self._covered_by_slot:
            return True, None

        for slot_key, binding in self._covered_by_slot.items():
            existing = self._local_db.get_segment_state(self._job_id, slot_key)
            if existing is None:
                self._local_db.register_segment_state(
                    self._job_id,
                    slot_key,
                    binding["segment_id"],
                    binding["specialty"],
                    planned_count=binding.get("planned_count"),
                )
            if slot_key in self._server_watermarks:
                self._local_db.sync_segment_observation_watermark(
                    self._job_id,
                    slot_key,
                    self._server_watermarks[slot_key],
                )
            state = self._local_db.get_segment_state(self._job_id, slot_key)
            if state and state.get("binding_status") == "conflict_stopped":
                return False, f"segment_conflict_stopped:{slot_key}"

        # Check for unconfirmed / uncertain intents from a prior crash window
        for intent in self._local_db.list_segment_action_intents(self._job_id):
            status = intent.get("intent_status")
            if status in ("CONFIRMED", "NOT_EXECUTED"):
                continue
            slot_key = str(intent["slot_key"])
            action_id = str(intent["action_id"])
            if status == "PENDING_ACTION" and self._readback_fn is not None:
                outcome_kind, outcome_data = self._readback_fn(intent)
                if outcome_kind == "confirmed":
                    self._local_db.update_segment_action_intent_status(
                        self._job_id,
                        slot_key,
                        action_id,
                        "CONFIRMED",
                        outcome=outcome_data or {},
                    )
                    self.emit_observation(
                        slot_key=slot_key,
                        stage="init",
                        step_id=str(intent["step_id"]),
                        event_type="COMPLETED",
                        evidence_kind=EVIDENCE_KIND_ACTION_CONFIRMED,
                        source_ref={"recovery_readback": True, "action_id": action_id},
                        evidence=outcome_data or {"action_unit_id": action_id},
                    )
                    continue
                if outcome_kind == "not_executed":
                    self._local_db.update_segment_action_intent_status(
                        self._job_id,
                        slot_key,
                        action_id,
                        "NOT_EXECUTED",
                    )
                    continue

            # Uncertain outcome or no reliable readback -> stop safely!
            self._local_db.update_segment_action_intent_status(
                self._job_id,
                slot_key,
                action_id,
                "UNKNOWN_OUTCOME",
            )
            self._local_db.mark_segment_conflict_stopped(self._job_id, slot_key)
            self.emit_observation(
                slot_key=slot_key,
                stage="init",
                step_id=str(intent["step_id"]),
                event_type="FAILED",
                evidence_kind=EVIDENCE_KIND_ATTRIBUTION_CONFLICT,
                source_ref={"recovery_readback": False, "action_id": action_id},
                evidence={
                    "reason_code": "pending_intent_uncertain",
                    "action_id": action_id,
                    "prior_fencing_token": intent.get("fencing_token"),
                },
            )
            return False, f"segment_recovery_uncertain:{slot_key}:{action_id}"

        return True, None

    def can_skip_init(self) -> bool:
        """D1: block skip_init when a registered segment has not completed init or has open intents.

        If no ``segment_instance_state`` row exists yet (e.g. legacy pre-B14
        patrol checkpoint), preserve existing ``skip_init`` behavior unless
        action intents are present.
        """
        if self._local_db is None or not self._covered_by_slot:
            return True
        for slot_key in self._covered_by_slot:
            state = self._local_db.get_segment_state(self._job_id, slot_key)
            if state is not None and not state.get("init_completed"):
                return False
        for intent in self._local_db.list_segment_action_intents(self._job_id):
            if intent.get("intent_status") not in ("CONFIRMED", "NOT_EXECUTED"):
                return False
        return True

    def before_device_action(
        self,
        *,
        slot_key: str,
        step_id: str,
        action_id: str,
        action_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Persist action intent BEFORE touching the device (D1)."""
        binding = self._covered_by_slot[slot_key]
        return self._local_db.record_segment_action_intent(
            self._job_id,
            slot_key,
            binding["segment_id"],
            action_id,
            step_id,
            self._fencing_token,
            action_payload=action_payload,
        )

    def after_device_action(
        self,
        *,
        slot_key: str,
        step_id: str,
        action_id: str,
        success: bool,
        evidence: Optional[Dict[str, Any]] = None,
        source_ref: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Confirm action intent and emit durable observation after device action."""
        if not success:
            self._local_db.update_segment_action_intent_status(
                self._job_id,
                slot_key,
                action_id,
                "UNKNOWN_OUTCOME",
                outcome=evidence or {},
            )
            return None
        env = self.emit_observation(
            slot_key=slot_key,
            stage="init",
            step_id=step_id,
            event_type="COMPLETED",
            evidence_kind=EVIDENCE_KIND_ACTION_CONFIRMED,
            source_ref=source_ref or {"action_id": action_id},
            evidence=evidence or {"action_unit_id": action_id},
        )
        self._local_db.update_segment_action_intent_status(
            self._job_id,
            slot_key,
            action_id,
            "CONFIRMED",
            outcome=evidence or {},
            observation_seq=env["observation_seq"] if env else None,
            trace_event_id=env["trace_event_id"] if env else None,
        )
        return env

    def mark_init_completed(self, slot_key: str) -> None:
        if self._local_db is not None and slot_key in self._covered_by_slot:
            self._local_db.mark_segment_init_completed(self._job_id, slot_key)

    def emit_observation(
        self,
        *,
        slot_key: str,
        stage: str,
        step_id: str,
        event_type: str,
        evidence_kind: str,
        source_ref: Mapping[str, Any],
        evidence: Mapping[str, Any],
        is_pure_progress: bool = False,
        now_ts: Optional[float] = None,
        forced_observation_seq: Optional[int] = None,
        device_observed_at: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Allocate seq (or reuse forced seq), persist observation, and queue trace upload."""
        binding = self._covered_by_slot.get(slot_key)
        if binding is None or self._local_db is None:
            return None

        if is_pure_progress:
            host_now = now_ts if now_ts is not None else time.monotonic()
            allowed = self._local_db.should_emit_segment_progress(
                self._job_id,
                slot_key,
                host_now,
                merge_window_seconds=PROGRESS_MERGE_WINDOW_SECONDS,
            )
            if not allowed:
                return None

        seq = (
            int(forced_observation_seq)
            if forced_observation_seq is not None
            else self._local_db.allocate_segment_observation_seq(self._job_id, slot_key)
        )
        segment_id = str(binding["segment_id"])
        trace_event_id = derive_trace_event_id(
            job_id=self._job_id,
            segment_id=segment_id,
            stage=stage,
            step_id=step_id,
            event_type=event_type,
            observation_seq=seq,
        )
        envelope = build_segment_evidence_envelope(
            job_id=self._job_id,
            slot_key=slot_key,
            segment_id=segment_id,
            observation_seq=seq,
            stage=stage,
            step_id=step_id,
            event_type=event_type,
            evidence_kind=evidence_kind,
            source_ref=source_ref,
            evidence=evidence,
            device_observed_at=device_observed_at,
            trace_event_id=trace_event_id,
        )
        digest = compute_observation_digest(envelope)
        rec = self._local_db.record_segment_observation(
            job_id=self._job_id,
            slot_key=slot_key,
            segment_id=segment_id,
            trace_event_id=trace_event_id,
            observation_seq=seq,
            content_digest=digest,
            envelope=envelope,
        )
        if rec["status"] == "duplicate_idempotent":
            return envelope

        if rec["conflict"]:
            self._local_db.mark_segment_conflict_stopped(self._job_id, slot_key)
            conflict_seq = self._local_db.allocate_segment_observation_seq(
                self._job_id, slot_key
            )
            conflict_tid = derive_trace_event_id(
                job_id=self._job_id,
                segment_id=segment_id,
                stage=stage,
                step_id=step_id,
                event_type="CONFLICT",
                observation_seq=conflict_seq,
            )
            conflict_env = build_segment_evidence_envelope(
                job_id=self._job_id,
                slot_key=slot_key,
                segment_id=segment_id,
                observation_seq=conflict_seq,
                stage=stage,
                step_id=step_id,
                event_type="CONFLICT",
                evidence_kind=EVIDENCE_KIND_ATTRIBUTION_CONFLICT,
                source_ref={"conflicting_trace_event_id": trace_event_id},
                evidence={
                    "reason_code": "trace_key_content_conflict",
                    "conflicting_digest": digest,
                },
                trace_event_id=conflict_tid,
            )
            self._enqueue_trace(
                step_id=step_id,
                stage=stage,
                event_type="CONFLICT",
                status="FAILED",
                trace_event_id=conflict_tid,
                envelope=conflict_env,
            )
            return conflict_env

        self._enqueue_trace(
            step_id=step_id,
            stage=stage,
            event_type=event_type,
            status="COMPLETED",
            trace_event_id=trace_event_id,
            envelope=envelope,
        )
        return envelope

    def _enqueue_trace(
        self,
        *,
        step_id: str,
        stage: str,
        event_type: str,
        status: str,
        trace_event_id: str,
        envelope: Dict[str, Any],
    ) -> None:
        meta = {"segment_evidence": envelope}
        if self._mq is not None and getattr(self._mq, "connected", False):
            self._mq.send_step_trace(
                job_id=self._job_id,
                step_id=step_id,
                stage=stage,
                event_type=event_type,
                status=status,
                metadata=meta,
                fencing_token=self._fencing_token,
                trace_event_id=trace_event_id,
            )
        elif self._local_db is not None:
            self._local_db.save_step_trace(
                job_id=self._job_id,
                step_id=step_id,
                stage=stage,
                event_type=event_type,
                status=status,
                metadata=meta,
                fencing_token=self._fencing_token,
                trace_event_id=trace_event_id,
            )
