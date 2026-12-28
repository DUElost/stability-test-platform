"""Deterministic cross-checks. No HTTP, wall clock, Agent code or database."""

from collections import Counter, defaultdict

from .abort import audit_abort
from .client import TERMINAL
from .evidence import explain
from .scenario import STEPS
from .timing import validate_timing


class Findings:
    def __init__(self):
        self.fail = set()
        self.missing = set()

    def require(self, condition, code):
        if not condition:
            self.missing.add(code)

    def compare(self, observed, expected, code):
        if observed is None:
            self.missing.add(code)
        elif observed != expected:
            self.fail.add(code)

    def result(self):
        return dict(status="FAIL" if self.fail else "UNVERIFIED" if self.missing else "PASS",
                    failures=sorted(self.fail), missing=sorted(self.missing))


def boots(events, initial, issues):
    """An accepted command is not a cycle. Match the old/new pair through ready."""
    old = initial
    confirmed, attempts, ignored = [], [], 0
    accepted = pending = None
    seen = {initial}
    for e in events:
        kind, ident = e["event"], e.get("boot_id")
        if kind == "reboot_accepted":
            issues.compare(ident, old, "reboot_origin")
            accepted = dict(cycle=len(confirmed) + 1, accepted=e)
            attempts.append(accepted)
        elif kind == "reboot_ignored":
            issues.require(accepted, "missing_attempt")
            issues.compare(ident, old, "ignored_boot")
            issues.compare(e["result"], "injected", "ignored_reason")
            ignored += 1
            if accepted:
                accepted["ignored"] = e
            accepted = None
        elif kind == "rebooted":
            issues.require(accepted and pending is None, "missing_attempt_or_ready")
            issues.compare(e.get("old_boot_id"), old, "boot_chain")
            if ident in seen or not ident:
                issues.fail.add("reused_boot")
                continue
            seen.add(ident)
            pending = accepted if accepted else dict(cycle=len(confirmed) + 1)
            pending["changed"] = e
            accepted = None
        elif kind == "ready":
            if not pending:
                issues.missing.add("unpaired_ready")
                continue
            issues.compare(e.get("old_boot_id"), old, "ready_origin")
            boot = pending["changed"]["boot_id"]
            issues.compare(ident, boot, "ready_boot")
            if ident == boot and e.get("ready") is True and e.get("state") == "device":
                pending["ready"] = e
                confirmed.append(ident)
                old, pending = ident, None
    issues.require(not accepted and not pending, "incomplete_reboot")
    return confirmed, attempts, ignored


def unique_events(record, issues):
    seen, grouped, last = {}, defaultdict(list), {}
    for e in record["events"]:
        key = (e["instance"], e["seq"])
        if key in seen:
            issues.compare(e, seen[key], "conflicting_duplicate")
            continue
        seen[key] = e
        row = record["expected"].get(e["serial"])
        if not row or (e["host"], e["instance"]) != (row["host"], row["instance"]):
            issues.fail.add("foreign_event")
            continue
        if "job_id" in e and e["job_id"] != row.get("job_id"):
            issues.fail.add("foreign_event_job")
            continue
        if key[1] <= last.get(key[0], 0):
            issues.fail.add("event_order")
        last[key[0]] = key[1]
        grouped[e["serial"]].append(e)
    return grouped


def check_fault(cfg, record, sn, events, row, ignored, issues):
    faults = [e for e in events if e["event"] == "fault"]
    if sn != cfg.target:
        if faults or ignored:
            issues.fail.add("collateral_fault")
        return
    ignore = cfg.case == "ignore-reboot"
    actions = ["ignore-reboot", "allow-reboot"] if ignore else ["offline", "online"]
    for items, name in ((faults, "command"), (record["injections"], "action")):
        issues.require(len(items) == 2, "fault_evidence")
        if len(items) == 2:
            issues.compare([x[name] for x in items], actions, "wrong_fault")
    if row.get("end"):
        issues.compare(row["end"].get("ignore_reboot"), False, "fault_not_cleared")
    if ignore:
        if len(faults) == 2:
            if any(not faults[0]["seq"] < e["seq"] < faults[1]["seq"]
                   for e in events if e["event"] == "reboot_accepted"):
                issues.fail.add("outside_fault_window")
        issues.compare(ignored if events else None, 3, "retry_budget")
        if len(faults) == 2:
            issues.compare(faults[0].get("ignore_reboot"), True, "fault_not_active")
            issues.compare(faults[1].get("ignore_reboot"), False, "fault_not_cleared")
    elif len(faults) == 2:
        down, up = faults
        issues.compare(down["boot_id"], up["boot_id"], "reconnect_counted")
        issues.compare(up["generation"], down["generation"] + 1, "stale_generation")
        if down["transport_id"] == up["transport_id"] or down["ready"] or not up["ready"]:
            issues.fail.add("reconnect_not_applied")
        if any(e["event"] == "reboot_accepted" and e["seq"] <= up["seq"] for e in events):
            issues.fail.add("reboot_during_reconnect")


