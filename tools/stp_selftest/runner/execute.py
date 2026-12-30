"""One independent pool. Admission, dispatch, evidence sampling and bounded fault cleanup."""

import re
import time
from collections import defaultdict

from .client import TERMINAL, Client, select
from .environment import Window, read_detail, snapshot
from .evidence import capture
from .scenario import Mismatch, check


def returned(d):
    return d["active_lease_type"] is None and d["status"] == "ONLINE" and d["adb_connected"]


def validate_matrix(record, matrix):
    expected = record["expected"]
    seen = set()
    for job in matrix:
        sn = job["device_serial"]
        check(sn in expected and sn not in seen, "unexpected_device")
        seen.add(sn)
        row = expected[sn]
        check((job["device_id"], job["host_id"]) == (row["id"], row["host_id"]), "misassigned_job")
        check(row.setdefault("job_id", job["job_id"]) == job["job_id"], "changed_job")
        check(job["busy_lease_job_id"] in (None, job["job_id"]), "wrong_lease")
        if job["busy_lease_job_id"] == job["job_id"] and job["job_id"]:
            row["claimed"] = True


def collect(record, run, devices, states, elapsed, resources, query_ms):
    expected = record["expected"]
    matrix = run["devices"]
    validate_matrix(record, matrix)
    counts, rates, heartbeats, jobs = {}, {}, {}, {}
    for item in matrix:
        sn = item["device_serial"]
        state = states.get(sn)
        if state and str(state["job_id"]) == str(item["job_id"]):
            counts[sn] = state["cycles_done"]
            record["agents"][sn] = state
        rates[sn] = item["patrol_cycle_count"]
        heartbeats[sn] = item.get("last_heartbeat_at")
        jobs[sn] = dict(leased=item["job_id"] is not None and item["busy_lease_job_id"] == item["job_id"],
                        **select(item, "job_id job_status reason execution_state last_execution_heartbeat_at last_progress_at"))
    previous = record["samples"][-1]["cycles"] if record["samples"] else {}
    progressed = sum(n > previous.get(sn, 0) for sn, n in counts.items())
    record["samples"].append(dict(
        elapsed_s=elapsed, query_ms=query_ms, status=run["status"],
        online=sum(bool(devices[s]["adb_connected"]) for s in expected),
        leased=sum(m["job_id"] is not None and m["busy_lease_job_id"] == m["job_id"] for m in matrix), progressing=progressed,
        waiting=sum(m["job_status"] == "PENDING" for m in matrix),
        cycles=counts, patrol_polls=rates, heartbeat=heartbeats, jobs=jobs, resources=resources))
    record["platform"] = run
    record["returned"] = {s: devices[s] for s in expected}
    return counts


def artifacts(record, shared):
    for job in record.get("platform", {}).get("jobs", []):
        for t in job["traces"]:
            if t.get("filename"):
                file = read_detail(shared, t["filename"])
                if file:
                    record["files"][job["device_serial"]] = file


def should_abort(scenario, record, counts, states):
    if scenario.case != "abort" or "abort" in record:
        return False
    required = scenario.abort_after_accepted
    for e in record["events"]:
        sn = e["serial"]
        if (
            e["event"] == "ready"
            and e["ready"]
            and e["boot_id"] != e["old_boot_id"]
            and counts.get(sn)
            and e["boot_id"] == states[sn]["last_boot_id"]
            and (
                required is None
                or sum(
                    1
                    for x in record["events"]
                    if x["event"] == "reboot_accepted" and x["serial"] == sn
                )
                >= required
            )
        ):
            return True
    return False


