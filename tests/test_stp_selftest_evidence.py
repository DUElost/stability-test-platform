"""#4577. Reuse U4's offline sample and the allowlisted 5-job audit excerpt."""

import hashlib
import io
import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from test_stp_selftest_runner import sample
from tools.stp_selftest.runner import (
    campaign,
    client,
    diagnostics,
    environment,
    evidence,
    execute,
    judge,
    report,
    scenario,
)
from tools.stp_selftest.runner.__main__ import main

SN = "P1H01D01"
AT = "2026-12-21T07:32:39.325+00:00"
SECRET = "private-value-must-not-leak"


def logged(name, msg):
    return diagnostics.agent_event(f"2026-12-21 07:32:39,325 INFO agent.{name} {msg}")


def lab(*events, audit=()):
    return SimpleNamespace(
        manifest={"project": "stp-p1-test"},
        instances={"H01": "H01"},
        signals=lambda host, since: list(events),
        audit=lambda run: list(audit),
    )


def failed():
    cfg, manifest, r = sample()
    r["started_at"] = 1
    r["platform"]["jobs"][0]["status"] = "ABORTED"
    r["platform"]["devices"][0]["job_status"] = "ABORTED"
    r["platform"]["status"] = "FAILED"
    return cfg, manifest, r


def archive(path, cfg, manifest, r):
    campaign.save(path / "round-00001.json", r)
    digest = hashlib.sha256((path / "round-00001.json").read_bytes()).hexdigest()
    campaign.save(
        path / "index.json",
        dict(
            config=cfg.model_dump(),
            complete=True,
            stopped=False,
            scheduled=1,
            sent=1,
            missed=dict(busy=0, late=0, stopped=0),
            versions={"candidate": cfg.candidate},
            manifest=manifest,
            plan_id=7,
            rounds=[dict(number=1, pool=0, run_id=8, sha256=digest)],
        ),
    )
    return digest


def recovery():
    return lab(
        logged("patrol_heartbeat_uploader", "patrol_heartbeat_job_not_running job=101 cycle=3"),
        logged("patrol_recovery", "patrol_recovery_sync_triggered job=101"),
        logged(
            "pipeline_engine",
            "[Lifecycle] run=101 — patrol heartbeat rejected JOB_NOT_RUNNING, stopping patrol",
        ),
        audit=[
            dict(
                job=101,
                at="2026-12-21T07:32:38Z",
                kind="patrol_stall_detected",
                interval_s=1,
                multiplier=3,
                age_s=3,
                pre_heartbeat=False,
            ),
            dict(
                job=101,
                at="2026-12-21T07:32:44Z",
                kind="job_terminalized",
                before="RUNNING",
                after="ABORTED",
                prior="recovery_resume_unknown",
                released=True,
                debt=False,
            ),
        ],
    )


def test_old_abort_with_and_without_bound_diagnostics(tmp_path, monkeypatch):
    cfg, manifest, r = failed()
    digest = archive(tmp_path, cfg, manifest, r)
    base = report.summarize(tmp_path)
    assert base["status"] == "FAIL"
    job = base["rounds"][0]["evidence"]["jobs"][0]
    assert not job["source"] and {"terminal_audit", "abort_source", "legacy_job_samples"} <= set(
        job["gaps"]
    )
    extra = dict(evidence.capture(recovery(), r), round_sha256=digest)
    path = tmp_path / "supplement.json"
    campaign.save(path, extra)
    monkeypatch.setattr(
        sys, "argv", ["runner", "replay", str(tmp_path), "--diagnostics", str(path)]
    )
    monkeypatch.setattr(diagnostics.subprocess, "run", lambda *_a, **_kw: pytest.fail("online"))
    assert main() == 1
    first = [(tmp_path / name).read_bytes() for name in ("report.json", "report.md")]
    job = json.loads(first[0])["rounds"][0]["evidence"]["jobs"][0]
    assert job["source"] == "job_not_running" and job["prior"] == "recovery_resume_unknown"
    assert job["actions"] == [] and "recovery_action" in job["gaps"]
    assert [e["kind"] for e in job["events"]] == [
        "patrol_stall_detected",
        "JOB_NOT_RUNNING",
        "sync_triggered",
        "patrol_stop",
        "job_terminalized",
    ]
    assert "NOOP" not in first[1].decode() and "sync_triggered" in first[1].decode()
    assert main() == 1
    assert first == [(tmp_path / name).read_bytes() for name in ("report.json", "report.md")]
    assert hashlib.sha256((tmp_path / "round-00001.json").read_bytes()).hexdigest() == digest


