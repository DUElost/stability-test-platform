"""P07. A runner receipt, a stopped patrol and an effective reboot are separate facts."""

from collections import Counter

from .client import timestamp
from .evidence import is_ordinary_abort_recovery
from .timing import seconds


def is_modern(record):
    """Records written since #4581 carry the request or per-Job diagnostics."""
    return "abort_request" in record or "diagnostics" in record


def boundaries(record, job, issues):
    """UTC is shared by the admitted local services. Old rounds only bound the request."""
    req, ack = record.get("abort_request", {}), record.get("abort", {})
    request, receipt = seconds(req, "elapsed_s"), seconds(ack, "at")
    samples = [
        s["elapsed_s"]
        for s in record["samples"]
        if receipt is not None and s["elapsed_s"] <= receipt and s["cycles"] == ack.get("progress")
    ]
    lower = samples[-1] if samples else None
    base = seconds(record, "started_at")
    modern = is_modern(record)
    if modern:
        a, b = seconds(req, "utc_ns"), seconds(ack, "utc_ns")
        # Do not compare wall clocks across a jump, a reversed interval or a missing anchor.
        if (
            None in (request, receipt, a, b)
            or request > receipt
            or a > b
            or abs((b - a) / 1e9 - (receipt - request)) > 0.001
        ):
            issues.missing.add("abort_clock")
            base = None
        else:
            base = a / 1e9 - request
            if lower is not None and lower > request:
                issues.fail.add("abort_progress")
    events = job.get("events", [])
    controls = [e for e in events if e["kind"] == "control_abort" and e.get("requested")]
    stops = [e for e in events if e["kind"] == "teardown" and e.get("reason") == "abort"]
    terminal = [e for e in events if e["kind"] == "job_terminalized"]
    if len(terminal) > 1 or len(stops) > 1:
        issues.fail.add("duplicate_abort_terminal")
    if any(e.get("force") for e in controls):
        issues.fail.add("force_abort")
    if job.get("runner_acknowledged") and job.get("status") == "COMPLETED":
        issues.fail.add("abort_reported_completed")
    if job.get("status") == "ABORTED":
        if not job.get("runner_acknowledged") and (
            ack.get("aborted_jobs") or ack.get("abort_requested_jobs")
        ):
            issues.fail.add("abort_not_requested_for_job")
        # An ordinary abort must not be attributed to lease loss, recovery,
        # another control request or a non-abort teardown.
        all_controls = [e for e in events if e["kind"] == "control_abort"]
        if job.get("source") not in (None, "runner_abort"):
            issues.fail.add("abort_source_conflict")
        if job.get("terminal_reason") not in (None, "abort"):
            issues.fail.add("abort_source_conflict")
        if any(
            e["kind"] in ("CLEANUP", "lease_invalid")
            or (
                e["kind"] == "ABORT_LOCAL"
                and not is_ordinary_abort_recovery(
                    e, acknowledged=job.get("runner_acknowledged"), controls=all_controls
                )
            )
            for e in events
        ):
            issues.fail.add("abort_source_conflict")
        if any(e["kind"] in ("teardown", "terminal_reason") and e.get("reason") not in (None, "abort")
               for e in events):
            issues.fail.add("abort_source_conflict")
        if all_controls and not controls:
            issues.fail.add("abort_source_conflict")
        if modern:
            issues.require(controls, "abort_control")
            issues.require(stops, "abort_stop")
            issues.compare(job.get("released"), True, "abort_release")
            if terminal:
                issues.compare(terminal[0].get("debt"), False, "abort_debt")
            for e in events:
                if is_ordinary_abort_recovery(
                    e, acknowledged=job.get("runner_acknowledged"), controls=all_controls
                ):
                    t = timestamp(e.get("at"))
                    if base is not None and request is not None and t is not None:
                        delta = round(t.timestamp() - base, 6)
                        if delta + 0.001 < request:
                            issues.fail.add("abort_source_conflict")
                        elif delta > record.get("elapsed_s", 0):
                            issues.missing.add("abort_clock")
                    elif t is None:
                        issues.missing.add("abort_clock")

    def relative(event):
        t = timestamp(event.get("at"))
        if t is None or base is None:
            return None
        value = round(t.timestamp() - base, 6)
        if 0 <= value <= record.get("elapsed_s", 0):
            return value
        return None

    control = relative(controls[0]) if controls else None
    stop = relative(stops[0]) if len(stops) == 1 else None
    # Agent logs are truncated to ms. A control receipt alone does not prove the patrol stopped.
    if modern and job.get("status") == "ABORTED":
        if control is None or request is None or control + 0.001 < request:
            issues.missing.add("abort_control_clock")
        if (
            stop is None
            or request is None
            or stop + 0.001 < request
            or (control is not None and control > stop)
        ):
            issues.missing.add("abort_stop_clock")
            stop = None
    return dict(
        request_s=request, pre_sample_s=lower, receipt_s=receipt, control_s=control, stop_s=stop
    ), base


