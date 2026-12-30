"""Narrow, read-only projections of an admitted lab. Never save raw stderr or SQL rows."""

import json
import os
import re
import subprocess
import threading
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone

from .scenario import RETURN_STEPS, STEPS, check

# Use the logger and the start of its message, not a keyword anywhere in a traceback.
HEADER = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) (?:INFO|WARNING|ERROR) "
                    r"(?:backend\.)?agent\.(\w+) (.+)$")
MESSAGES = {
    "patrol_heartbeat_uploader": (
        ("JOB_NOT_RUNNING", r"patrol_heartbeat_job_not_running job=(?P<job>\d+) cycle=(?P<cycle>\d+)"),
        ("lease_invalid", r"patrol_heartbeat_lease_invalid job=(?P<job>\d+) cycle=(?P<cycle>\d+) status=409"),
    ),
    "patrol_recovery": (
        ("sync_triggered", r"patrol_recovery_sync_triggered job=(?P<job>\d+)"),
        ("NOOP", r"patrol_recovery_decision job=(?P<job>\d+) action=NOOP$"),
        ("ABORT_LOCAL", r"patrol_recovery_decision job=(?P<job>\d+) action=ABORT_LOCAL$"),
    ),
    "recovery_executor": (
        ("RESUME", r"recovery_resume job=(?P<job>\d+)\b"),
        ("CLEANUP", r"recovery_cleanup job=(?P<job>\d+)\b"),
        ("ABORT_LOCAL", r"recovery_abort_local(?:_deferred_cleanup)? job=(?P<job>\d+)\b(?:\s+reason=(?P<reason>\S+))?"),
    ),
    "control_handler": (
        ("control_abort", r"control_abort job_id=(?P<job>\d+) requested=(?P<requested>True|False) force=(?P<force>True|False)"),
    ),
    "pipeline_engine": (
        ("patrol_stop", r"\[Lifecycle\] run=(?P<job>\d+) — patrol heartbeat rejected JOB_NOT_RUNNING, stopping patrol"),
        ("teardown", r"\[Lifecycle\] run=(?P<job>\d+) — executing teardown \(reason: (?P<reason>abort|lease_lost|timeout|patrol_failure)\)"),
        ("package_unavailable", r"\[Lifecycle\] run=(?P<job>\d+) — init failed: package_unavailable\b"),
    ),
    "tool_cache": (
        ("extract_failed", r"tool_cache_extract_failed (?P<tool>\w+)@(?P<version>\d+\.\d+\.\d+): \[Errno (?P<errno>\d+)\]"),
    ),
}


def agent_event(line):
    header = HEADER.match(line)
    if not header:
        return None
    for kind, pattern in MESSAGES.get(header[2], ()):
        match = re.match(pattern, header[3])
        if not match:
            continue
        data = match.groupdict()
        if header[2] == "patrol_recovery" and kind in ("NOOP", "ABORT_LOCAL"):
            data["patrol_decision"] = True
        if header[2] == "recovery_executor" and kind == "ABORT_LOCAL":
            raw_reason = data.pop("reason", None)
            if raw_reason is not None:
                data["reason"] = "abort_requested" if raw_reason == "abort_requested" else "other"
        if "tool" in data and data["tool"] not in STEPS + RETURN_STEPS:
            return None
        for key in data.keys() & {"job", "cycle", "errno"}:
            data[key] = int(data[key])
        for key in data.keys() & {"requested", "force"}:
            data[key] = data[key] == "True"
        # lab and proof use UTC. This timestamp is the log emission, not command delivery.
        at = datetime.strptime(header[1], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=timezone.utc)
        return dict(kind=kind, at=at.isoformat(timespec="milliseconds"), **data)
    return None


class AgentJournal:
    """Only redirect descriptors during single-threaded proof startup, before campaign workers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.events = deque(maxlen=4096)
        self.truncated = False

    @contextmanager
    def capture(self, stack):
        reader, writer = os.pipe()
        thread = threading.Thread(target=self._drain, args=(reader,), daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        saved = os.dup(2)
        try:
            os.dup2(writer, 2)
            yield
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            os.close(writer)

    def _drain(self, reader):
        with os.fdopen(reader, "rb") as stream:
            self.read(stream)

    def read(self, stream):
        for raw in stream:
            try:
                event = agent_event(raw[:2048].decode("utf-8", "replace").rstrip())
            except ValueError:
                continue
            if event:
                with self.lock:
                    if len(self.events) == self.events.maxlen:
                        self.truncated = True
                    self.events.append(event)

    def since(self, start):
        with self.lock:
            events = list(self.events)
            truncated = self.truncated
        if truncated and datetime.fromisoformat(events[0]["at"]).timestamp() >= start:
            raise ValueError("agent_log_truncated")
        return [e for e in events if datetime.fromisoformat(e["at"]).timestamp() >= start]


# Call only on the disposable /tmp socket or in the exact U3 db container. No host DSN.
def audit_query(run):
    check(type(run) is int and run > 0, "invalid_audit_run")
    return f"""
BEGIN READ ONLY;
SET LOCAL statement_timeout = '4s';
SET LOCAL TIME ZONE 'UTC';
SELECT json_strip_nulls(json_build_object(
 'kind', a.action, 'job', j.id, 'at', a.timestamp,
 'interval_s', a.details->'interval_seconds', 'age_s', a.details->'age_seconds',
 'multiplier', a.details->'multiplier', 'pre_heartbeat', a.details->'pre_heartbeat',
 'before', a.details->'from_status', 'after', a.details->'to_status',
 'released', a.details->'lease_released', 'debt', a.details->'lease_converted_to_debt',
 'prior', CASE WHEN a.details->>'prior_status_reason' = 'recovery_resume_unknown' THEN 'recovery_resume_unknown'
               WHEN a.details->>'prior_status_reason' LIKE 'patrol_stall:%' THEN 'patrol_stall'
               WHEN a.details->>'prior_status_reason' IS NOT NULL THEN 'other' END))
FROM job_instance j JOIN audit_logs a ON a.resource_type='job_instance' AND a.resource_id=j.id::text
WHERE j.plan_run_id={run} AND a.details->>'plan_run_id'='{run}'
  AND a.action IN ('patrol_stall_detected','job_running_timeout','job_terminalized')
ORDER BY a.timestamp,a.id;
COMMIT;
""".encode()


def audit_events(command, run, **kwargs):
    output = subprocess.run([*command, "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", "stp", "-d", "stp_p1"],
                            input=audit_query(run), capture_output=True, timeout=7, check=True, **kwargs)
    return [json.loads(line) for line in output.stdout.splitlines()]