@pytest.mark.parametrize(
    "field",
    [
        "round_sha256",
        "project",
        "run",
        "number",
        "plan",
        "instance",
        "host",
        "device",
        "serial",
        "host_id",
        "job",
        "event_job",
    ],
)
def test_same_job_id_cannot_cross_environments_or_rounds(tmp_path, field):
    cfg, manifest, r = sample()
    r["started_at"] = 1
    extra = dict(evidence.capture(recovery(), r), round_sha256=archive(tmp_path, cfg, manifest, r))
    bucket = extra["jobs"][SN]
    if field == "event_job":
        bucket["events"][0]["job"] = 900
    elif field in bucket:
        bucket[field] = SECRET
    else:
        extra[field] = SECRET
    result = report.summarize(tmp_path, extra)
    assert result["status"] == "FAIL"
    assert any("foreign_diagnostic" in s for s in result["failures"])
    assert SECRET not in json.dumps(result["rounds"][0]["evidence"])


@pytest.mark.parametrize(
    "message,kind",
    [
        ("recovery_resume job=101 token=" + SECRET, "RESUME"),
        ("recovery_abort_local_deferred_cleanup job=101 reason=" + SECRET, "ABORT_LOCAL"),
        ("recovery_abort_local job=101 reason=" + SECRET, "ABORT_LOCAL"),
        ("recovery_cleanup job=101 reason=" + SECRET, "CLEANUP"),
    ],
)
def test_explicit_action_only_for_addressed_job(message, kind):
    cfg, _, r = failed()
    env = lab(
        logged("recovery_executor", message),
        logged("recovery_executor", "recovery_resume job=111 token=x"),
    )
    r["diagnostics"] = evidence.capture(env, r)
    result = judge.verdict(cfg, r)
    assert result["evidence"]["jobs"][0]["actions"] == [kind]
    assert SECRET not in json.dumps([r, result])
    assert logged("recovery_executor", "recovery_sync_complete active_jobs=101") is None
    assert logged("other", message) is None


def test_execution_poll_is_bound_and_distinct_from_progress_and_lease():
    _, _, r = sample()
    run = r["platform"]
    job, item = run["jobs"][0], run["devices"][0]
    job.update(
        execution_state="PATROL_SLEEP",
        last_execution_heartbeat_at=AT,
        last_progress_at=None,
        status_reason=SECRET,
        token=SECRET,
    )
    item.update(
        status_reason=SECRET, last_heartbeat_at="2026-12-21T07:32:35.867Z", busy_lease_job_id=101
    )
    r["samples"] = []
    for t in (1, 2, 3):
        if t == 3:
            item.update(
                last_heartbeat_at=AT,
                busy_lease_job_id=None,
                job_status="UNKNOWN",
                status_reason="patrol_stall: " + SECRET,
            )
        row = client.matrix_record(item, job, 8, 7)
        execute.collect(r, dict(run, devices=[row]), r["returned"], r["agents"], t, {}, 0.1)
    samples, gaps = evidence.observations(r, SN)
    assert gaps == [3.458] and len(samples) == 2
    first, last = [s["observed"] for s in samples]
    assert first["leased"] and not last["leased"]
    assert last["job_status"] == "UNKNOWN" and last["reason"] == "patrol_stall"
    assert evidence.timestamp(first["last_execution_heartbeat_at"]) == evidence.timestamp(AT)
    assert first["last_progress_at"] is None
    assert SECRET not in json.dumps(samples)
    with pytest.raises(scenario.Mismatch):
        client.matrix_record(item, dict(job, host_id="another"), 8, 7)
    r["samples"][0]["jobs"][SN]["job_id"] = 77
    with pytest.raises(scenario.Mismatch):
        evidence.observations(r, SN)


def test_runner_receipt_control_and_stop_are_independent():
    cfg, _, r = failed()
    r["abort_request"] = dict(elapsed_s=10.15, utc_ns=100)
    r["abort"] = dict(at=10.2, utc_ns=120, abort_requested_jobs=[101])
    r["diagnostics"] = evidence.capture(
        lab(
            logged("control_handler", "control_abort job_id=101 requested=True force=False"),
            logged("pipeline_engine", "[Lifecycle] run=101 — executing teardown (reason: abort)"),
        ),
        r,
    )
    result = judge.verdict(cfg, r)["evidence"]
    item = result["jobs"][0]
    assert result["request"]["elapsed_s"] < result["receipt_s"]
    assert item["source"] == "runner_abort" and item["runner_acknowledged"]
    assert item["events"][0]["requested"] and not item["events"][0]["force"]
    assert item["events"][1]["kind"] == "teardown"
    r.pop("abort")
    assert judge.verdict(cfg, r)["evidence"]["jobs"][0]["source"] == "control_abort"