def command_times(command, base, anchor, end):
    times = {}
    for key in ("accepted", "changed", "ready", "ignored"):
        event = command.get(key)
        if not event:
            continue
        t = timestamp(event.get("at"))
        if t is None or base is None:
            continue
        mono = seconds(event, "monotonic_ns")
        if (
            mono is not None
            and anchor is not None
            and abs(t.timestamp() - mono / 1e9 - anchor) > 0.001
        ):
            continue
        value = round(t.timestamp() - base, 6)
        if 0 <= value <= end:
            times[key] = value
    if list(times.values()) != sorted(times.values()):
        return {}
    return times


def relation(times, bounds, sent):
    if "accepted" not in times:
        return "unknown"
    accepted, ready = times["accepted"], times.get("ready")
    request, receipt, stop = bounds["request_s"], bounds["receipt_s"], bounds["stop_s"]
    before = request if request is not None else bounds["pre_sample_s"]
    if stop is not None and accepted >= stop + 0.001:
        if sent is not None and sent < stop + 0.001:
            return "dispatch_before_stop_or_uncertain"
        return "accepted_after_stop"
    if "ignored" in times:
        return "ignored"
    if ready is None:
        return "pending"
    if before is not None and ready < before:
        return "ready_before_request"
    if before is not None and accepted < before:
        if receipt is not None and ready > receipt:
            return "inflight_ready_after_receipt"
        if request is not None and request < ready and receipt is not None and ready < receipt:
            return "inflight_ready_before_receipt"
    if request is not None and accepted >= request:
        if stop is None or accepted >= stop:
            return "unknown"
        return "accepted_during_stop"
    return "unknown"


def confirmations(record, sn, agent, metrics, boots, issues):
    """Check preservation independently of whether all effective reboots were counted."""
    saved = record["files"].get(sn, {})
    entries = [e.get("boot_id") for e in saved.get("entries", []) if e.get("status") == "PASS"]
    count = agent.get("cycles_done")
    snapshot = record.get("abort_snapshot")
    observed = snapshot.get(sn) if isinstance(snapshot, dict) else None
    prior = record.get("abort", {}).get("progress", {}).get(sn)
    if is_modern(record):
        if not isinstance(observed, dict):
            issues.missing.add("abort_snapshot_missing")
            observed = None
    elif observed is None and prior is not None and "abort_snapshot" in record:
        issues.missing.add("abort_snapshot_missing")
    if observed is not None:
        issues.compare(observed.get("serial"), sn, "abort_snapshot_device")
        issues.compare(
            str(observed.get("job_id")), str(record["expected"][sn]["job_id"]), "abort_snapshot_job"
        )
        issues.compare(observed.get("cycles_done"), prior, "abort_snapshot_count")
    if prior is not None and saved and prior > len(entries):
        issues.fail.add("confirmed_regression")
    if count is not None:
        if count == 0:
            issues.compare(
                agent.get("last_boot_id"), agent.get("initial_boot_id"), "confirmed_origin"
            )
        for sample in record["samples"]:
            if sample["cycles"].get(sn, 0) > count:
                issues.fail.add("confirmed_regression")
        issues.compare(metrics.get("cycles_done"), count, "confirmed_platform")
        if saved:
            issues.compare(saved["metrics"].get("cycles_done"), count, "confirmed_file")
            issues.compare(len(entries), count, "confirmed_entries")
            if len(set(entries)) != len(entries):
                issues.fail.add("duplicate_confirmed_boot")
            if "confirmed_boots" in agent:
                issues.compare(agent["confirmed_boots"], entries, "confirmed_boots")
            if observed is not None and prior is not None:
                issues.compare(observed.get("confirmed_boots"), entries[:prior], "confirmed_prefix")
                if prior and prior <= len(entries):
                    issues.compare(
                        observed.get("last_boot_id"), entries[prior - 1], "abort_snapshot_boot"
                    )
            if count <= len(boots):
                issues.compare(entries, boots[:count], "confirmed_identity")
            if entries and len(entries) == count:
                issues.compare(agent.get("last_boot_id"), entries[-1], "confirmed_last_boot")
        if len(boots) > count:
            issues.fail.add("abort_effective_gap")
    return entries if saved else None


