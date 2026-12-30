"""P07 uses independent, time-ordered observations. No live services or device I/O."""

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from test_stp_selftest_evidence import SN, archive, lab
from test_stp_selftest_runner import sample

from tools.stp_selftest.runner import (
    campaign,
    diagnostics,
    evidence,
    judge,
    proof,
    reclaim,
    report,
    scenario,
)

BASE = 1_790_000_000


def at(seconds):
    return datetime.fromtimestamp(BASE + seconds, UTC).isoformat()


def halted(*, accepted=None, ready=None, saved=1):
    cfg, manifest, r = sample()
    cfg = cfg.model_copy(update={"case": "abort", "plan_id": 7})
    r["started_at"] = BASE
    r["abort_request"] = dict(elapsed_s=10, utc_ns=(BASE + 10) * 10**9)
    r["abort"] = dict(
        at=11,
        utc_ns=(BASE + 11) * 10**9,
        progress={SN: 1},
        already_terminal=False,
        abort_requested_jobs=[101],
    )
    r["abort_snapshot"] = {
        SN: dict(
            serial=SN, job_id="101", cycles_done=1, confirmed_boots=["boot1"], last_boot_id="boot1"
        )
    }
    r["samples"][0].update(elapsed_s=9, cycles={SN: 1})
    if saved == 2:
        r["samples"].append(dict(r["samples"][0], elapsed_s=17, cycles={SN: 2}))
    times = [4, 5, 6]
    if accepted is not None:
        times.extend([accepted, accepted + 0.01, ready])
    r["events"] = r["events"][: len(times)]
    for e, t in zip(r["events"], times, strict=True):
        e["at"] = at(t)
    r["expected"][SN]["end"]["boot_id"] = "boot1" if ready is None else "boot2"
    run = r["platform"]
    run["status"] = "FAILED"
    run["summary"].update(aborted=1, failed=1, completed=0, abort_requested=True)
    run["jobs"][0]["status"] = run["devices"][0]["job_status"] = "ABORTED"
    r["agents"][SN].update(
        cycles_done=saved,
        last_boot_id=f"boot{saved}",
        confirmed_boots=[f"boot{i + 1}" for i in range(saved)],
        phase="WAIT_REBOOT" if accepted and saved == 1 else "WAIT_INTERVAL",
    )
    file = r["files"][SN]
    file["entries"] = file["entries"][:saved]
    for metrics in (file["metrics"], run["jobs"][0]["traces"][-1]["metrics"]):
        metrics.update(cycles_done=saved, final_status="INCOMPLETE")
    env = lab(
        dict(job=101, kind="control_abort", at=at(11.3), requested=True, force=False),
        dict(job=101, kind="teardown", at=at(12), reason="abort"),
        audit=[
            dict(
                job=101,
                kind="job_terminalized",
                at=at(21),
                after="ABORTED",
                before="RUNNING",
                released=True,
                debt=False,
            )
        ],
    )
    r["diagnostics"] = evidence.capture(env, r)
    return cfg, manifest, r


@pytest.mark.parametrize(
    "accepted,ready,relation",
    [
        (7, 8, "ready_before_request"),
        (9.5, 10.5, "inflight_ready_before_receipt"),
        (9.5, 13, "inflight_ready_after_receipt"),
        (11.5, 13, "accepted_during_stop"),
    ],
)
def test_unconfirmed_is_a_failure_and_saved_prefix_is_intact(tmp_path, accepted, ready, relation):
    cfg, manifest, r = halted(accepted=accepted, ready=ready)
    archive(tmp_path, cfg, manifest, r)
    result = report.summarize(tmp_path)
    assert result["status"] == "FAIL" and "abort_effective_gap" in result["failures"]
    assert "reboot_after_stop" not in result["failures"]
    assert result["rounds"][0]["abort"] == dict(confirmed=1, saved=1, gap=1, platform=1)
    device = result["rounds"][0]["devices"][0]
    assert device["effective"] == 2 and device["result"] == "INCOMPLETE"
    detail = device["abort"]
    assert (detail["request_s"], detail["receipt_s"], detail["control_s"], detail["stop_s"]) == (
        10,
        11,
        11.3,
        12,
    )
    assert [cmd["saved"] for cmd in detail["attempts"]] == [True, False]
    assert detail["attempts"][1]["relation"] == relation
    assert report.RELATIONS[relation] in report.markdown(result)


