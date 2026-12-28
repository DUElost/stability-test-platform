"""P07 return and subsequent claim are independent from the count verdict."""

import json


# Only the known effective/confirmed difference permits an explicit proof-only
# follow-up. No other failure, evidence gap, stop, or new pool can pass this gate.
COUNT_GAPS = {
    "agent_count",
    "agent_final_boot",
    "file_boot_ids",
    "file_count",
    "platform_count",
    "abort_effective_gap",
}


def can_reclaim(result):
    if (
        result["case"] != "abort"
        or result["missing"]
        or set(result["failures"]) - COUNT_GAPS
        or len(result["rounds"]) != 1
    ):
        return False
    row = result["rounds"][0]
    jobs = row["evidence"]["jobs"]
    if not jobs or len(jobs) != len(row["devices"]):
        return False
    for job in jobs:
        terminals = [e for e in job["events"] if e["kind"] == "job_terminalized"]
        if not (
            job["status"] == "ABORTED"
            and job["source"] == "runner_abort"
            and job["released"]
            and job["no_active_lease"]
            and len(terminals) == 1
            and terminals[0].get("debt") is False
        ):
            return False
    return all(
        d["effective"] >= d["platform"] == d["abort"]["confirmed"] == d["abort"]["saved"]
        and (not d["failures"] or "abort_effective_gap" in d["failures"])
        for d in row["devices"]
    )


def check_reclaim(first, second, issues):
    """Use already judged, single-round archives. IDs alone are local to one lab."""

    def load(folder, name):
        path = folder / name
        if path.resolve() != path.absolute():
            raise ValueError("indirect_archive")
        return json.loads(path.read_bytes())

    old, new = (load(folder, "index.json") for folder in (first, second))
    for index in (old, new):
        if len(index["rounds"]) != 1:
            issues.fail.add("reclaim_round_count")
            return []
    if (old["config"]["case"], new["config"]["case"]) != ("abort", "normal"):
        issues.fail.add("reclaim_scenarios")
    for field in ("manifest", "versions", "plan_id"):
        issues.compare(new.get(field), old[field], "reclaim_" + field)
    issues.compare(new["config"].get("candidate"), old["config"].get("candidate"), "reclaim_candidate")
    issues.compare(new["config"].get("plan_id"), old["plan_id"], "reclaim_plan_reuse")
    if old["config"].get("timing") != new["config"].get("timing"):
        issues.fail.add("reclaim_timing")
    a, b = (load(folder, "round-00001.json") for folder in (first, second))
    if a["run_id"] == b["run_id"]:
        issues.fail.add("reclaim_same_run")
    if b["started_at"] + b["dispatch_s"] < a["started_at"] + a.get("returned_s", a["elapsed_s"]):
        issues.fail.add("reclaim_before_return")
    devices = []
    issues.compare(set(b["expected"]), set(a["expected"]), "reclaim_pool")
    previous = {e.get("job_id") for e in a["expected"].values()}
    filenames = {f["filename"] for f in a["files"].values()}
    for sn, row in sorted(b["expected"].items()):
        if sn not in a["expected"]:
            continue
        before = a["expected"][sn]
        for field in ("host", "host_id", "instance", "id"):
            issues.compare(row.get(field), before[field], "reclaim_" + field)
        issues.compare(row["initial"].get("boot_id"), before["end"]["boot_id"], "reclaim_boot")
        issues.require(before.get("claimed") and row.get("claimed"), "reclaim_unobserved")
        if row.get("job_id") in previous or b["files"].get(sn, {}).get("filename") in filenames:
            issues.fail.add("reclaim_reused_job_or_file")
        devices.append(dict(serial=sn, previous_job=before["job_id"], job=row["job_id"]))
    return devices