def compare_artifact(sn, artifact, finish, confirmed, outcome, issues):
    if not artifact:
        issues.missing.add("result_file")
        return
    name = artifact["filename"]
    if not name.endswith("_" + sn + ".json") or name != artifact["run_id"] + ".json":
        issues.fail.add("file_identity")
    issues.require(artifact.get("sha256"), "file_digest")
    metrics = artifact["metrics"]
    issues.compare(artifact.get("driver"), "host_adb", "file_driver")
    issues.compare(metrics.get("final_status"), outcome, "file_outcome")
    if confirmed is not None:
        issues.compare(metrics.get("cycles_done"), len(confirmed), "file_count")
    if finish:
        issues.compare(finish.get("filename"), name, "detail_uri")
        issues.compare(finish.get("metrics", {}).get("result_bytes"), artifact["size"], "result_bytes")
        for key, value in metrics.items():
            issues.compare(finish.get("metrics", {}).get(key), value, "file_platform_" + key)
    entries = artifact["entries"]
    if confirmed is not None:
        issues.compare([x.get("boot_id") for x in entries if x["status"] == "PASS"], confirmed, "file_boot_ids")
    issues.compare([x["cycle"] for x in entries], list(range(1, len(entries) + 1)), "file_order")
    issues.compare([x.get("reason") for x in entries if x["status"] != "PASS"],
                   ["reboot_not_effective"] if outcome == "FAIL" else [], "failure_attribution")


