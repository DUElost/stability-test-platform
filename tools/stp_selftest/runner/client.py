"""User-facing API only. Never retry a dispatch with an uncertain response."""

import json
import re
from datetime import datetime

from .scenario import STEPS, check, verify_plan, verify_preview

TERMINAL = {"FAILED", "SUCCESS", "PARTIAL_SUCCESS"}


def select(obj, keys):
    return {k: obj[k] for k in keys.split() if k in obj}


def inventory(rows, devices):
    check(len(rows) == len(devices) and {d["serial"] for d in rows} == set(devices)
          and len({d["id"] for d in rows}) == len(rows), "inventory_mismatch")
    result = {}
    for d in rows:
        sn = d["serial"]
        check(d["host_id"] == devices[sn]["host_id"] and d["project_key"] == "stp-p1", "device_misbound")
        result[sn] = select(d, "id host_id adb_connected adb_state status active_lease_type last_seen")
        result[sn]["returns"] = {k: select(v, "state job_id disarm_result") for k, v in
                                 (d.get("return_state") or {}).items() if k in ("gpu", "usb_net", "power-cycle")}
    return result


def trace(t):
    clean = select(t, "id job_id stage step_id event_type status exit_code original_ts")
    if t["step_id"] not in STEPS[4:] or not t.get("output"):
        return clean
    try:
        output = json.loads(t["output"])
    except (TypeError, ValueError):
        return clean
    if t["step_id"] == STEPS[5]:
        clean["progress"] = select(output.get("progress", {}), "observed cycles_done expected_cycles")
    metrics = output.get("metrics", {})
    clean["metrics"] = select(metrics, "test_times initial_boot_id expected_cycles cycles_done final_status "
                              "run_id driver reboot_failures result_bytes device_online_on_finish")
    if "detail_uri" in output:
        path = output["detail_uri"]
        check(isinstance(path, str) and re.fullmatch(
            r"/shared/control/power-cycle/legacy/results/powercycle_adb_\d{8}_\d{6}_P1H0[1-5]D\d{2}\.json", path),
            "foreign_artifact")
        clean["filename"] = path.rsplit("/", 1)[1]
    return clean


REASONS = ("job_not_running", "recovery_resume_unknown", "patrol_stall", "job_running_timeout",
           "unknown_grace_timeout", "package_unavailable", "init_return_check", "lease_lost",
           "device_lease_not_held", "offline", "force_abort", "patrol_failure", "abort", "timeout")
STATES = {"WAITING_EXECUTION_SLOT", "EXECUTING_STEP", "PATROL_SLEEP", "WAITING_BARRIER", "EXECUTING_DISARM"}