def test_confirmed_late_ready_is_still_aborted_and_not_new_dispatch():
    cfg, _, r = halted(accepted=9.5, ready=14, saved=2)
    result = judge.verdict(cfg, r)
    assert result["status"] == "PASS" and result["devices"][0]["job_status"] == "ABORTED"
    assert result["devices"][0]["abort"]["attempts"][1]["first_confirm_s"] == 17
    r["platform"]["jobs"][0]["status"] = "COMPLETED"
    assert judge.verdict(cfg, r)["status"] == "FAIL"


def test_new_command_after_stop_is_not_excused_by_full_accounting():
    cfg, _, r = halted(accepted=13, ready=15, saved=2)
    result = judge.verdict(cfg, r)
    assert result["effective"] == 2 and result["failures"] == ["reboot_after_stop"]
    del r["events"][-1]["at"]
    assert "reboot_after_stop" in judge.verdict(cfg, r)["failures"]
    r["agents"][SN].update(current_cycle=2, reboot_retries_used=0, reboot_sent_at=BASE + 11.9)
    assert judge.verdict(cfg, r)["status"] == "UNVERIFIED"


def test_disconnect_duplicate_and_unfinished_command_are_not_effective():
    cfg, _, r = halted()
    r["events"].append(deepcopy(r["events"][-1]))
    for seq, kind in enumerate(["offline", "connected"], 4):
        r["events"].append(dict(r["events"][-1], seq=seq, event=kind))
    result = judge.verdict(cfg, r)
    assert result["status"] == "PASS" and result["effective"] == 1
    r["events"].append(dict(r["events"][0], seq=6, boot_id="boot1", at=at(9.5)))
    result = judge.verdict(cfg, r)
    assert result["status"] == "UNVERIFIED" and result["effective"] == 1
    assert result["devices"][0]["abort"]["attempts"][-1]["relation"] == "pending"
    assert result["devices"][0]["retries"] == 0
    r["events"].append(dict(r["events"][-1], seq=7, at=at(9.6)))
    device = judge.verdict(cfg, r)["devices"][0]
    assert device["retries"] == 1 and device["effective"] == 1
    assert [cmd["retry"] for cmd in device["abort"]["attempts"]] == [0, 0, 1]


def test_missing_ready_timestamp_does_not_erase_an_observed_boot():
    cfg, _, r = halted(accepted=9.5, ready=13, saved=2)
    del r["events"][-1]["at"]
    result = judge.verdict(cfg, r)
    assert result["status"] == "UNVERIFIED" and result["effective"] == 2
    assert result["devices"][0]["abort"]["attempts"][-1]["relation"] == "unknown"


def test_conflicting_or_wrong_job_event_cannot_prove_a_reboot():
    cfg, _, r = halted()
    r["events"].append(dict(r["events"][-1], boot_id="other"))
    assert "conflicting_duplicate" in judge.verdict(cfg, r)["failures"]
    r["events"].pop()
    r["events"][-1]["job_id"] = 999
    assert "foreign_event_job" in judge.verdict(cfg, r)["failures"]


@pytest.mark.parametrize(
    "fault,code",
    [
        ("digest", "confirmed_prefix"),
        ("file", "confirmed_entries"),
        ("regress", "confirmed_regression"),
        ("wrong_job", "abort_snapshot_job"),
        ("wrong_serial", "foreign_event"),
        ("duplicate_entry", "duplicate_confirmed_boot"),
        ("finish", "duplicate_finish"),
        ("terminal", "duplicate_abort_terminal"),
        ("debt", "abort_debt"),
        ("held", "lease_retained"),
        ("forced", "force_abort"),
        ("terminal_lease", "abort_release"),
    ],
)
def test_confirmed_losses_misownership_and_duplicate_settlement(fault, code):
    cfg, _, r = halted()
    entries = r["files"][SN]["entries"]
    signals = r["diagnostics"]["jobs"][SN]["events"]
    traces = r["platform"]["jobs"][0]["traces"]
    if fault == "digest":
        r["abort_snapshot"][SN]["confirmed_boots"] = ["other"]
    elif fault == "file":
        entries.clear()
    elif fault == "regress":
        r["agents"][SN]["cycles_done"] = 0
    elif fault == "wrong_job":
        r["abort_snapshot"][SN]["job_id"] = "102"
    elif fault == "wrong_serial":
        r["events"][0]["serial"] = "P1H01D02"
    elif fault == "duplicate_entry":
        entries.append(dict(entries[0], cycle=2))
    elif fault == "finish":
        traces.append(deepcopy(traces[-1]))
    elif fault == "terminal":
        signals.append(deepcopy(signals[-1]))
    elif fault == "debt":
        signals[-1]["debt"] = True
    elif fault == "forced":
        signals[0]["force"] = True
    elif fault == "terminal_lease":
        signals[-1]["released"] = False
    else:
        r["returned"][SN]["active_lease_type"] = "test"
    assert code in judge.verdict(cfg, r)["failures"]