def test_lease_conflict_does_not_imply_job_not_running():
    cfg, _, r = failed()
    r["diagnostics"] = evidence.capture(
        lab(
            logged(
                "patrol_heartbeat_uploader",
                "patrol_heartbeat_lease_invalid job=101 cycle=3 status=409",
            ),
            logged(
                "pipeline_engine", "[Lifecycle] run=101 — executing teardown (reason: lease_lost)"
            ),
        ),
        r,
    )
    item = judge.verdict(cfg, r)["evidence"]["jobs"][0]
    assert item["source"] == "lease_lost" and not item["actions"]
    assert item["events"][0]["kind"] == "lease_invalid"
    data = client.job_record(
        dict(step_traces=[], status="ABORTED", status_reason="job_not_running: " + SECRET)
    )
    assert data["failure"] == "job_not_running" and SECRET not in str(data)


def test_package_errno_without_job_stays_unassigned():
    cfg, _, r = failed()
    line = "tool_cache_extract_failed gpu_disarm@1.0.0: [Errno 39] " + SECRET
    env = lab(
        logged("tool_cache", line),
        logged("pipeline_engine", "[Lifecycle] run=101 — init failed: package_unavailable"),
    )
    r["diagnostics"] = evidence.capture(env, r)
    data = judge.verdict(cfg, r)["evidence"]
    assert data["unassigned"][0]["event"]["errno"] == 39
    assert data["unassigned"][0]["event"]["version"] == "1.0.0"
    assert [e["kind"] for e in data["jobs"][0]["events"]] == ["package_unavailable"]
    assert SECRET not in json.dumps([data, r])
    assert not logged("tool_cache", line.replace("gpu_disarm", "unknown_package"))


def test_diagnostic_gaps_do_not_hide_failure_or_leak_data(tmp_path):
    cfg, manifest, r = sample()
    r["started_at"] = 1
    env = lab()
    env.audit = lambda _: (_ for _ in ()).throw(OSError(SECRET))
    r["diagnostics"] = evidence.capture(env, r)
    assert judge.verdict(cfg, r)["status"] == "UNVERIFIED"
    r["platform"]["jobs"][0]["status"] = "ABORTED"
    r["diagnostics"]["jobs"][SN]["events"] = [dict(kind="RESUME", job=101, raw=SECRET)]
    archive(tmp_path, cfg, manifest, r)
    result = report.summarize(tmp_path)
    assert result["status"] == "FAIL" and "invalid_diagnostics" in result["missing"]
    assert SECRET not in json.dumps(result) + report.markdown(result)


def test_compose_diagnostics_use_admitted_ids_and_only_read_local_audit(monkeypatch):
    env = object.__new__(environment.Compose)
    env.members = {"container": {"db": "db-id", "h01": "agent-id"}}
    calls = []
    env.admit = lambda: calls.append("admitted")

    def run(cmd, **kw):
        calls.append(cmd)
        assert cmd[:2] == ["docker", "--host=unix:///var/run/docker.sock"]
        if "psql" in cmd:
            assert "db-id" in cmd and "/var/run/postgresql" in cmd
            sql = kw["input"].decode()
            assert (
                "BEGIN READ ONLY" in sql
                and "j.plan_run_id=99" in sql
                and "a.details->>'plan_run_id'='99'" in sql
            )
            assert not any(
                s in sql for s in ("SELECT *", "fencing_token", "username", "payload_digest")
            )
            return SimpleNamespace(stdout=b'{"job":101,"kind":"job_terminalized"}\n')
        assert cmd[-1] == "agent-id" and "--since" in cmd
        line = b"2026-12-21 07:32:39,325 INFO agent.patrol_recovery patrol_recovery_sync_triggered job=101\n"
        return nullcontext(SimpleNamespace(stdout=io.BytesIO(line), wait=lambda timeout: 0))

    monkeypatch.setattr(diagnostics.subprocess, "run", run)
    monkeypatch.setattr(diagnostics.subprocess, "Popen", run)
    assert env.audit(99)[0]["job"] == 101 and calls[0] == "admitted"
    assert env.signals("H01", 1)[0]["kind"] == "sync_triggered"
    with pytest.raises(scenario.Mismatch):
        env.audit("not a run")


