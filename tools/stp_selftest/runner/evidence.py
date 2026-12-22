"""Join observations by round and device identity. This module never contacts a live service."""

from collections import defaultdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .client import REASONS, STATES, job_clocks, select, timestamp
from .scenario import RETURN_STEPS, STEPS, Mismatch

Status = Literal["PENDING", "RUNNING", "UNKNOWN", "FAILED", "ABORTED", "COMPLETED"]
AUDIT = {"patrol_stall_detected", "job_running_timeout", "job_terminalized"}
ACTIONS = {"RESUME", "CLEANUP", "ABORT_LOCAL", "NOOP"}
CLOCKS = {
    "sample": "runner monotonic seconds from round start, rounded to 0.0001 s",
    "utc_ns": "runner wall clock in Unix nanoseconds; resolution is not synchronization",
    "api": "server ISO 8601 timestamps, observed at poll time",
    "audit": "PostgreSQL UTC, up to microseconds",
    "agent": "Agent log emission UTC, milliseconds; teardown records the start of cleanup",
    "archive": "independent projection, UTC where available, null means no timestamp",
}


class Signal(BaseModel):
    """Allow only projected observations, never credential-bearing recovery payloads or free text."""

    model_config = ConfigDict(strict=True, extra="forbid")
    kind: Literal["patrol_stall_detected", "job_running_timeout", "job_terminalized",
                  "JOB_NOT_RUNNING", "lease_invalid", "sync_triggered", "RESUME", "CLEANUP",
                  "ABORT_LOCAL", "NOOP", "control_abort", "patrol_stop", "teardown",
                  "package_unavailable", "extract_failed", "terminal_reason"]
    job: int | None = None
    at: str | None = None
    cycle: int | None = None
    requested: bool | None = None
    force: bool | None = None
    before: Status | None = None
    after: Status | None = None
    released: bool | None = None
    debt: bool | None = None
    prior: Literal["recovery_resume_unknown", "patrol_stall", "other"] | None = None
    reason: Literal["abort", "lease_lost", "timeout", "patrol_failure", "job_not_running"] | None = None
    interval_s: int | None = None
    age_s: int | None = None
    multiplier: int | None = None
    pre_heartbeat: bool | None = None
    patrol_decision: bool | None = None
    tool: str | None = None
    version: str | None = Field(None, pattern=r"^\d+\.\d+\.\d+$", max_length=32)
    errno: int | None = None

    @field_validator("at")
    @classmethod
    def valid_time(cls, value):
        if value is not None:
            dt = timestamp(value)
            if not dt:
                raise ValueError("invalid_clock")
            return dt.isoformat()
        return None

    @field_validator("tool")
    @classmethod
    def known_package(cls, value):
        if value not in STEPS + RETURN_STEPS:
            raise ValueError("unknown_package")
        return value

    @model_validator(mode="after")
    def required_fields(self):
        if self.kind == "extract_failed":
            if not self.tool or not self.version or self.errno is None:
                raise ValueError("missing_package")
        elif self.job is None:
            raise ValueError("missing_job")
        if self.kind == "job_terminalized" and not (self.before and self.after):
            raise ValueError("missing_transition")
        if self.kind == "terminal_reason" and not self.reason:
            raise ValueError("missing_reason")
        return self


def scope(record, sn):
    row = record["expected"][sn]
    return dict(serial=sn, job=row.get("job_id"), device=row["id"], host=row["host"],
                host_id=row["host_id"], instance=row["instance"])


def envelope(record, project):
    return dict(schema=1, project=project, number=record["number"], run=record["run_id"], plan=record["plan_id"])


def capture(env, record):
    """Collect before hashing this round. Job numbers are unique only inside one admitted lab."""
    data = dict(**envelope(record, env.manifest["project"]), jobs={}, unassigned=[], gaps=[])
    owners = {}
    for sn in record["expected"]:
        key = scope(record, sn)
        if key["job"] is not None:
            owners[key["job"]] = sn
            data["jobs"][sn] = dict(**key, events=[])

    def append(raw, host=None):
        event = Signal.model_validate(raw)
        sn = owners.get(event.job)
        if sn is None:
            if host and event.kind == "extract_failed" and event.job is None:
                data["unassigned"].append(dict(host=host, instance=env.instances[host],
                                               event=event.model_dump(exclude_none=True)))
            if not host:
                raise Mismatch("foreign_audit_job")
            # Other pools may be running on this host at the same time.
            return
        bucket = data["jobs"][sn]
        if host and (host != bucket["host"] or env.instances[host] != bucket["instance"]):
            raise Mismatch("foreign_diagnostic")
        bucket["events"].append(event.model_dump(exclude_none=True))

    try:
        for event in env.audit(record["run_id"]):
            append(event)
    except Mismatch:
        raise
    except Exception:
        data["gaps"].append("audit_unavailable")
    for host in sorted({row["host"] for row in record["expected"].values()}):
        try:
            for event in env.signals(host, record["started_at"]):
                append(event, host)
        except Mismatch:
            raise
        except Exception:
            data["gaps"].append("agent_log_unavailable:" + host)
    for bucket in data["jobs"].values():
        bucket["events"].sort(key=lambda event: timestamp(event["at"]))
    return data