def execute(env, scenario, payload, plan_id, devices, serials, record, accepting, publish,
            clock=time.monotonic, sleep=time.sleep):
    grouped = defaultdict(list)
    for sn in serials:
        grouped[devices[sn]["name"]].append(sn)
    target = scenario.target
    inverse = None
    window = None
    began = clock()
    record.update(expected={}, events=[], injections=[], agents={}, files={}, samples=[], plan_id=plan_id,
                  failures=[], missing=[])

    def elapsed():
        return round(clock() - began, 4)

    def mark():
        return dict(elapsed_s=elapsed(), utc_ns=time.time_ns(), monotonic_ns=time.monotonic_ns())

    def control(action):
        host = devices[target]["name"]
        state = env.control(host, action, target)
        info = snapshot(state, host, env.instances[host])[target]
        record["injections"].append(dict(elapsed_s=elapsed(), action=action, **info))
        return info

    try:
        if not accepting():
            record["missed"] = "stopped"
            return
        env.admit()
        client = Client(env.exchange)
        live = client.devices(devices)
        for sn in serials:
            host = devices[sn]["name"]
            check(returned(live[sn]), "device_busy_at_admission")
            record["expected"][sn] = dict(host=host, host_id=devices[sn]["host_id"],
                                          instance=env.instances[host], id=live[sn]["id"])
        ids = [live[s]["id"] for s in serials]
        preview = client.preview(plan_id, payload, ids)
        record["preview"] = dict(device_ids=ids, confirmed=True, patrol_interval_s=payload.get("patrol_interval_seconds"), **{
            step["stage"] + "_test_times": step["params"]["test_times"]
            for step in payload.get("steps", []) if "test_times" in step["params"]})
        window = Window(env.paths, env.instances, devices, serials)
        for host, members in grouped.items():
            initial = snapshot(env.control(host), host, env.instances[host])
            for sn in members:
                check(initial[sn]["ready"] and not initial[sn]["ignore_reboot"], "dirty_device")
                record["expected"][sn]["initial"] = initial[sn]
        if not accepting():
            record["missed"] = "stopped"
            return
        if scenario.case == "reconnect":
            inverse = "online"
            check(not control("offline")["ready"], "offline_not_applied")
            sleep(scenario.window_s)
            after = control(inverse)
            inverse = None
            first = record["expected"][target]["initial"]
            check(after["ready"] and after["transport_id"] != first["transport_id"]
                  and after["generation"] > first["generation"] and after["boot_id"] == first["boot_id"],
                  "reconnect_changed_boot")
            # Re-read current IDs and preview after the link has recovered.
            until = clock() + scenario.settle_s
            while not returned(client.devices(devices)[target]):
                if clock() >= until:
                    raise TimeoutError
                sleep(scenario.poll_s)
            current = client.devices(devices)
            check([current[s]["id"] for s in serials] == ids, "device_replaced")
            preview = client.preview(plan_id, payload, ids)
        if scenario.timing:
            record["timing"] = dict(**client.timing, requested=scenario.model_dump())
        if scenario.case == "ignore-reboot":
            inverse = "allow-reboot"
            check(control("ignore-reboot")["ignore_reboot"], "fault_not_applied")
        if not accepting():
            record["missed"] = "stopped"
            return
        record["dispatch_s"] = elapsed()
        run_id = record["run_id"] = client.dispatch(plan_id, preview)
        publish(record)
        deadline = began + record["dispatch_s"] + scenario.settle_s
        while True:
            if clock() >= deadline:
                raise TimeoutError
            if inverse and elapsed() - record["injections"][0]["elapsed_s"] >= scenario.window_s:
                control(inverse)
                inverse = None
            observed, states, resources = env.observe(grouped)
            start = clock()
            run = client.read(run_id, plan_id)
            live = client.devices(devices)
            counts = collect(record, run, live, states, elapsed(), resources, round((clock() - start) * 1000, 2))
            window.read(record)
            for sn in serials:
                check(live[sn]["id"] == record["expected"][sn]["id"], "device_replaced")
            if run["status"] in TERMINAL:
                record.setdefault("terminal_s", elapsed())
                if all(returned(live[s]) for s in serials) and all(observed[s]["ready"] for s in serials):
                    record["returned_s"] = elapsed()
                    break
            elif should_abort(scenario, record, counts, states):
                # Save the last observation, before any request can affect the Agent.
                record["abort_snapshot"] = {
                    sn: select(record["agents"][sn], "job_id serial phase cycles_done last_boot_id confirmed_boots")
                    for sn in counts
                }
                record["abort_request"] = mark()
                ack = client.abort(run_id)
                receipt = mark()
                check(ack["plan_run_id"] == run_id, "foreign_abort")
                record["abort"] = dict(at=receipt["elapsed_s"], utc_ns=receipt["utc_ns"],
                                       monotonic_ns=receipt["monotonic_ns"], progress=counts,
                                       **select(ack, "aborted_jobs abort_requested_jobs already_terminal"))
            publish(record)
            if clock() >= deadline:
                raise TimeoutError
            delay = min(scenario.poll_s, max(0, deadline - clock()))
            if inverse:
                delay = min(delay, max(0, record["injections"][0]["elapsed_s"] + scenario.window_s - elapsed()))
            sleep(delay)
    except Mismatch as exc:
        record["failures"].append(str(exc))
    except Exception as exc:
        code = type(exc).__name__
        if isinstance(exc, RuntimeError) and re.fullmatch(
                r"HTTP [0-9]{3}|guard_stopped|event_gap|ledger_replaced|container_command|host_changed|"
                r"simulator_changed|simulator_unavailable", str(exc)):
            code = str(exc).replace(" ", "_")
        record["missing"].append(code)
    finally:
        # A timeout or user stop is never an implicit force-abort. Always try to remove our own fault.
        if inverse:
            try:
                control(inverse)
            except Exception:
                record["missing"].append("fault_cleanup")
        if window:
            try:
                for host, members in grouped.items():
                    end = snapshot(env.control(host), host, env.instances[host])
                    for sn in members:
                        record["expected"][sn]["end"] = end[sn]
                window.read(record)
            except Mismatch as exc:
                record["failures"].append(str(exc))
            except Exception:
                record["missing"].append("final_events")
        try:
            artifacts(record, env.shared)
        except Exception:
            record["missing"].append("artifact_unreadable")
        if "run_id" in record and record.get("started_at") is not None:
            try:
                record["diagnostics"] = capture(env, record)
            except Mismatch as exc:
                record["failures"].append(str(exc))
            except Exception:
                record["missing"].append("diagnostics_unavailable")
        record["elapsed_s"] = elapsed()
        publish(record)
