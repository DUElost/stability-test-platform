"""Portable timing evidence. Do not substitute execution heartbeats for patrol heartbeats."""

import math

from .client import timestamp
from .scenario import STEPS


def seconds(record, field):
    value = record.get(field)
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def validate_timing(cfg, record, issues):
    """Check the independent plan read, preview, and on-device script state again on replay."""
    timing = record.get("timing") or {}
    if not cfg.timing:
        if timing:
            issues.fail.add("removed_timing")
        return
    if not record.get("run_id"):
        return
    if not isinstance(timing, dict):
        issues.missing.add("invalid_timing")
        timing = {}
    t = cfg.timing
    issues.compare(timing.get("requested"), cfg.model_dump(), "scenario_drift")
    issues.compare(
        record.get("preview", {}).get("patrol_interval_s"), t.patrol_interval_s, "preview_interval"
    )
    params = dict(
        test_times=3, wait_seconds=t.wait_s, reboot_confirm_timeout_seconds=t.confirm_timeout_s
    )
    expected = dict(
        patrol_interval_s=t.patrol_interval_s,
        plan_timeout_s=1200,
        setup=dict(params, boot_timeout_seconds=300),
        patrol=dict(params, inline_wait_max_seconds=35),
    )
    for source in ("plan", "preview"):
        issues.compare(timing.get(source), expected, source + "_timing")
    for state in record.get("agents", {}).values():
        for key, value in params.items():
            issues.compare(state.get(key), value, "agent_" + key)
    dispatch, elapsed = seconds(record, "dispatch_s"), seconds(record, "elapsed_s")
    terminal, returned = seconds(record, "terminal_s"), seconds(record, "returned_s")
    if dispatch is None or elapsed is None:
        issues.missing.add("invalid_settlement_clock")
        return
    issues.require(terminal is not None and returned is not None, "settlement_incomplete")
    if terminal is not None and returned is not None:
        if not dispatch <= terminal <= returned <= elapsed:
            issues.fail.add("settlement_clock")
    # A final API call may have overrun the monotonic deadline while returning SUCCESS.
    end = returned if returned is not None else elapsed
    if end - dispatch > cfg.settle_s:
        issues.fail.add("settle_budget")


def triggered(job):
    """Require one ordered, job-bound recovery chain before its terminal audit."""
    phase = 0
    if not all(event.get("at") for event in job["events"]):
        return False
    for event in sorted(job["events"], key=lambda e: timestamp(e["at"])):
        kind = event["kind"]
        if kind == "job_terminalized":
            break
        if kind == "patrol_stall_detected":
            phase = int(event.get("interval_s") == 1 and event.get("multiplier") == 3)
        elif phase == 1 and kind == "JOB_NOT_RUNNING":
            phase = 2
        elif phase == 2 and kind == "sync_triggered":
            phase = 3
        elif phase == 3 and event.get("patrol_decision") and kind in ("NOOP", "ABORT_LOCAL"):
            return True
    return False


def measurements(record, result):
    """Summarize observed clock deltas without treating unsampled waits as zero."""
    stamps = {}
    dispatch = seconds(record, "dispatch_s")
    start = seconds(record, "started_at")
    for e in record.get("events", []):
        if e["event"] == "ready" and e.get("ready") and e.get("boot_id") != e.get("old_boot_id"):
            at = timestamp(e.get("at"))
            if at and start is not None and dispatch is not None:
                stamps.setdefault(e["serial"], round(at.timestamp() - start - dispatch, 4))
    for device in result["devices"]:
        device["first_ready_s"] = stamps.get(device["serial"])
    evidence = result["evidence"]["jobs"]
    terminal, returned = seconds(record, "terminal_s"), seconds(record, "returned_s")
    steps = []
    for job in record.get("platform", {}).get("jobs", []):
        # Successful patrol iterations may suppress step traces. Never pair a retry
        # or a repeated patrol with an unrelated start.
        for key in STEPS:
            starts = [
                s
                for s in job.get("step_starts", [])
                if s["step_id"] == key and s["job_id"] == job["id"]
            ]
            ends = [s for s in job["traces"] if s["step_id"] == key and s["job_id"] == job["id"]]
            if len(starts) == len(ends) == 1:
                a, b = (
                    timestamp(starts[0].get("original_ts")),
                    timestamp(ends[0].get("original_ts")),
                )
                if a and b and b >= a:
                    steps.append((b - a).total_seconds())
    return dict(
        first_ready_max_s=max(stamps.values(), default=None),
        first_confirm_max_s=max(
            (d["first_progress_s"] for d in result["devices"] if d["first_progress_s"] is not None),
            default=None,
        ),
        patrol_gap_max_s=max(
            (g for j in evidence for g in j["observed_patrol_gaps_s"]), default=None
        ),
        step_trace_max_s=max(steps, default=None),
        terminal_s=round(terminal - dispatch, 4)
        if terminal is not None and dispatch is not None
        else None,
        return_after_terminal_s=round(returned - terminal, 4)
        if returned is not None and terminal is not None
        else None,
        round_s=seconds(record, "elapsed_s"),
        recovery_jobs=[j["job"] for j in evidence if triggered(j)],
    )