@pytest.mark.parametrize("missing", ["request", "receipt", "event", "stop", "incomparable", "skew"])
def test_missing_time_or_receipt_never_proves_new_command(missing):
    cfg, _, r = halted(accepted=9.5, ready=14, saved=2)
    if missing == "request":
        r.pop("abort_request")
    elif missing == "receipt":
        r["abort"].pop("utc_ns")
    elif missing == "event":
        r["events"][-1].pop("at")
    elif missing == "stop":
        del r["diagnostics"]["jobs"][SN]["events"][1]
    elif missing == "incomparable":
        r["events"][-3]["at"] = at(3000)
    elif missing == "skew":
        r["abort"]["utc_ns"] += 10**9
    result = judge.verdict(cfg, r)
    assert result["status"] == "UNVERIFIED" and not result["failures"]
    r["files"][SN]["entries"].pop()
    assert "confirmed_entries" in judge.verdict(cfg, r)["failures"]


def test_original_request_bound_not_an_invented_timestamp():
    cfg, _, r = halted(accepted=8, ready=13)
    del r["diagnostics"], r["abort_request"], r["abort_snapshot"], r["abort"]["utc_ns"]
    result = judge.verdict(cfg, r)
    detail = result["devices"][0]["abort"]
    assert detail["pre_sample_s"] == 9 and detail["request_s"] is None and detail["stop_s"] is None
    assert detail["attempts"][-1]["relation"] == "inflight_ready_after_receipt"
    assert "abort_effective_gap" in result["failures"]


def subsequent():
    cfg, manifest, data = sample()
    data = json.loads(
        json.dumps(data)
        .replace("boot1", "next1")
        .replace("boot0", "boot1")
        .replace("000000_", "000001_")
    )
    data.update(started_at=BASE + 40, run_id=9)
    data["platform"]["id"] = 9
    job = data["platform"]["jobs"][0]
    job.update(id=102, plan_run_id=9)
    for trace in job["traces"]:
        trace["job_id"] = 102
    data["agents"][SN]["job_id"] = "102"
    data["expected"][SN]["job_id"] = 102
    data["platform"]["devices"][0]["job_id"] = 102
    return cfg.model_copy(update={"plan_id": 7}), manifest, data


def save_follow(folder, cfg, manifest, data):
    folder.mkdir(exist_ok=True)
    archive(folder, cfg, manifest, data)
    index = json.loads((folder / "index.json").read_bytes())
    index["rounds"][0]["run_id"] = data["run_id"]
    campaign.save(folder / "index.json", index)


def test_paired_replay_checks_reclaim_without_erasing_a_gap(tmp_path):
    cfg, manifest, data = halted(accepted=9.5, ready=13)
    archive(tmp_path, cfg, manifest, data)
    assert reclaim.can_reclaim(report.summarize(tmp_path))
    child = tmp_path / "child"
    follow, env, record = subsequent()
    record = json.loads(json.dumps(record).replace("boot2", "next2").replace("boot1", "boot2"))
    save_follow(child, follow, env, record)
    assert report.render(tmp_path, reclaim=child) == 1
    original = (tmp_path / "report.json").read_bytes()
    paired = json.loads(original)
    assert paired["reclaim"]["status"] == "PASS" and paired["reclaim"]["run"] == 9
    assert paired["reclaim"]["devices"] == [dict(serial=SN, previous_job=101, job=102)]
    assert "abort_effective_gap" in paired["failures"]
    assert report.render(tmp_path, reclaim=child) == 1
    assert (tmp_path / "report.json").read_bytes() == original
    data["returned"][SN]["active_lease_type"] = "held"
    archive(tmp_path, cfg, manifest, data)
    assert not reclaim.can_reclaim(report.summarize(tmp_path))