def test_real_five_job_supplement_preserves_uncertainty():
    # Audit excerpts from #4525. The complete business files stay in the separate archive.
    extra = json.loads((environment.HERE / "samples/recovery-4577.json").read_bytes())
    assert {x["job"] for x in extra["jobs"].values()} == {87, 91, 92, 93, 95}
    r = dict(plan_id=1, number=1, run_id=3, samples=[], expected={}, platform={"jobs": []},
             preview=dict(confirmed=True, test_times=3))
    for sn, bucket in extra["jobs"].items():
        r["expected"][sn] = dict(
            id=bucket["device"],
            job_id=bucket["job"],
            host=bucket["host"],
            host_id=bucket["host_id"],
            instance=bucket["instance"],
        )
        r["platform"]["jobs"].append(dict(device_serial=sn, status="ABORTED"))
    issues = judge.Findings()
    result = evidence.explain(r, issues, extra["project"], extra)
    assert len(result["jobs"]) == 5
    assert issues.result()["status"] == "UNVERIFIED"
    for item in result["jobs"]:
        assert (
            item["prior"] == "recovery_resume_unknown"
            and item["terminal_reason"] == "job_not_running"
        )
        assert item["released"] and not item["actions"]
        assert "recovery_action" in item["gaps"]
        assert item["events"][0]["kind"] == "patrol_stall_detected"
        assert item["events"][0]["interval_s"] == 1
        assert item["events"][0]["multiplier"] == 3
        assert "at" not in item["events"][1]  # no invented 409 timestamp


@pytest.mark.parametrize("broken", [False, True])
def test_unreadable_supplement_cannot_mask_prior_verdict(tmp_path, monkeypatch, broken):
    cfg, manifest, r = failed() if broken else sample()
    archive(tmp_path, cfg, manifest, r)
    path = tmp_path / "invalid.json"
    path.write_text("{" + SECRET)
    monkeypatch.setattr(
        sys, "argv", ["runner", "replay", str(tmp_path), "--diagnostics", str(path)]
    )
    assert main() == (1 if broken else 2)
    text = (tmp_path / "report.json").read_text()
    assert SECRET not in text and "invalid_diagnostics" in text


def test_other_jobs_recovery_does_not_resolve_this_job():
    cfg, _, r = failed()
    env = recovery()
    events = env.signals("H01", 0)
    events.append(logged("recovery_executor", "recovery_resume job=888 token=" + SECRET))
    r["diagnostics"] = evidence.capture(env, r)
    job = judge.verdict(cfg, r)["evidence"]["jobs"][0]
    assert job["actions"] == [] and "recovery_action" in job["gaps"]
    # Direct per-job decision, distinct from the sync trigger and from outbox actions.
    r["diagnostics"]["jobs"][SN]["events"].append(dict(kind="NOOP", job=101, at=AT))
    job = judge.verdict(cfg, r)["evidence"]["jobs"][0]
    assert job["actions"] == ["NOOP"] and "recovery_action" not in job["gaps"]


def test_diagnostics_do_not_change_an_existing_lease_observation():
    cfg, _, r = sample()
    r["started_at"] = 1
    env = lab(
        audit=[
            dict(
                job=101,
                at=AT,
                kind="job_terminalized",
                before="RUNNING",
                after="COMPLETED",
                released=True,
                debt=False,
            )
        ]
    )
    r["diagnostics"] = evidence.capture(env, r)
    result = judge.verdict(cfg, r)
    assert result["status"] == "PASS" and result["evidence"]["jobs"][0]["no_active_lease"]
    r["diagnostics"]["jobs"][SN]["events"][0]["after"] = "ABORTED"
    assert "terminal_audit_contradiction" in judge.verdict(cfg, r)["failures"]