def timestamp(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            return dt if dt.utcoffset() is not None else None
        except ValueError:
            pass
    return None


def job_clocks(job, fields):
    return {field: dt.isoformat() if (dt := timestamp(job.get(field))) else None
            for field in fields if field in job}


def reason_code(reason):
    # Free text can contain paths, output and secrets. Never export it.
    if not reason:
        return None
    value = str(reason).lower()
    return next((code for code in REASONS if re.search(rf"\b{code}\b", value)), "other")


def job_record(j):
    data = select(j, "id device_id device_serial host_id plan_id plan_run_id status started_at ended_at")
    data.update(job_clocks(j, ("last_execution_heartbeat_at", "last_progress_at")))
    data["traces"] = [trace(t) for t in j["step_traces"]
                      if (t["step_id"] in STEPS or t["step_id"].startswith("return_check."))
                      and t["event_type"] != "STARTED"]
    starts = [select(t, "job_id step_id original_ts") for t in j["step_traces"]
              if t["step_id"] in STEPS and t["event_type"] == "STARTED"]
    if starts:
        data["step_starts"] = starts
    if j["status"] in ("ABORTED", "FAILED"):
        terminal = reason_code(j.get("status_reason"))
        if terminal and terminal != "other":
            data["terminal_reason"] = data["failure"] = terminal
        else:
            reasons = " ".join(str(t.get("error_message")) for t in j["step_traces"])
            data["failure"] = reason_code(reasons) or "other"
    return data


def matrix_record(item, job, run_id, plan_id):
    row = select(item, "job_id device_id device_serial host_id job_status busy_lease_job_id "
                       "patrol_cycle_count current_step")
    row.update(job_clocks(item, ("last_heartbeat_at",)))
    row["reason"] = reason_code(item.get("status_reason"))
    # The two HTTP reads are not atomic. A newly created job can be absent from the first.
    if job:
        check((job["plan_run_id"], job["plan_id"], job["host_id"], job["device_id"]) ==
              (run_id, plan_id, item["host_id"], item["device_id"]), "foreign_execution")
        row.update(job_clocks(job, ("last_execution_heartbeat_at", "last_progress_at")))
        state = job.get("execution_state")
        row["execution_state"] = state if state in STATES else None
    return row


def plan_clocks(interval, timeout, steps):
    return dict(patrol_interval_s=interval, plan_timeout_s=timeout,
                **{stage: select(step["params"], "test_times wait_seconds reboot_confirm_timeout_seconds "
                                                 "inline_wait_max_seconds boot_timeout_seconds")
                   for stage, step in zip(("setup", "patrol"), steps[4:6], strict=True)})


class Client:
    def __init__(self, exchange):
        self.exchange = exchange
        self.token = ""
        self.token = self.call("/auth/token")["access_token"]

    def call(self, path, body=None):
        result = self.exchange(path, body, self.token)
        if isinstance(result, dict) and "http_error" in result:
            raise RuntimeError(f"HTTP {result['http_error']}")
        return result["data"] if isinstance(result, dict) and "data" in result else result

    def plan(self, payload, plan_id):
        actual = self.call(f"/plans/{plan_id}") if plan_id else self.call("/plans", payload)
        verify_plan(payload, actual)
        check(not plan_id or actual["id"] == plan_id, "plan_id")
        return actual["id"]

    def devices(self, devices):
        return inventory(self.call("/devices?projection=list&include_stale=true&include_retired=true"), devices)

    def preview(self, plan_id, expected, ids):
        saved = self.call(f"/plans/{plan_id}")
        verify_plan(expected, saved)
        raw = self.call(f"/plans/{plan_id}/run/preview", {"device_ids": ids})
        fingerprint = verify_preview(expected, raw, plan_id, ids)
        life = raw["lifecycle"]
        self.timing = dict(
            plan=plan_clocks(saved["patrol_interval_seconds"], saved["timeout_seconds"],
                             sorted(saved["steps"], key=lambda s: s["sort_order"])),
            preview=plan_clocks(life["patrol"]["interval_seconds"], life["timeout_seconds"],
                                [*life["init"], *life["patrol"]["steps"], *life["teardown"]]))
        return {"device_ids": ids, "confirmation_fingerprint": fingerprint}

    def dispatch(self, plan_id, payload):
        return self.call(f"/plans/{plan_id}/run", payload)["id"]

    def abort(self, run_id):
        return self.call(f"/plan-runs/{run_id}/abort", {"force": False, "reason": "stp_selftest_after_progress"})

    def read(self, run_id, plan_id):
        path = f"/plan-runs/{run_id}"
        run = self.call(path + "?include_jobs=true")
        check(run["id"] == run_id and run["plan_id"] == plan_id, "cross_run")
        result = select(run, "id plan_id status device_count started_at ended_at enqueued_at")
        result["summary"] = select(run.get("result_summary") or {},
                                   "total completed failed failed_only aborted abort_requested unknown cycles_done")
        matrix = self.call(path + "/devices")
        check(matrix["plan_run_id"] == run_id, "cross_matrix")
        jobs = {job["id"]: job for job in run.get("jobs", [])}
        check(len(jobs) == len(run.get("jobs", [])), "duplicate_execution")
        result["devices"] = [matrix_record(x, jobs.get(x["job_id"]), run_id, plan_id) for x in matrix["devices"]]
        if run["status"] in TERMINAL:
            result["jobs"] = [job_record(j) for j in self.call(path + "/jobs")]
        return result