@pytest.mark.parametrize(
    "fault,code",
    [
        ("instance", "reclaim_instance"),
        ("id", "reclaim_id"),
        ("boot", "reclaim_boot"),
        ("job", "reclaim_reused_job_or_file"),
        ("clock", "reclaim_before_return"),
        ("plan", "reclaim_plan_reuse"),
    ],
)
def test_same_serial_is_not_sufficient_for_reclaim(tmp_path, fault, code):
    archive(tmp_path, *halted())
    child = tmp_path / "child"
    cfg, manifest, data = subsequent()
    row = data["expected"][SN]
    if fault == "instance":
        row["instance"] = "new"
    elif fault == "id":
        row["id"] = 35
    elif fault == "boot":
        row["initial"]["boot_id"] = "unexpected"
    elif fault == "job":
        row["job_id"] = 101
    elif fault == "clock":
        data["started_at"] = BASE + 20
    elif fault == "plan":
        cfg = cfg.model_copy(update={"plan_id": 9})
    save_follow(child, cfg, manifest, data)
    assert code in report.paired(tmp_path, child)["failures"]


def test_reclaim_needs_evidence_and_is_scoped_to_same_pool(tmp_path, monkeypatch):
    archive(tmp_path, *halted())
    assert report.render(tmp_path, reclaim=tmp_path / "absent") == 2
    folder = tmp_path / "other"
    save_follow(folder, *subsequent())
    assert report.render(tmp_path, reclaim=folder) == 0
    monkeypatch.setattr(proof, "u3", lambda *_: None)
    ex = proof.HERE / "examples"
    with pytest.raises(scenario.Mismatch, match="same_single_pool"):
        proof.sandbox(None, tmp_path, [ex / "ten.json"], tmp_path, reclaim=ex / "ten.json")
    raw = json.loads((ex / "ten.json").read_bytes())
    raw.update(pools=[[SN]])
    limited = tmp_path / "limited.json"
    limited.write_text(json.dumps(raw))
    with pytest.raises(scenario.Mismatch, match="same_single_pool"):
        proof.sandbox(None, tmp_path, [ex / "abort.json"], tmp_path, reclaim=limited)


