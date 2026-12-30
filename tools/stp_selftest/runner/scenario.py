"""Freeze the candidate, device pools and the seven published power-cycle steps."""

import hashlib
import json
import math
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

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


class Timing(BaseModel):
    """Plan and package clocks. The admission and observation clocks live on Scenario."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    profile: Literal["normal", "diagnostic"]
    patrol_interval_s: int = Field(ge=1)
    wait_s: int = Field(ge=1)
    confirm_timeout_s: int = Field(ge=5, le=300)

    @model_validator(mode="after")
    def validate_profile(self):
        if self.profile == "diagnostic":
            check((self.patrol_interval_s, self.wait_s, self.confirm_timeout_s) == (1, 1, 5),
                  "diagnostic_requires_original_timing")
        else:
            check(self.patrol_interval_s > 1, "one_second_is_diagnostic")
        return self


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
    timing: Timing | None = None  # Archives written before #4580 lack timing.
    abort_after_accepted: int | None = Field(default=None, ge=1, le=3)

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if data.get("abort_after_accepted") is None:
            data.pop("abort_after_accepted", None)
        return data

    def fingerprint(self):
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    @model_validator(mode="after")
    def validate_schedule(self):
        check((self.rounds is None) != (self.duration_s is None), "one_schedule_limit")
        check(self.poll_s <= self.settle_s, "poll_exceeds_settle")
        if self.case in ("ignore-reboot", "reconnect"):
            check(self.target and self.window_s and self.window_s <= self.settle_s, "fault_window")
        else:
            check(self.target is None and self.window_s is None, "unexpected_fault")
        if self.case != "abort":
            check(self.abort_after_accepted is None, "unexpected_abort_trigger")
        if self.timing:
            t = self.timing
            minimum = 3 * t.patrol_interval_s + 2 * t.wait_s
            check(t.wait_s <= 35 and minimum < 1200, "plan_timing")
            check(self.settle_s > minimum and self.poll_s < self.settle_s, "settle_budget")
            check(self.max_stall_s and t.patrol_interval_s + t.wait_s < self.max_stall_s < self.settle_s,
                  "stall_budget")
            check(self.poll_s < self.max_stall_s, "poll_exceeds_stall")
            if (self.rounds or 0) > 1 or (self.duration_s or 0) > self.interval_s:
                check(self.interval_s > minimum, "dispatch_overlap")
            if self.case == "ignore-reboot":
                retry = math.ceil(t.confirm_timeout_s / t.patrol_interval_s) * t.patrol_interval_s
                check(self.window_s > 2 * retry and self.settle_s > 3 * retry, "retry_window")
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


def plan(context: Path, versions, name, timing: Timing):
    for path in (TEMPLATE, "tool_manifest.json"):
        check(hashlib.sha256((context / path).read_bytes()).hexdigest() == versions["sha256"][path],
              "template_or_catalog_drift")
    template = json.loads((context / TEMPLATE).read_bytes())
    check(template["lifecycle"]["patrol"]["interval_seconds"] == 60, "template_patrol_drift")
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
        if key == STEPS[4]:
            check(params["boot_timeout_seconds"] == 300, "boot_timeout_drift")
        if key == STEPS[5]:
            check(params["inline_wait_max_seconds"] == 35, "inline_limit_drift")
        if key in STEPS[4:6]:
            params.update(test_times=3, wait_seconds=timing.wait_s,
                          reboot_confirm_timeout_seconds=timing.confirm_timeout_s)
        if key == "log_prepare":
            params["mtk_sublog_cmd"] = None
        steps.append(dict(step_key=key, script_name=key, script_version=source["version"], stage=stage,
                          sort_order=len(steps), retry=source["retry"], params=params,
                          timeout_seconds=source["timeout_seconds"]))
    check(tuple(s["step_key"] for s in steps) == STEPS, "missing_lifecycle_step")
    return dict(name=name, project_key="stp-p1", specialty_key="power-cycle", steps=steps,
                watcher_policy={"enabled": False}, patrol_interval_seconds=timing.patrol_interval_s, timeout_seconds=1200)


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