def observations(record, sn):
    history = []
    stamps = []
    for sample in record["samples"]:
        when = timestamp(sample.get("heartbeat", {}).get(sn))
        if when and (not stamps or when > stamps[-1]):
            stamps.append(when)
        row = sample.get("jobs", {}).get(sn, {})
        if row and row.get("job_id") != record["expected"][sn].get("job_id"):
            raise Mismatch("foreign_sample_job")
        item = dict(patrol_at=when.isoformat() if when else None, patrol_count=sample.get("patrol_polls", {}).get(sn),
                    confirmed=sample["cycles"].get(sn), **select(row, "job_status leased"))
        if row.get("reason") in REASONS:
            item["reason"] = row["reason"]
        if row.get("execution_state") in STATES:
            item["execution_state"] = row["execution_state"]
        item.update(job_clocks(row, ("last_execution_heartbeat_at", "last_progress_at")))
        if not history or history[-1]["observed"] != item:
            history.append(dict(elapsed_s=sample["elapsed_s"], observed=item))
    gaps = [round((b - a).total_seconds(), 6) for a, b in zip(stamps, stamps[1:], strict=False)]
    return history, gaps


def per_job(record, sn, job, events, legacy):
    history, gaps = observations(record, sn)
    kinds = defaultdict(list)
    for event in events:
        kinds[event["kind"]].append(event)
    terminal = (kinds["job_terminalized"] or [{}])[-1]
    reason = (kinds["terminal_reason"] or [{}])[-1].get("reason") or job.get("terminal_reason")
    if reason not in REASONS:
        reason = None
    abort = record.get("abort", {})
    acknowledged = scope(record, sn)["job"] in (abort.get("aborted_jobs", []) + abort.get("abort_requested_jobs", []))
    origin = None
    missing = []
    if job.get("status") == "ABORTED":
        if reason == "job_not_running" or kinds["patrol_stop"]:
            origin = "job_not_running"
        elif reason in ("lease_lost", "device_lease_not_held") or any(
                e.get("reason") == "lease_lost" for e in kinds["teardown"]):
            origin = "lease_lost"
        elif kinds["ABORT_LOCAL"]:
            origin = "ABORT_LOCAL"
        elif acknowledged:
            origin = "runner_abort"
        elif any(e.get("requested") for e in kinds["control_abort"]):
            origin = "control_abort"
        else:
            missing.append("abort_source")
        if not terminal:
            missing.append("terminal_audit")
        if not kinds["patrol_stop"] and not kinds["teardown"]:
            missing.append("agent_stop")
        if acknowledged and not kinds["control_abort"]:
            missing.append("agent_abort_receipt")
    if legacy and job.get("status") == "ABORTED":
        missing.append("legacy_job_samples")
    if (origin == "job_not_running" or terminal.get("prior") == "recovery_resume_unknown") and not kinds["sync_triggered"]:
        missing.append("sync_trigger")
    actions = [e["kind"] for e in events if e["kind"] in ACTIONS]
    if (kinds["sync_triggered"] or terminal.get("prior") == "recovery_resume_unknown") and not actions:
        missing.append("recovery_action")
    if job.get("status") == "ABORTED" and origin is None:
        if not kinds["patrol_stall_detected"]:
            missing.append("stall_audit_unknown")
        if not kinds["JOB_NOT_RUNNING"] and not kinds["lease_invalid"]:
            missing.append("heartbeat_409_unknown")
        if not kinds["sync_triggered"]:
            missing.append("sync_trigger_unknown")
            if not actions:
                missing.append("recovery_action_unknown")
    if kinds["JOB_NOT_RUNNING"] and not kinds["patrol_stall_detected"] and not kinds["job_running_timeout"]:
        missing.append("timeout_audit_unknown")
    if not legacy and job.get("status") in ("COMPLETED", "FAILED") and not terminal:
        missing.append("terminal_audit")
    last = job_clocks(job, ("last_execution_heartbeat_at", "last_progress_at", "ended_at"))
    device = record.get("returned", {}).get(sn, {})
    released = device["active_lease_type"] is None if "active_lease_type" in device else None
    return dict(**scope(record, sn), status=job.get("status"), terminal_reason=reason, prior=terminal.get("prior"),
                terminal_clocks=last, no_active_lease=released,
                source=origin, runner_acknowledged=acknowledged, released=terminal.get("released"),
                actions=actions, events=events, history=history, observed_patrol_gaps_s=gaps, gaps=missing)