@pytest.mark.parametrize("stop", ["root", "step", "signal", "missing", "lease"])
def test_independent_followup_respects_stop_or_unsafe_evidence(tmp_path, monkeypatch, stop):
    step = tmp_path / "abort"
    step.mkdir()
    cfg, manifest, data = halted(accepted=8, ready=13)
    if stop == "lease":
        data["returned"][SN]["active_lease_type"] = "other"
    if stop == "missing":
        data["diagnostics"]["jobs"][SN]["events"].pop()
    archive(step, cfg, manifest, data)
    if stop == "root":
        (tmp_path / "STOP").touch()
    elif stop == "step":
        (step / "STOP").touch()
    elif stop == "signal":
        path = step / "index.json"
        campaign.save(path, dict(json.loads(path.read_bytes()), stop_requested=True))
    monkeypatch.setattr(proof, "campaign", lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    assert proof.verify_reclaim(None, {}, tmp_path, step) == 1
    assert not (step / "reclaim").exists()
    assert "abort_effective_gap" in json.loads((step / "report.json").read_bytes())["failures"]


@pytest.mark.parametrize(
    "fault",
    ["lease_lost", "device_lease_not_held", "force_reason", "timeout_reason", "abort_local",
     "cleanup", "lease_invalid", "teardown_lease", "teardown_timeout", "requested_false",
     "terminal_reason"],
)
def test_ordinary_abort_source_conflicts_fail(fault):
    cfg, _, r = halted()
    job = r["platform"]["jobs"][0]
    events = r["diagnostics"]["jobs"][SN]["events"]
    if fault in ("lease_lost", "device_lease_not_held", "force_reason", "timeout_reason"):
        job["terminal_reason"] = {"force_reason": "force_abort", "timeout_reason": "timeout"}.get(
            fault, fault)
    elif fault == "abort_local":
        events.insert(1, dict(kind="ABORT_LOCAL", job=101, at=at(11.4)))
    elif fault == "cleanup":
        events.insert(1, dict(kind="CLEANUP", job=101, at=at(11.4)))
    elif fault == "lease_invalid":
        events.insert(1, dict(kind="lease_invalid", job=101, at=at(11.4), cycle=3))
    elif fault == "teardown_lease":
        events[1]["reason"] = "lease_lost"
    elif fault == "teardown_timeout":
        events[1]["reason"] = "timeout"
    elif fault == "requested_false":
        events[0]["requested"] = False
    else:
        events.insert(1, dict(kind="terminal_reason", job=101, at=at(11.4), reason="lease_lost"))
    result = judge.verdict(cfg, r)
    assert result["status"] == "FAIL"
    assert "abort_source_conflict" in result["failures"]


@pytest.mark.parametrize("fault", ["whole", "device", "empty", "null"])
def test_missing_abort_snapshot_is_unverified_for_modern_round(tmp_path, fault):
    cfg, manifest, r = halted()
    if fault == "whole":
        del r["abort_snapshot"]
    elif fault == "device":
        r["abort_snapshot"].pop(SN)
    elif fault == "empty":
        r["abort_snapshot"] = {}
    else:
        r["abort_snapshot"] = None
    archive(tmp_path, cfg, manifest, r)
    result = report.summarize(tmp_path)
    assert result["status"] == "UNVERIFIED"
    assert result["missing"] == ["abort_snapshot_missing"]
    assert not result["failures"]
    assert not reclaim.can_reclaim(result)


def test_legacy_abort_without_snapshot_keeps_original_scope():
    cfg, _, r = halted()
    for key in ("diagnostics", "abort_request", "abort_snapshot"):
        r.pop(key)
    r["abort"].pop("utc_ns")
    result = judge.verdict(cfg, r)
    assert result["status"] == "PASS"
    assert "abort_snapshot_missing" not in result["missing"]


def test_source_conflict_blocks_reclaim_and_replay_stays_failed(tmp_path, monkeypatch):
    step = tmp_path / "abort"
    step.mkdir()
    cfg, manifest, r = halted()
    r["platform"]["jobs"][0]["terminal_reason"] = "lease_lost"
    archive(step, cfg, manifest, r)
    summary = report.summarize(step)
    assert summary["status"] == "FAIL" and "abort_source_conflict" in summary["failures"]
    assert not reclaim.can_reclaim(summary)
    assert report.render(step) == 1
    child = step / "reclaim"
    save_follow(child, *subsequent())
    assert report.render(step, reclaim=child) == 1
    paired = json.loads((step / "report.json").read_bytes())
    assert paired["status"] == "FAIL" and "abort_source_conflict" in paired["failures"]
    assert paired["reclaim"]["status"] == "PASS"
    monkeypatch.setattr(proof, "campaign", lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    assert proof.verify_reclaim(None, {}, tmp_path, step) == 1
    assert "abort_source_conflict" in json.loads(
        (step / "report.json").read_bytes())["failures"]


def test_missing_snapshot_blocks_reclaim_and_replay_stays_unverified(tmp_path, monkeypatch):
    step = tmp_path / "abort"
    step.mkdir()
    cfg, manifest, r = halted()
    del r["abort_snapshot"]
    archive(step, cfg, manifest, r)
    summary = report.summarize(step)
    assert summary["status"] == "UNVERIFIED"
    assert summary["missing"] == ["abort_snapshot_missing"]
    assert not reclaim.can_reclaim(summary)
    assert report.render(step) == 2
    child = step / "reclaim"
    save_follow(child, *subsequent())
    assert report.render(step, reclaim=child) == 2
    paired = json.loads((step / "report.json").read_bytes())
    assert paired["status"] == "UNVERIFIED" and "abort_snapshot_missing" in paired["missing"]
    monkeypatch.setattr(proof, "campaign", lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    assert proof.verify_reclaim(None, {}, tmp_path, step) == 2
    assert "abort_snapshot_missing" in json.loads((step / "report.json").read_bytes())["missing"]


@pytest.mark.parametrize(
    "fault,code",
    [("candidate", "reclaim_candidate"), ("lease", "lease_retained")],
)
def test_reclaim_checks_same_candidate_and_follow_lease(tmp_path, fault, code):
    archive(tmp_path, *halted())
    child = tmp_path / "child"
    cfg, manifest, data = subsequent()
    if fault == "candidate":
        cfg = cfg.model_copy(update={"candidate": "f" * 40})
    else:
        data["returned"][SN]["active_lease_type"] = "held"
    save_follow(child, cfg, manifest, data)
    assert code in report.paired(tmp_path, child)["failures"]


@pytest.mark.parametrize(
    "change,code",
    [("candidate", "candidate_mismatch"), ("manifest", "foreign_manifest")],
)
def test_paired_reclaim_validation_mismatch_is_failure(tmp_path, change, code):
    archive(tmp_path, *halted())
    child = tmp_path / "child"
    save_follow(child, *subsequent())
    index = json.loads((child / "index.json").read_bytes())
    if change == "candidate":
        index["config"]["candidate"] = "f" * 40
    else:
        index["manifest"]["stage"] = "5x10"
    campaign.save(child / "index.json", index)
    paired = report.paired(tmp_path, child)
    assert code in paired["failures"] and not paired["missing"]
    assert report.render(tmp_path, reclaim=child) == 1
    result = json.loads((tmp_path / "report.json").read_bytes())
    assert result["status"] == "FAIL" and code in result["failures"]


@pytest.mark.parametrize(
    ("log_msg", "emit_at"),
    [
        ("recovery_abort_local_deferred_cleanup job=101 reason=abort_requested", 12.5),
        ("recovery_abort_local job=101 reason=abort_requested", 12.5),
        ("recovery_abort_local_deferred_cleanup job=101 reason=abort_requested", 10.5),
    ],
)
def test_recovery_abort_requested_echo_passes_and_allows_reclaim(tmp_path, log_msg, emit_at):
    cfg, manifest, r = halted(accepted=9.5, ready=10.5, saved=2)
    cfg = cfg.model_copy(update={"abort_after_accepted": 2})
    ts = datetime.fromtimestamp(BASE + emit_at, UTC).strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
    parsed = diagnostics.agent_event(f"{ts} WARNING backend.agent.recovery_executor {log_msg}")
    assert parsed is not None and parsed["kind"] == "ABORT_LOCAL"
    assert parsed["reason"] == "abort_requested"
    r["diagnostics"]["jobs"][SN]["events"].insert(2, parsed)
    archive(tmp_path, cfg, manifest, r)
    summary = report.summarize(tmp_path)
    assert summary["status"] == "PASS" and not summary["failures"] and not summary["missing"]
    job_ev = summary["rounds"][0]["evidence"]["jobs"][0]
    assert job_ev["source"] == "runner_abort"
    assert "ABORT_LOCAL" in job_ev["actions"]
    assert reclaim.can_reclaim(summary)
    child = tmp_path / "reclaim"
    follow, env, record = subsequent()
    record = json.loads(json.dumps(record).replace("boot2", "next2").replace("boot1", "boot2"))
    save_follow(child, follow, env, record)
    assert report.render(tmp_path, reclaim=child) == 0


@pytest.mark.parametrize(
    "case,expected_status,expected_code",
    [
        ("missing_reason", "FAIL", "abort_source_conflict"),
        ("other_reason", "FAIL", "abort_source_conflict"),
        ("patrol_decision", "FAIL", "abort_source_conflict"),
        ("no_control", "FAIL", "abort_source_conflict"),
        ("requested_false", "FAIL", "abort_source_conflict"),
        ("force_true", "FAIL", "abort_source_conflict"),
        ("unacknowledged", "FAIL", "abort_source_conflict"),
        ("paired_plus_other", "FAIL", "abort_source_conflict"),
        ("before_request", "FAIL", "abort_source_conflict"),
        ("after_round", "UNVERIFIED", "abort_clock"),
    ],
)
def test_recovery_abort_local_rejects_unpaired_wrong_reason_or_early_clock(
    tmp_path, case, expected_status, expected_code
):
    cfg, manifest, r = halted(accepted=9.5, ready=10.5, saved=2)
    events = r["diagnostics"]["jobs"][SN]["events"]
    if case == "missing_reason":
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5)))
    elif case == "other_reason":
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), reason="other"))
    elif case == "patrol_decision":
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), patrol_decision=True))
    elif case == "no_control":
        events.pop(0)
        events.insert(1, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), reason="abort_requested"))
    elif case == "requested_false":
        events[0]["requested"] = False
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), reason="abort_requested"))
    elif case == "force_true":
        events[0]["force"] = True
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), reason="abort_requested"))
    elif case == "unacknowledged":
        r["abort"]["abort_requested_jobs"] = [102]
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), reason="abort_requested"))
    elif case == "paired_plus_other":
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(12.5), reason="abort_requested"))
        events.insert(3, dict(kind="ABORT_LOCAL", job=101, at=at(12.6), reason="other"))
    elif case == "before_request":
        events.insert(0, dict(kind="ABORT_LOCAL", job=101, at=at(9.0), reason="abort_requested"))
    else:
        events.insert(2, dict(kind="ABORT_LOCAL", job=101, at=at(50.0), reason="abort_requested"))
    archive(tmp_path, cfg, manifest, r)
    summary = report.summarize(tmp_path)
    assert summary["status"] == expected_status
    bucket = summary["failures"] if expected_status == "FAIL" else summary["missing"]
    assert expected_code in bucket
    assert not reclaim.can_reclaim(summary)
