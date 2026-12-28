"""#4637. An idle device cannot certify which Job released it, or how often."""

import json
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from test_stp_selftest_evidence import SN, archive
from test_stp_selftest_runner import TARGET, Clock, add_terminal_audits, sample

from tools.stp_selftest.runner import campaign, judge, report, scenario


def current(negative=False):
    cfg, manifest, row = sample(negative)
    row["preview"] = dict(device_ids=row["preview"]["device_ids"], confirmed=True,
                          patrol_interval_s=1, init_test_times=3, patrol_test_times=3)
    row["samples"][0]["jobs"] = {
        sn: dict(job_id=d["job_id"]) for sn, d in row["expected"].items()
    }
    add_terminal_audits(manifest, row)
    return cfg, manifest, row


def outcome(cfg, manifest, row, folder, code):
    live = judge.verdict(cfg, row, project=manifest["project"])
    digest = archive(folder, cfg, manifest, row)
    assert report.render(folder) == code
    first = [(folder / name).read_bytes() for name in ("report.json", "report.md")]
    assert report.render(folder) == code
    assert first == [(folder / name).read_bytes() for name in ("report.json", "report.md")]
    result = json.loads(first[0])
    assert result["status"] == live["status"]
    for field in ("missing", "failures", "devices", "evidence"):
        assert result["rounds"][0][field] == live[field]
    assert json.loads((folder / "index.json").read_bytes())["rounds"][0]["sha256"] == digest
    return live, first[1].decode()


@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("condition,reason", [
    ("duplicate", "duplicate_terminal_audit"),
    ("released", "terminal_not_released"),
    ("debt", "terminal_debt"),
    ("status", "terminal_audit_contradiction"),
    ("job", "foreign_diagnostic_job"),
    ("instance", "foreign_diagnostic_job"),
])
def test_audit_contradiction_fails_even_after_device_becomes_idle(tmp_path, negative, condition, reason):
    cfg, manifest, row = current(negative)
    sn = TARGET if negative else SN
    bucket = row["diagnostics"]["jobs"][sn]
    event = bucket["events"][0]
    if condition == "duplicate":
        bucket["events"].append(dict(event, at="2026-12-21T07:32:40Z"))
    elif condition == "instance":
        bucket["instance"] = "unrelated-instance"
    else:
        event.update({"released": dict(released=False), "debt": dict(debt=True),
                      "status": dict(after="ABORTED"), "job": dict(job=999)}[condition])
    result, md = outcome(cfg, manifest, row, tmp_path, 1)
    assert reason in result["failures"]
    assert [d["serial"] for d in result["devices"] if d["status"] == "FAIL"] == [sn]
    item = next(j for j in result["evidence"]["jobs"] if j["serial"] == sn)
    assert reason in item["failures"] and item["no_active_lease"] is True
    assert any(reason in line and sn in line for line in md.splitlines())
    if condition == "duplicate":
        assert item["terminal_count"] == 2 and item["released"] is item["debt"] is None


@pytest.mark.parametrize("field", ["released", "debt", "events", "bucket", "diagnostics",
                                   "null", "released_null", "debt_null", "invalid", "returns",
                                   "return_state"])
def test_gaps_stop_dispatch_but_do_not_mask_a_failure(tmp_path, field):
    cfg, manifest, row = current()
    bucket = row["diagnostics"]["jobs"][SN]
    if field == "events":
        bucket["events"].clear()
    elif field == "bucket":
        del row["diagnostics"]["jobs"][SN]
    elif field == "diagnostics":
        del row["diagnostics"]
    elif field == "null":
        row["diagnostics"] = None
    elif field == "released_null":
        bucket["events"][0]["released"] = None
    elif field == "debt_null":
        bucket["events"][0]["debt"] = None
    elif field == "invalid":
        bucket["events"][0]["debt"] = "false"
    elif field == "returns":
        del row["returned"][SN]["returns"]
    elif field == "return_state":
        del row["returned"][SN]["returns"]["gpu"]["state"]
    else:
        del bucket["events"][0][field]
    result, md = outcome(cfg, manifest, row, tmp_path, 2)
    assert result["devices"][0]["status"] == "UNVERIFIED"
    assert result["devices"][0]["missing"] and "UNVERIFIED" in md
    row["returned"][SN]["active_lease_type"] = "job"
    result, _ = outcome(cfg, manifest, row, tmp_path, 1)
    assert "lease_retained" in result["failures"] and result["missing"]