def explain(record, issues, project=None, supplement=None):
    """Replay separately from the business checks so malformed diagnostics cannot mask a failure."""
    run = record.get("platform", {})
    legacy = "diagnostics" not in record
    source = record.get("diagnostics", {}) if supplement is None else supplement
    extra = dict(project=project, clocks=CLOCKS, jobs=[], unassigned=[],
                 patrol_interval_s=record.get("preview", {}).get("patrol_interval_s"),
                 request=select(record.get("abort_request", {}), "elapsed_s utc_ns"),
                 receipt_s=record.get("abort", {}).get("at"), receipt_utc_ns=record.get("abort", {}).get("utc_ns"))
    try:
        if source:
            if project is None:
                project = extra["project"] = source["project"]
            key = envelope(record, project)
            if select(source, " ".join(key)) != key or (supplement is not None and not legacy):
                issues.fail.add("foreign_diagnostics")
                source = {}
        expected = record["expected"]
        jobs = {job["device_serial"]: job for job in run.get("jobs", [])}
        buckets = source.get("jobs", {})
        if set(buckets) - expected.keys():
            issues.fail.add("foreign_diagnostic_job")
        source_gaps = source.get("gaps", [])
        for gap in source_gaps:
            issues.missing.add("audit_unavailable" if gap == "audit_unavailable" else "agent_log_unavailable")
        for sn in sorted(expected):
            key = scope(record, sn)
            bucket = buckets.get(sn)
            events = []
            if bucket is not None:
                if select(bucket, " ".join(key)) != key:
                    issues.fail.add("foreign_diagnostic_job")
                else:
                    for raw in bucket["events"]:
                        try:
                            signal = Signal.model_validate(raw)
                        except ValueError:
                            issues.missing.add("invalid_diagnostics")
                            continue
                        if signal.job != key["job"] or signal.job is None:
                            issues.fail.add("foreign_diagnostic_job")
                            continue
                        clock = "audit" if signal.kind in AUDIT else "agent"
                        if supplement is not None:
                            clock = "archive"
                        elif not signal.at:
                            issues.missing.add("diagnostic_time")
                        events.append(dict(clock=clock, **signal.model_dump(exclude_none=True)))
            elif not legacy:
                issues.missing.add("job_diagnostics")
            item = per_job(record, sn, jobs.get(sn, {}), events, legacy)
            if "audit_unavailable" in source_gaps:
                item["gaps"].append("audit_unavailable")
            if "agent_log_unavailable:" + key["host"] in source_gaps:
                item["gaps"].append("agent_log_unavailable")
            for event in events:
                if event["kind"] == "job_terminalized" and item["status"] and event.get("after") != item["status"]:
                    issues.fail.add("terminal_audit_contradiction")
            extra["jobs"].append(item)
            # A legacy ordinary abort with a valid receipt did not require a log channel.
            if not legacy or item["source"] != "runner_abort":
                issues.missing.update(item["gaps"])
        for raw in source.get("unassigned", []):
            event = Signal.model_validate(raw["event"])
            if (event.job is not None or event.kind != "extract_failed" or not any(
                    (row["host"], row["instance"]) == (raw["host"], raw["instance"]) for row in expected.values())):
                issues.fail.add("foreign_diagnostic_job")
                continue
            extra["unassigned"].append(dict(host=raw["host"], instance=raw["instance"],
                                            event=event.model_dump(exclude_none=True)))
    except Mismatch as exc:
        issues.fail.add(str(exc))
    except (TypeError, KeyError, AttributeError, ValueError):
        issues.missing.add("invalid_diagnostics")
    return extra