def test_invalid_fields_and_untrusted_agent_input_are_not_exported():
    cfg, _, r = failed()
    env = lab(dict(job=101, at=AT, kind="RESUME", token=SECRET))
    r["diagnostics"] = evidence.capture(env, r)
    assert "agent_log_unavailable:H01" in r["diagnostics"]["gaps"]
    assert SECRET not in json.dumps(r)
    result = judge.verdict(cfg, r)
    assert "agent_log_unavailable" in result["evidence"]["jobs"][0]["gaps"]
    assert not logged("tool_cache", "arbitrary reboot response " + SECRET)
    assert not diagnostics.agent_event("untrusted patrol_recovery_sync_triggered job=101")
    assert client.job_clocks({"last_progress_at": SECRET}, ["last_progress_at"]) == {
        "last_progress_at": None
    }


def test_agent_watch_is_scoped_to_instance_and_round():
    from_different_host = logged("patrol_recovery", "patrol_recovery_sync_triggered job=101")
    env = lab(from_different_host)
    _, _, r = failed()
    env.instances["H01"] = "changed"
    with pytest.raises(scenario.Mismatch, match="foreign_diagnostic"):
        evidence.capture(env, r)
    journal = diagnostics.AgentJournal()
    journal.events.append(from_different_host)
    t = evidence.timestamp(AT).timestamp()
    assert not journal.since(t + 0.001)
    assert journal.since(t - 1) == [from_different_host]


def test_150_effective_and_145_confirmed_is_a_failure_even_with_missing_action(tmp_path):
    cfg, manifest, r = sample(stage="5x10")
    business = r["platform"]
    business.update(status="FAILED")
    business["summary"].update(completed=45, aborted=5, failed=5)
    targets = {"P1H04D02", "P1H04D06", "P1H04D07", "P1H04D08", "P1H04D10"}
    for j, device in zip(business["jobs"], business["devices"], strict=True):
        sn = j["device_serial"]
        if sn not in targets:
            continue
        j["status"] = device["job_status"] = "ABORTED"
        r["samples"][0]["cycles"][sn] = 2
        r["agents"][sn].update(cycles_done=2, last_boot_id="boot2", phase="WAIT_REBOOT")
        artifact = r["files"][sn]
        artifact["entries"].pop()
        for metrics in (artifact["metrics"], j["traces"][-1]["metrics"]):
            metrics.update(cycles_done=2, final_status="INCOMPLETE")
    archive(tmp_path, cfg, manifest, r)
    assert report.render(tmp_path) == 1
    result = report.summarize(tmp_path)
    rd = result["rounds"][0]
    assert rd["effective"] == 150 and sum(d["platform"] for d in rd["devices"]) == 145
    assert {j["serial"] for j in rd["evidence"]["jobs"] if j["gaps"]} == targets
    assert {"job_status", "platform_count", "file_count"} <= set(result["failures"])
    assert "abort_source" in result["missing"]


def test_recovery_abort_local_projects_reason_without_leaking_free_text():
    deferred = logged(
        "recovery_executor", "recovery_abort_local_deferred_cleanup job=101 reason=abort_requested"
    )
    immediate = logged("recovery_executor", "recovery_abort_local job=101 reason=abort_requested")
    other = logged("recovery_executor", "recovery_abort_local job=101 reason=no_active_lease")
    secret = logged(
        "recovery_executor", "recovery_abort_local_deferred_cleanup job=101 reason=" + SECRET
    )
    suffix = logged("recovery_executor", "recovery_abort_local job=101 reason=abort_requested_x")
    bare = logged("recovery_executor", "recovery_abort_local job=101")
    patrol = logged("patrol_recovery", "patrol_recovery_decision job=101 action=ABORT_LOCAL")

    assert deferred["kind"] == immediate["kind"] == "ABORT_LOCAL"
    assert deferred["reason"] == immediate["reason"] == "abort_requested"
    assert "patrol_decision" not in deferred
    assert other["reason"] == secret["reason"] == suffix["reason"] == "other"
    assert "reason" not in bare
    assert patrol["patrol_decision"] is True and "reason" not in patrol
    assert SECRET not in json.dumps(secret)

    for invalid in (
        dict(kind="ABORT_LOCAL", job=101, at=AT, patrol_decision=True, reason="abort_requested"),
        dict(kind="ABORT_LOCAL", job=101, at=AT, reason="lease_lost"),
        dict(kind="teardown", job=101, at=AT, reason="abort_requested"),
        dict(kind="terminal_reason", job=101, at=AT, reason="abort_requested"),
        dict(kind="terminal_reason", job=101, at=AT, reason="other"),
        dict(kind="RESUME", job=101, at=AT, reason="abort_requested"),
    ):
        with pytest.raises(ValueError):
            evidence.Signal.model_validate(invalid)
