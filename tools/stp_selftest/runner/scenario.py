"""Freeze the candidate, device pools and the seven published power-cycle steps."""

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

POS = Annotated[float, Field(gt=0, allow_inf_nan=False)]
STEPS = ("check_device", "sync_device_time", "unisoc_sysdump_config", "log_prepare",
         "powercycle_adb_setup", "powercycle_adb_patrol", "powercycle_adb_finish")
RETURN_STEPS = ("powercycle_disarm", "gpu_disarm", "teardown_network")
TEMPLATE = "backend/schemas/pipeline_templates/powercycle_adb.json"


class Mismatch(ValueError):
    """A positive contradiction, including a foreign target. Never downgrade to missing."""


def check(condition, code):
    if not condition:
        raise Mismatch(code)


class Scenario(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    candidate: str = Field(pattern=r"^[a-f0-9]{40}$")
    stage: Literal["1x1", "1x10", "5x10"]
    case: Literal["normal", "ignore-reboot", "reconnect", "abort"]
    pools: list[list[str]] | Literal["all"] = "all"
    concurrency: int = Field(default=1, ge=1, le=50)
    interval_s: POS
    rounds: int | None = Field(default=None, ge=1)
    duration_s: POS | None = None
    settle_s: POS
    poll_s: POS = 2.0
    plan_id: int | None = Field(default=None, ge=1)
    target: str | None = None
    window_s: POS | None = None
    max_stall_s: POS | None = None

    @model_validator(mode="after")
    def validate_schedule(self):
        check((self.rounds is None) != (self.duration_s is None), "one_schedule_limit")
        check(self.poll_s <= self.settle_s, "poll_exceeds_settle")
        if self.case in ("ignore-reboot", "reconnect"):
            check(self.target and self.window_s and self.window_s <= self.settle_s, "fault_window")
        else:
            check(self.target is None and self.window_s is None, "unexpected_fault")
        return self

    def resolve(self, manifest, versions):
        check(self.candidate == versions["candidate"], "candidate_mismatch")
        check(manifest["stage"] == self.stage and manifest["api"] == "http://server:8000"
              and manifest["specialty_key"] == "power-cycle" and manifest["project_key"] == "stp-p1",
              "foreign_manifest")
        devices = {d["serial"]: row for row in manifest["hosts"] for d in row["devices"]}
        hosts, count = map(int, self.stage.split("x"))
        check(all(d["serial"] == f"P1H{h:02d}D{i:02d}"
                  for h, host in enumerate(manifest["hosts"], 1)
                  for i, d in enumerate(host["devices"], 1)), "foreign_serial")
        check(len(manifest["hosts"]) == hosts and len(devices) == hosts * count and
              all(len(h["devices"]) == count for h in manifest["hosts"]), "bad_inventory")
        pools = [sorted(devices)] if self.pools == "all" else self.pools
        flat = [s for group in pools for s in group]
        check(all(pools) and len(pools) >= self.concurrency and len(flat) == len(set(flat))
              and set(flat) <= devices.keys(), "invalid_or_overlapping_pool")
        if self.target:
            check(self.target in flat and len(pools) == 1, "fault_target")
        return pools, devices


def lifecycle_steps(lifecycle):
    for stage in ("init", "patrol", "teardown"):
        for step in (lifecycle["patrol"]["steps"] if stage == "patrol" else lifecycle[stage]):
            yield stage, step


def plan(context: Path, versions, name):
    for path in (TEMPLATE, "tool_manifest.json"):
        check(hashlib.sha256((context / path).read_bytes()).hexdigest() == versions["sha256"][path],
              "template_or_catalog_drift")
    template = json.loads((context / TEMPLATE).read_bytes())
    catalog = json.loads((context / "tool_manifest.json").read_bytes())["tools"]
    check(set(versions["packages"]) == set(STEPS + RETURN_STEPS), "package_set")
    for key, package in versions["packages"].items():
        version = package["version"]
        registered = [e for e in catalog[key]["versions"] if e["version"] == version and not e["retired"]]
        archive = context / "packages" / key / (version + ".tar.gz")
        check(len(registered) == 1 and hashlib.sha256(archive.read_bytes()).hexdigest() ==
              package["sha256"] == registered[0]["package_sha256"], "package_drift")
    steps = []
    for stage, source in lifecycle_steps(template["lifecycle"]):
        key = source["step_id"]
        check(source["action"] == "script:" + key and
              source["version"] == versions["packages"][key]["version"], "script_drift")
        params = dict(source["params"])
        if key in STEPS[4:6]:
            params.update(test_times=3, wait_seconds=1, reboot_confirm_timeout_seconds=5)
        if key == "log_prepare":
            params["mtk_sublog_cmd"] = None
        steps.append(dict(step_key=key, script_name=key, script_version=source["version"], stage=stage,
                          sort_order=len(steps), retry=source["retry"], params=params,
                          timeout_seconds=source["timeout_seconds"]))
    check(tuple(s["step_key"] for s in steps) == STEPS, "missing_lifecycle_step")
    return dict(name=name, project_key="stp-p1", specialty_key="power-cycle", steps=steps,
                watcher_policy={"enabled": False}, patrol_interval_seconds=1, timeout_seconds=1200)


def verify_plan(expected, actual):
    for field in ("project_key", "specialty_key", "watcher_policy", "patrol_interval_seconds", "timeout_seconds"):
        check(actual[field] == expected[field], "foreign_plan")
    check(not any(actual.get(key) for key in ("next_plan_id", "on_fail_plan_id", "suite_name")), "chained_plan")
    ordered = sorted(actual["steps"], key=lambda s: s["sort_order"])
    check(len(ordered) == len(expected["steps"]), "step_count")
    for step, observed in zip(expected["steps"], ordered, strict=True):
        check(observed["enabled"] and all(observed[key] == value for key, value in step.items()), "step_drift")


def verify_preview(expected, preview, plan_id, ids):
    check(preview["plan_id"] == plan_id and sorted(preview["device_ids"]) == sorted(ids)
          and len(ids) == len(set(ids)) == preview["device_count"] == preview["job_count"]
          and not preview.get("warnings"), "preview_targets")
    life = preview["lifecycle"]
    check(life["patrol"]["interval_seconds"] == expected["patrol_interval_seconds"] and
          life["timeout_seconds"] == expected["timeout_seconds"], "preview_timing")
    actual = list(lifecycle_steps(life))
    check(len(actual) == len(expected["steps"]), "preview_count")
    for step, (stage, seen) in zip(expected["steps"], actual, strict=True):
        check((stage, seen["step_id"], seen["action"], seen["version"], seen["retry"], seen["timeout_seconds"])
              == (step["stage"], step["step_key"], "script:" + step["script_name"], step["script_version"],
                  step["retry"], step["timeout_seconds"]), "preview_step")
        check(all(key in seen["params"] and seen["params"][key] == value
                  for key, value in step["params"].items()), "preview_params")
    check(preview["confirmation_fingerprint"], "confirmation_missing")
    return preview["confirmation_fingerprint"]