def audit_abort(record, sn, job, commands, boots, metrics, issues):
    bounds, base = boundaries(record, job, issues)
    agent = record["agents"].get(sn, {})
    entries = confirmations(record, sn, agent, metrics, boots, issues)
    req = record.get("abort_request", {})
    anchor = None
    if seconds(req, "monotonic_ns") is not None and seconds(req, "utc_ns") is not None:
        anchor = (req["utc_ns"] - req["monotonic_ns"]) / 1e9
    attempt_rows, cycles = [], Counter()
    for command in commands:
        cycle = command["cycle"]
        times = command_times(command, base, anchor, record.get("elapsed_s", 0))
        sent = None
        # The state file holds only the most recent dispatch. Never project it onto an older try.
        if (
            command is commands[-1]
            and agent.get("current_cycle") == cycle
            and agent.get("reboot_retries_used") == cycles[cycle]
            and seconds(agent, "reboot_sent_at") is not None
            and base is not None
        ):
            sent = round(agent["reboot_sent_at"] - base, 6)
            if not 0 <= sent <= times.get("accepted", -1):
                sent = None
                issues.missing.add("dispatch_clock")
        state = relation(times, bounds, sent)
        if state == "pending" and ("ready" in command or "ignored" in command):
            state = "unknown"
        if state == "accepted_after_stop":
            issues.fail.add("reboot_after_stop")
        if state in ("unknown", "dispatch_before_stop_or_uncertain") or any(
            k in command and k not in times for k in ("accepted", "changed", "ready", "ignored")
        ):
            issues.missing.add("abort_reboot_clock")
        if state == "pending":
            issues.missing.add("abort_inflight")
        ready = command.get("ready", {})
        boot = ready.get("boot_id")
        first = next(
            (s["elapsed_s"] for s in record["samples"] if boot and s["cycles"].get(sn, 0) >= cycle),
            None,
        )
        attempt_rows.append(
            dict(
                cycle=cycle,
                retry=cycles[cycle],
                accepted_seq=command["accepted"]["seq"],
                old_boot_id=command["accepted"].get("boot_id"),
                new_boot_id=command.get("changed", {}).get("boot_id"),
                times_s=times,
                sent_s=sent,
                relation=state,
                effective=bool(ready),
                first_confirm_s=first,
                saved=(boot in entries if entries is not None and boot else None),
            )
        )
        cycles[cycle] += 1
    confirmed = agent.get("cycles_done")
    return dict(
        **bounds,
        phase=agent.get("phase"),
        attempts=attempt_rows,
        confirmed=confirmed,
        saved=len(entries) if entries is not None else None,
        gap=len(boots) - confirmed if confirmed is not None else None,
    )