def test_good_audit_never_erases_a_bad_one_or_physical_uncertainty(tmp_path):
    cfg, manifest, row = current()
    first, _ = outcome(cfg, manifest, row, tmp_path, 0)
    job = first["evidence"]["jobs"][0]
    assert job["terminal_count"] == 1 and job["released"] and job["debt"] is False
    assert first["devices"][0]["releases"]["gpu"]["state"] == "unverified"
    events = row["diagnostics"]["jobs"][SN]["events"]
    events.insert(0, dict(events[0], released=False, debt=True))
    row["returned"][SN]["returns"]["power-cycle"]["state"] = "debt"
    result, _ = outcome(cfg, manifest, row, tmp_path, 1)
    assert {"terminal_not_released", "terminal_debt", "duplicate_terminal_audit",
            "return_debt"} <= set(result["failures"])


@pytest.mark.parametrize("change", ["marker", "samples", "interval", "unrecognized"])
def test_no_downgrade_to_legacy_after_diagnostics_loss(tmp_path, change):
    cfg, manifest, row = sample()
    row["preview"].update(setup_times=3, patrol_times=3)
    del row["preview"]["test_times"]
    result, _ = outcome(cfg, manifest, row, tmp_path, 0)
    assert result["evidence"]["legacy"]
    if change == "samples":
        row["samples"][0]["jobs"] = {}
    elif change == "marker":
        row["audit_schema"] = 1
    elif change == "interval":
        row["preview"]["patrol_interval_s"] = 60
    else:
        row["preview"] = dict(device_ids=[1])
    result, _ = outcome(cfg, manifest, row, tmp_path, 2)
    assert not result["evidence"]["legacy"] and "job_diagnostics" in result["missing"]


@pytest.mark.parametrize("condition,exit_code", [("debt", 1), ("missing", 2), ("foreign", 1)])
def test_campaign_stops_before_the_next_slot(monkeypatch, tmp_path, condition, exit_code):
    cfg, manifest, data = current()
    cfg = scenario.Scenario.model_validate(dict(
        cfg.model_dump(), rounds=2, max_stall_s=45,
        timing=dict(profile="diagnostic", patrol_interval_s=1, wait_s=1, confirm_timeout_s=5),
    ))
    calls = []
    clock = Clock()
    env = SimpleNamespace(manifest=manifest, versions={"candidate": cfg.candidate},
                          images={}, context=None, exchange=None, admit=lambda: None)
    if condition == "foreign":
        data["diagnostics"]["project"] = "another-project"
    elif condition == "debt":
        data["diagnostics"]["jobs"][SN]["events"][0]["debt"] = True
    else:
        del data["diagnostics"]

    def work(env, config, payload, plan, devices, pool, record, accepting, publish, *_):
        calls.append(record["number"])
        record.update(data)
        publish(record)

    class Immediate:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def submit(self, fn):
            future = Future()
            future.set_result(fn())
            return future

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(campaign, "ThreadPoolExecutor", Immediate)
    monkeypatch.setattr(campaign, "plan", lambda *_: {})
    monkeypatch.setattr(campaign, "Client", lambda _: SimpleNamespace(plan=lambda *_: 7))
    monkeypatch.setattr(campaign, "execute", work)
    assert campaign.campaign(env, cfg, tmp_path, clock, clock.sleep) == exit_code
    assert calls == [1]
    assert json.loads((tmp_path / "index.json").read_bytes())["stopped"]
    assert report.render(tmp_path) == exit_code