def device(cfg, record, sn, row, events, job, matrix, evidence):
    issues = Findings()
    target = cfg.case == "ignore-reboot" and sn == cfg.target
    aborting = cfg.case == "abort" and job.get("status") != "COMPLETED"
    goal = None if aborting else 0 if target else 3
    initial = row.get("initial", {}).get("boot_id")
    issues.require(initial and row.get("end"), "simulator_snapshots")
    confirmed, commands, ignored = boots(events, initial, issues)
    attempts = len(commands)
    count = len(confirmed)
    check_fault(cfg, record, sn, events, row, ignored, issues)
    complete = bool(events and attempts and not {"missing_attempt", "missing_attempt_or_ready",
                    "unpaired_ready", "incomplete_reboot"}.intersection(issues.missing))
    if not complete:
        issues.missing.add("reboot_events")
    elif goal is not None:
        issues.compare(count, goal, "effective_count")
        issues.compare(attempts, 3, "command_count")
    if row.get("end") and complete:
        issues.compare(row["end"]["ready"], True, "not_ready")
        issues.compare(row["end"]["boot_id"], confirmed[-1] if confirmed else initial, "final_boot")
    issues.fail.update(evidence.get("failures", []))
    issues.missing.update(evidence.get("missing", []))
    issues.require(row.get("claimed"), "lease_not_observed")
    returned = record.get("returned", {}).get(sn, {})
    issues.require("active_lease_type" in returned and "busy_lease_job_id" in matrix, "release_missing")
    if returned.get("active_lease_type") is not None or matrix.get("busy_lease_job_id") is not None:
        issues.fail.add("lease_retained")
    issues.compare(returned.get("status"), "ONLINE", "not_reusable")
    issues.compare(returned.get("adb_connected"), True, "offline_after_release")
    issues.compare(returned.get("id"), row["id"], "return_device")
    issues.compare(returned.get("host_id"), row["host_id"], "return_host")
    states = returned.get("returns")
    if not isinstance(states, dict):
        issues.missing.add("return_state_missing")
    else:
        for item in states.values():
            state = item.get("state") if isinstance(item, dict) else None
            if state in ("failed", "debt", "pending"):
                issues.fail.add("return_debt")
            elif state not in ("returned", "unverified"):
                issues.missing.add("return_state_missing")
    for key, value in (("id", row.get("job_id")), ("plan_id", record["plan_id"]),
                       ("plan_run_id", record.get("run_id")), ("device_id", row["id"]), ("host_id", row["host_id"])):
        issues.compare(job.get(key), value, "job_" + key)
    status = "ABORTED" if aborting else "FAILED" if target else "COMPLETED"
    outcome = "INCOMPLETE" if aborting else "FAIL" if target else "PASS"
    issues.compare(job.get("status"), status, "job_status")
    issues.compare(matrix.get("job_status"), status, "matrix_status")
    for key, value in (("job_id", job.get("id")), ("device_id", row["id"]), ("host_id", row["host_id"])):
        issues.compare(matrix.get(key), value, "matrix_" + key)
    issues.require(matrix.get("patrol_cycle_count"), "patrol_missing")
    traces = {}
    for t in job.get("traces", []):
        issues.compare(t["job_id"], job["id"], "trace_owner")
        if cfg.case == "abort" and t["step_id"] == STEPS[6] and STEPS[6] in traces:
            issues.fail.add("duplicate_finish")
        traces[t["step_id"]] = t
    for key in (*STEPS[:5], STEPS[6]):
        state = traces.get(key, {}).get("status")
        if not (state == "SKIPPED" and key == "unisoc_sysdump_config"):
            issues.compare(state, "COMPLETED", key)
    setup = traces.get(STEPS[4], {}).get("metrics", {})
    issues.compare(setup.get("test_times"), 3, "setup_times")
    issues.compare(setup.get("initial_boot_id"), initial, "setup_boot")
    if target:
        patrol = traces.get(STEPS[5], {})
        issues.compare(patrol.get("status"), "FAILED", "patrol_failed")
        if patrol.get("progress"):
            issues.compare(patrol["progress"].get("observed"), "same_boot_id", "failure_observation")
            issues.compare(patrol["progress"].get("cycles_done"), 0, "patrol_count")
    agent = record["agents"].get(sn, {})
    if agent:
        issues.compare(str(agent["job_id"]), str(row.get("job_id")), "agent_job")
        issues.compare(agent.get("serial"), sn, "agent_device")
        issues.compare(agent.get("test_times"), 3, "agent_times")
        issues.compare(agent.get("initial_boot_id"), initial, "agent_boot")
        issues.compare(agent.get("driver"), "host_adb", "agent_driver")
        if complete:
            issues.compare(agent.get("last_boot_id"), confirmed[-1] if confirmed else initial, "agent_final_boot")
    issues.require(agent, "agent_state")
    if complete:
        issues.compare(agent.get("cycles_done"), count, "agent_count")
    finish = traces.get(STEPS[6], {})
    metrics = finish.get("metrics", {})
    if complete:
        issues.compare(metrics.get("cycles_done"), count, "platform_count")
    elif goal is not None:
        issues.compare(metrics.get("cycles_done"), goal, "platform_goal")
    issues.compare(metrics.get("final_status"), outcome, "platform_outcome")
    issues.compare(metrics.get("expected_cycles"), 3, "finish_times")
    issues.compare(metrics.get("device_online_on_finish"), True, "finish_offline")
    issues.compare(metrics.get("reboot_failures"), int(target), "failure_count")
    file = record["files"].get(sn)
    compare_artifact(sn, file, finish, confirmed if complete else None, outcome, issues)
    detail = {}
    if cfg.case == "abort":
        detail["abort"] = audit_abort(record, sn, evidence, commands, confirmed, metrics, issues)
    progress = [s["elapsed_s"] for s in record["samples"] if s["cycles"].get(sn, 0)]
    times = [record["dispatch_s"]]
    observed = 0
    for sample in record["samples"]:
        current = sample["cycles"].get(sn, observed)
        if current < observed or (complete and current > count):
            issues.fail.add("progress_contradiction")
        if current > observed:
            times.append(sample["elapsed_s"])
            observed = current
    stall = max((b - a for a, b in zip(times, times[1:], strict=False)), default=None)
    if cfg.max_stall_s and stall is not None and stall > cfg.max_stall_s:
        issues.fail.add("stall_budget")
    retries = attempts - len({c["cycle"] for c in commands})
    return dict(serial=sn, host=row["host"], job=row.get("job_id"), expected=goal, effective=count,
                attempts=attempts, retries=retries, platform=metrics.get("cycles_done"),
                reason=job.get("failure"), job_status=job.get("status"), result=metrics.get("final_status"), releases=returned.get("returns"),
                artifact=(file or {}).get("sha256"), first_progress_s=progress[0] - times[0] if progress else None,
                longest_stall_s=stall, **detail, **issues.result())


