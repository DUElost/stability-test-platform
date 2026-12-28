"""U4 admission budgets, effective plan clocks and independent recovery attribution."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_stp_selftest_evidence import SN, archive, lab, logged, recovery
from test_stp_selftest_runner import Clock, inventory, timed_sample

from tools.stp_selftest.runner import campaign, evidence, proof, report, scenario, timing
from tools.stp_selftest.runner.__main__ import main

EXAMPLES = Path(scenario.__file__).parent / "examples"


def example(name):
    return json.loads((EXAMPLES / (name + ".json")).read_bytes())


@pytest.mark.parametrize(
    "changes",
    [
        {"patrol_interval_s": 1},
        {"patrol_interval_s": True},
        {"wait_s": 0},
        {"wait_s": 36},
        {"confirm_timeout_s": 4},
        {"confirm_timeout_s": 301},
        {"profile": "diagnostic"},
        {"multiplier": 30},
        {"poll_s": 150},
        {"interval_s": 105},
        {"settle_s": 184},
        {"max_stall_s": None},
        {"max_stall_s": 62},
        {"max_stall_s": 360},
        {"window_s": 1},
    ],
)
def test_invalid_schedule(changes):
    raw = example("recovery")
    if changes.keys() & raw["timing"].keys() or "multiplier" in changes:
        raw["timing"].update(changes)
    else:
        raw.update(changes)
    with pytest.raises(ValidationError):
        scenario.Scenario.model_validate(raw)


@pytest.mark.parametrize("command", ["proof", "run"])
def test_legacy_timing_only_available_to_replay(command, monkeypatch, tmp_path):
    raw = example("one")
    del raw["timing"]
    config = tmp_path / "old.json"
    config.write_text(json.dumps(raw))
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["runner", command, str(config), "unused-lab", str(out)])
    with pytest.raises(scenario.Mismatch, match="missing_timing"):
        main()
    assert not out.exists()


def test_retry_window_counts_patrol_ticks_and_is_independent_of_poll():
    raw = example("ignore50")
    raw["timing"]["confirm_timeout_s"] = 61
    raw.update(poll_s=1, window_s=220, settle_s=420)
    with pytest.raises(ValidationError, match="retry_window"):
        scenario.Scenario.model_validate(raw)
    raw["window_s"] = 260
    assert scenario.Scenario.model_validate(raw).poll_s == 1


def test_published_groups_and_mixed_proof_rejected_before_admission(monkeypatch, tmp_path):
    for name in ("one", "ten", "fifty", "ignore50", "recovery"):
        cfg = scenario.Scenario.model_validate(example(name))
        assert cfg.timing == scenario.Timing(
            profile="normal", patrol_interval_s=60, wait_s=2, confirm_timeout_s=5
        )
        assert cfg.poll_s == 2
        if cfg.stage == "5x10":
            assert (cfg.interval_s, cfg.settle_s, cfg.max_stall_s) == (300, 360, 150)
    short = scenario.Scenario.model_validate(example("repro-1s"))
    assert short.timing.profile == "diagnostic"
    assert (short.poll_s, short.interval_s, short.settle_s, short.max_stall_s) == (2, 105, 230, 170)
    monkeypatch.setattr(proof, "u3", lambda _: None)
    configs = [EXAMPLES / "fifty.json", EXAMPLES / "repro-1s.json"]
    with pytest.raises(scenario.Mismatch, match="same_timing"):
        proof.sandbox(None, tmp_path, configs, tmp_path)


@pytest.mark.parametrize(
    ("field", "failure"),
    [
        ("plan", "plan_timing"),
        ("preview", "preview_timing"),
        ("requested", "scenario_drift"),
        ("agent", "agent_wait_seconds"),
        ("deadline", "settle_budget"),
        ("order", "settlement_clock"),
        ("first", "stall_budget"),
        ("next", "stall_budget"),
    ],
)
def test_archived_timing_contradictions_cannot_pass(tmp_path, field, failure):
    cfg, manifest, data = timed_sample("normal")
    if field in ("plan", "preview"):
        data["timing"][field]["setup"]["wait_seconds"] = 1
    elif field == "requested":
        data["timing"]["requested"]["interval_s"] = 180
    elif field == "agent":
        data["agents"][SN]["wait_seconds"] = 1
    elif field == "deadline":
        data.update(returned_s=361, elapsed_s=362)
    elif field == "order":
        data.update(terminal_s=24)
    else:
        data.update(terminal_s=230, returned_s=232, elapsed_s=233)
        if field == "first":
            data["samples"][0]["elapsed_s"] = 151
        else:
            data["samples"][0]["cycles"][SN] = 1
            data["samples"].append(dict(data["samples"][0], elapsed_s=161, cycles={SN: 3}))
    archive(tmp_path, cfg, manifest, data)
    result = report.summarize(tmp_path)
    assert result["status"] == "FAIL" and failure in result["failures"]


def test_config_digest_independent_of_key_order_and_missing_evidence(tmp_path):
    cfg, manifest, data = timed_sample("normal")
    reverse = dict(reversed(list(cfg.model_dump().items())))
    assert scenario.Scenario.model_validate(reverse).fingerprint() == cfg.fingerprint()
    archive(tmp_path, cfg, manifest, data)
    result = report.summarize(tmp_path)
    assert result["status"] == "PASS" and "recovery_observed" not in result
    assert result["config_sha256"] == cfg.fingerprint()
    clocks = result["rounds"][0]["clocks"]
    assert clocks["first_confirm_max_s"] == 10 and clocks["return_after_terminal_s"] == 2
    assert (
        clocks["step_trace_max_s"]
        is clocks["patrol_gap_max_s"]
        is clocks["first_ready_max_s"]
        is None
    )
    del data["returned_s"]
    archive(tmp_path, cfg, manifest, data)
    assert report.summarize(tmp_path)["status"] == "UNVERIFIED"
    index = tmp_path / "index.json"
    campaign.save(index, dict(json.loads(index.read_bytes()), config_sha256="0" * 64))
    assert "config_digest" in report.summarize(tmp_path)["failures"]


def test_bad_clock_data_does_not_mask_a_business_failure(tmp_path):
    cfg, manifest, data = timed_sample("normal")
    data.update(timing=["unexpected"], returned_s="bad")
    data["agents"][SN]["cycles_done"] = 2
    archive(tmp_path, cfg, manifest, data)
    result = report.summarize(tmp_path)
    assert result["status"] == "FAIL" and "agent_count" in result["failures"]
    assert {"invalid_timing", "settlement_incomplete"} <= set(result["missing"])
    assert result["rounds"][0]["clocks"]["return_after_terminal_s"] is None


def test_elapsed_sources_are_independent_and_repeated_steps_are_not_paired():
    _, _, data = timed_sample("normal")
    data.update(started_at=100, dispatch_s=2)
    ready = next(e for e in data["events"] if e["event"] == "ready")
    ready["at"] = "1970-01-01T00:01:48.500+00:00"
    start = dict(job_id=101, step_id=scenario.STEPS[0], original_ts="2026-12-22T01:00:00Z")
    job = dict(
        id=101, step_starts=[start], traces=[dict(start, original_ts="2026-12-22T01:00:03Z")]
    )
    data["platform"]["jobs"] = [job]
    result = dict(devices=[dict(serial=SN, first_progress_s=8)], evidence={"jobs": []})
    values = timing.measurements(data, result)
    assert values["first_ready_max_s"] == 6.5
    assert values["first_confirm_max_s"] == 8
    assert values["terminal_s"] == 19 and values["round_s"] == 30
    assert values["step_trace_max_s"] == 3
    job["step_starts"].append(dict(start))
    assert timing.measurements(data, result)["step_trace_max_s"] is None


def test_short_period_without_chain_is_not_a_success_or_a_failure_override(tmp_path):
    cfg, manifest, data = timed_sample()
    archive(tmp_path, cfg, manifest, data)
    assert report.render(tmp_path) == 2
    result = report.summarize(tmp_path)
    assert result["recovery_expected"]
    assert result["business_status"] == "PASS" and not result["recovery_observed"]
    assert result["missing"] == ["recovery_not_observed"]
    assert "复现未验证" in report.markdown(result)
    data["agents"][SN]["cycles_done"] = 2
    archive(tmp_path, cfg, manifest, data)
    assert report.render(tmp_path) == 1
    assert "agent_count" in report.summarize(tmp_path)["failures"]


def test_short_period_requires_one_time_ordered_job_bound_decision(tmp_path):
    cfg, manifest, data = timed_sample()
    data["started_at"] = 1
    stall, terminal = recovery().audit(8)
    rejected, sync, _ = recovery().signals("H01", 1)
    noop = logged("patrol_recovery", "patrol_recovery_decision job=101 action=NOOP")
    terminal.update(after="COMPLETED")
    env = lab(rejected, sync, noop, audit=[stall, terminal])
    data["diagnostics"] = evidence.capture(env, data)
    archive(tmp_path, cfg, manifest, data)
    result = report.summarize(tmp_path)
    assert result["status"] == result["business_status"] == "PASS"
    assert result["recovery_observed"] and result["rounds"][0]["clocks"]["recovery_jobs"] == [101]
    job = result["rounds"][0]["evidence"]["jobs"][0]

    def hit(*events):
        return timing.triggered(dict(job, events=list(events)))

    assert not hit(stall, sync, rejected, noop)
    assert not hit(dict(stall, multiplier=4), rejected, sync, noop)
    assert not hit(stall, rejected, sync, dict(noop, at="2026-12-21T07:32:36Z"))
    assert not hit(stall, rejected, sync, terminal, dict(noop, at="2026-12-21T07:32:45Z"))
    assert not hit(
        stall, rejected, sync, logged("recovery_executor", "recovery_abort_local job=101")
    )
    assert hit(
        stall,
        rejected,
        sync,
        logged("patrol_recovery", "patrol_recovery_decision job=101 action=ABORT_LOCAL"),
    )
    data["diagnostics"]["jobs"][SN]["events"][3]["job"] = 102
    archive(tmp_path, cfg, manifest, data)
    result = report.summarize(tmp_path)
    assert result["status"] == "FAIL" and not result["recovery_observed"]


def test_stop_before_first_slot_cannot_dispatch_or_pass(monkeypatch, tmp_path):
    cfg, _, _ = timed_sample("normal", rounds=2)
    env = SimpleNamespace(
        admit=lambda: None,
        context=None,
        exchange=None,
        images={},
        manifest=inventory("1x1"),
        versions={"candidate": cfg.candidate},
    )
    monkeypatch.setattr(campaign, "plan", lambda *_: {})
    monkeypatch.setattr(campaign, "Client", lambda _: SimpleNamespace(plan=lambda *_: 7))
    monkeypatch.setattr(campaign, "execute", lambda *_: pytest.fail("dispatched after STOP"))
    (tmp_path / "STOP").touch()
    clock = Clock()
    assert campaign.campaign(env, cfg, tmp_path, clock, clock.sleep) == 2
    result = report.summarize(tmp_path)
    assert result["sent"] == result["scheduled"] == 0
    assert "incomplete_schedule" in result["missing"]