def verdict(cfg, record, *, project=None, supplement=None):
    issues = Findings()
    issues.fail.update(record.get("failures", []))
    issues.missing.update(record.get("missing", []))
    rows, totals = [], Counter()
    run = record.get("platform", {})
    expected = record["expected"]
    evidence = explain(record, issues, project, supplement)
    if run.get("status") not in TERMINAL or not record.get("run_id"):
        issues.missing.add("not_terminal")
    else:
        issues.require(record.get("elapsed_s") is not None and record.get("samples"), "incomplete_collection")
        issues.compare(run.get("id"), record["run_id"], "wrong_run")
        issues.compare(run.get("plan_id"), record["plan_id"], "wrong_plan")
        negative, aborted = cfg.case == "ignore-reboot", cfg.case == "abort"
        issues.compare(run["status"], "FAILED" if aborted else "PARTIAL_SUCCESS" if negative else "SUCCESS",
                       "run_status")
        if aborted:
            ack = record.get("abort", {})
            issues.require(ack and any(ack.get("progress", {}).values()), "abort_without_progress")
            issues.compare(ack.get("already_terminal"), False, "late_abort")
            affected = set(ack.get("aborted_jobs", [])) | set(ack.get("abort_requested_jobs", []))
            issues.require(affected, "abort_receipt")
            if affected - {row.get("job_id") for row in expected.values()}:
                issues.fail.add("foreign_abort")
            at = ack.get("at")
            issues.require(at is not None, "abort_timing")
            if at is not None and not any(
                s["elapsed_s"] <= at and s["cycles"] == ack.get("progress") for s in record["samples"]
            ):
                issues.fail.add("abort_progress")
        grouped = unique_events(record, issues)
        signals = {j["serial"]: j for j in evidence["jobs"]}
        jobs = {j["device_serial"]: j for j in run["jobs"]}
        matrix = {d["device_serial"]: d for d in run["devices"]}
        if len(jobs) != len(run["jobs"]) or len(matrix) != len(run["devices"]) or (jobs.keys() | matrix.keys()) - expected.keys():
            issues.fail.add("foreign_or_duplicate_job")
        issues.require(jobs.keys() == expected.keys() == matrix.keys() and expected, "job_evidence")
        if len({j["id"] for j in jobs.values()}) != len(jobs):
            issues.fail.add("reused_job")
        for sn, row in sorted(expected.items()):
            result = device(cfg, record, sn, row, grouped[sn], jobs.get(sn, {}), matrix.get(sn, {}),
                            signals.get(sn, {}))
            rows.append(result)
            issues.missing.update(result["missing"])
            issues.fail.update(result["failures"])
            totals[row["host"]] += result["effective"]
        summary = run.get("summary", {})
        issues.compare(summary.get("total"), len(expected), "total")
        if "unknown" in summary:
            issues.compare(summary["unknown"], 0, "unknown_jobs")
        issues.compare(summary.get("failed_only"), int(negative), "failure_scope")
        issues.compare(summary.get("abort_requested"), aborted, "abort_requested")
        if jobs.keys() == expected.keys():
            counts = Counter(j["status"] for j in jobs.values())
            issues.compare(summary.get("completed"), counts["COMPLETED"], "completed")
            issues.compare(summary.get("aborted"), counts["ABORTED"], "aborted")
            if "failed" in summary:
                issues.compare(summary["failed"], counts["FAILED"] + counts["ABORTED"], "failed")
            if aborted and not counts["ABORTED"]:
                issues.fail.add("abort_ineffective")
        if "cycles_done" in summary and "reboot_events" not in issues.missing:
            issues.compare(summary["cycles_done"], sum(totals.values()), "aggregate_cycles")
    validate_timing(cfg, record, issues)
    return dict(number=record["number"], run=record.get("run_id"), evidence=evidence,
                by_host=dict(totals), effective=sum(totals.values()),
                devices=rows, **issues.result())
