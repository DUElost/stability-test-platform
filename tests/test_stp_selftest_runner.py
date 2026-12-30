"""Offline U4 contracts. No daemon, network, Agent installation or database required."""

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from tools.stp_selftest.runner import (
    campaign,
    client,
    environment,
    evidence,
    execute,
    judge,
    report,
    scenario,
)
from tools.stp_selftest.runner.__main__ import main

ROOT = Path(__file__).resolve().parents[1]
TARGET = "P1H03D07"
MODULE = "tools.stp_selftest.runner"


def config(**kwargs):
    return scenario.Scenario.model_validate(
        dict(
            dict(
                candidate="e" * 40, case="normal", stage="1x1", rounds=1, interval_s=10, settle_s=60
            ),
            **kwargs,
        )
    )


def inventory(stage):
    n, per = map(int, stage.split("x"))
    hosts = [
        dict(
            name=f"H{i:02}",
            host_id=f"test-{i}",
            devices=[dict(serial=f"P1H{i:02}D{j:02}") for j in range(1, per + 1)],
        )
        for i in range(1, n + 1)
    ]
    return dict(
        stage=stage,
        hosts=hosts,
        api="http://server:8000",
        project="stp-p1-test",
        specialty_key="power-cycle",
        project_key="stp-p1",
    )


@pytest.fixture
def payload(tmp_path):
    template = ROOT / scenario.TEMPLATE
    target = tmp_path / scenario.TEMPLATE
    target.parent.mkdir(parents=True)
    target.write_bytes(template.read_bytes())
    catalog = {"tools": {}}
    digest = hashlib.sha256(b"fixture").hexdigest()
    packages = {}
    steps = [
        step for _, step in scenario.lifecycle_steps(json.loads(template.read_text())["lifecycle"])
    ]
    steps.extend(dict(step_id=s, version="1.0.0") for s in scenario.RETURN_STEPS)
    for step in steps:
        name = step["step_id"]
        folder = tmp_path / "packages" / name
        folder.mkdir(parents=True)
        (folder / (step["version"] + ".tar.gz")).write_bytes(b"fixture")
        packages[name] = dict(sha256=digest, version=step["version"])
        catalog["tools"][name] = dict(
            versions=[dict(package_sha256=digest, retired=False, version=step["version"])]
        )
    (tmp_path / "tool_manifest.json").write_text(json.dumps(catalog))
    versions = dict(
        packages=packages,
        sha256={
            p: hashlib.sha256((tmp_path / p).read_bytes()).hexdigest()
            for p in (scenario.TEMPLATE, "tool_manifest.json")
        },
    )
    timing = scenario.Timing(profile="normal", patrol_interval_s=60, wait_s=2, confirm_timeout_s=5)
    with pytest.raises(scenario.Mismatch, match="package_set"):
        scenario.plan(
            tmp_path,
            dict(versions, packages={k: packages[k] for k in scenario.STEPS}),
            "u4",
            timing,
        )
    result = scenario.plan(tmp_path, versions, "u4", timing)
    next((tmp_path / "packages").glob("*/*.tar.gz")).write_bytes(b"bad")
    with pytest.raises(scenario.Mismatch, match="package"):
        scenario.plan(tmp_path, versions, "u4", timing)
    return result


def test_plan_create_current_contract_and_missing_specialty(payload):
    # Isolate import-time settings without connecting to a database or loading any site configuration.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys,json
from pydantic import ValidationError
from backend.api.routes.plans import PlanCreate
payload=json.load(sys.stdin)
assert len(PlanCreate.model_validate(payload).steps)==7
del payload["specialty_key"]
try:
    PlanCreate.model_validate(payload)
except ValidationError as error:
    assert error.errors()[0]['loc']==('specialty_key',)
else:
    raise AssertionError('missing specialty accepted')
""",
        ],
        check=True,
        input=json.dumps(payload),
        text=True,
        cwd=ROOT,
        env=dict(
            PATH=os.environ["PATH"],
            TESTING="1",
            DATABASE_URL="postgresql+psycopg://no-route.invalid/stp_selftest_test",
        ),
    )
    assert [s["params"]["test_times"] for s in payload["steps"][4:6]] == [3, 3]
    assert payload["steps"][4]["retry"] == 1
    assert payload["steps"][3]["params"]["mtk_sublog_cmd"] is None


def preview(payload):
    life = dict(
        init=[],
        patrol={"steps": [], "interval_seconds": payload["patrol_interval_seconds"]},
        teardown=[],
        timeout_seconds=1200,
    )
    for step in payload["steps"]:
        group = life[step["stage"]]
        (group if isinstance(group, list) else group["steps"]).append(
            dict(
                step_id=step["step_key"],
                action="script:" + step["script_name"],
                version=step["script_version"],
                retry=step["retry"],
                timeout_seconds=step["timeout_seconds"],
                params=copy.deepcopy(step["params"]),
            )
        )
    return dict(
        plan_id=7,
        device_ids=[42],
        device_count=1,
        job_count=1,
        lifecycle=life,
        confirmation_fingerprint="fp",
    )


@pytest.mark.parametrize(
    "issue",
    [
        "setup",
        "patrol",
        "ids",
        "warning",
        "chain",
        "retry",
        "plan",
        "wait",
        "confirm",
        "period",
        "none",
    ],
)
def test_preview_gates_before_dispatch(payload, issue):
    saved = dict(
        payload, id=7, steps=[dict(copy.deepcopy(s), enabled=True) for s in payload["steps"]]
    )
    raw = preview(payload)
    if issue == "setup":
        raw["lifecycle"]["init"][-1]["params"]["test_times"] = 100
    elif issue == "patrol":
        del raw["lifecycle"]["patrol"]["steps"][0]["params"]["test_times"]
    elif issue == "ids":
        raw["device_ids"] = [43]
    elif issue == "warning":
        raw["warnings"] = ["serial conflict"]
    elif issue == "chain":
        saved["next_plan_id"] = 8
    elif issue == "retry":
        raw["lifecycle"]["init"][0]["retry"] = 0
    elif issue == "plan":
        saved["patrol_interval_seconds"] = 1
    elif issue == "wait":
        saved["steps"][4]["params"]["wait_seconds"] = 1
    elif issue == "confirm":
        raw["lifecycle"]["patrol"]["steps"][0]["params"]["reboot_confirm_timeout_seconds"] = 30
    elif issue == "period":
        raw["lifecycle"]["patrol"]["interval_seconds"] = 1
    sent = []

    def exchange(path, body, token):
        if path == "/auth/token":
            return dict(access_token="test")
        if path == "/plans/7":
            return dict(data=saved)
        if path.endswith("/preview"):
            return dict(data=raw)
        assert token == "test" and path == "/plans/7/run"
        sent.append(body)
        return dict(data=dict(id=42))

    api = client.Client(exchange)
    if issue == "none":
        assert api.plan(payload, 7) == 7
        api.dispatch(7, api.preview(7, payload, [42]))
        assert sent == [dict(device_ids=[42], confirmation_fingerprint="fp")]
        assert api.timing["plan"] == api.timing["preview"]
        assert api.timing["plan"]["patrol_interval_s"] == 60
        for stage in ("setup", "patrol"):
            assert api.timing["plan"][stage]["wait_seconds"] == 2
            assert api.timing["plan"][stage]["reboot_confirm_timeout_seconds"] == 5
    else:
        with pytest.raises(scenario.Mismatch):
            api.preview(7, payload, [42])
        assert not sent


@pytest.mark.parametrize(
    "invalid",
    [
        {"rounds": 0},
        {"rounds": None},
        {"duration_s": 1},
        {"interval_s": 0},
        {"settle_s": float("inf")},
        {"case": "normal", "target": TARGET},
        {"case": "ignore-reboot"},
        {"pools": [["P1H01D01"], ["P1H01D01"]]},
        {"pools": [["foreign"]]},
        {"concurrency": 2},
        {"case": "reconnect", "target": TARGET, "window_s": 2},
        {"server": "outside"},
    ],
)
def test_config_rejects_bad_inputs(invalid):
    with pytest.raises((ValidationError, scenario.Mismatch)):
        config(**invalid).resolve(inventory("1x1"), {"candidate": "e" * 40})


def test_clock_no_catchup_deadline_and_rounds():
    ticks = campaign.Schedule(config(rounds=5), 100)
    assert ticks.due(100) == (0, 0, 0)
    assert ticks.due(109) is None and ticks.delay(109) == 1
    assert ticks.due(137) == (3, 2, 7) and ticks.due(137) is None
    assert ticks.due(140) == (4, 0, 0) and ticks.due(150) is None
    ticks = campaign.Schedule(config(rounds=None, duration_s=21), 100)
    assert ticks.due(100) == (0, 0, 0)
    assert ticks.due(121)[0:2] == (3, 2) and ticks.next >= ticks.limit


def add_terminal_audits(manifest, data):
    audits = [
        dict(kind="job_terminalized", job=j["id"], at="2026-12-21T07:32:39.325Z",
             before="RUNNING", after=j["status"], released=True, debt=False)
        for j in data["platform"]["jobs"]
    ]
    env = SimpleNamespace(manifest=manifest, audit=lambda run: audits, signals=lambda host, since: [])
    data["started_at"] = 1
    data["diagnostics"] = evidence.capture(env, data)


def sample(negative=False, *, stage="1x1"):
    cfg = (
        config(stage="5x10", case="ignore-reboot", target=TARGET, window_s=40)
        if negative
        else config(stage=stage)
    )
    manifest = inventory(cfg.stage)
    _, targets = cfg.resolve(manifest, dict(candidate=cfg.candidate))
    n = len(targets)
    run = dict(
        id=8,
        plan_id=7,
        status="PARTIAL_SUCCESS" if negative else "SUCCESS",
        summary=dict(
            total=n,
            completed=n - int(negative),
            failed_only=int(negative),
            aborted=0,
            abort_requested=False,
        ),
        devices=[],
        jobs=[],
    )
    r = dict(
        number=1,
        plan_id=7,
        run_id=8,
        expected={},
        returned={},
        agents={},
        files={},
        events=[],
        samples=[
            dict(
                elapsed_s=10,
                cycles={},
                waiting=0,
                status="RUNNING",
                online=n,
                leased=n,
                progressing=n,
                query_ms=5,
            )
        ],
        platform=run,
        injections=[],
        dispatch_s=0,
        elapsed_s=30,
        # Legacy U4 preview. Current rounds also carry the patrol interval and Job samples.
        preview=dict(device_ids=list(range(1, n + 1)), confirmed=True, test_times=3),
    )
    for i, (sn, host) in enumerate(targets.items(), 1):
        bad = negative and sn == TARGET
        count = 0 if bad else 3
        job = 100 + i
        status = "FAILED" if bad else "COMPLETED"
        row = r["expected"][sn] = dict(
            id=i,
            host=host["name"],
            host_id=host["host_id"],
            job_id=job,
            instance=host["name"],
            initial=dict(boot_id="boot0"),
            claimed=True,
            end=dict(boot_id=f"boot{count}", ready=True, ignore_reboot=False),
        )
        r["returned"][sn] = dict(
            status="ONLINE",
            adb_connected=True,
            id=i,
            host_id=row["host_id"],
            active_lease_type=None,
            returns={"gpu": {"state": "unverified"}, "power-cycle": {"state": "unverified"},
                     "usb_net": {"state": "returned"}},
        )
        r["agents"][sn] = dict(
            serial=sn,
            job_id=str(job),
            test_times=3,
            initial_boot_id="boot0",
            cycles_done=count,
            driver="host_adb",
            last_boot_id=f"boot{count}",
        )
        r["samples"][0]["cycles"][sn] = count
        run["devices"].append(
            dict(
                job_id=job,
                device_id=i,
                host_id=row["host_id"],
                device_serial=sn,
                job_status=status,
                patrol_cycle_count=8,
                busy_lease_job_id=None,
            )
        )
        traces = [
            dict(job_id=job, step_id=s, status="COMPLETED")
            for s in scenario.STEPS
            if s != scenario.STEPS[5]
        ]
        traces[-2]["metrics"] = dict(test_times=3, initial_boot_id="boot0")
        run["jobs"].append(
            dict(
                id=job,
                plan_id=7,
                plan_run_id=8,
                device_id=i,
                device_serial=sn,
                host_id=row["host_id"],
                status=status,
                traces=traces,
            )
        )
        fname = f"powercycle_adb_20261221_000000_{sn}"
        metrics = dict(
            run_id=fname,
            driver="host_adb",
            cycles_done=count,
            device_online_on_finish=True,
            expected_cycles=3,
            final_status="FAIL" if bad else "PASS",
            reboot_failures=int(bad),
        )
        traces[-1].update(metrics=dict(metrics, result_bytes=100), filename=fname + ".json")
        entries = (
            [dict(cycle=1, status="FAIL", reason="reboot_not_effective")]
            if bad
            else [dict(cycle=k, boot_id=f"boot{k}", status="PASS") for k in range(1, 4)]
        )
        r["files"][sn] = dict(
            filename=fname + ".json",
            run_id=fname,
            sha256="a" * 64,
            size=100,
            entries=entries,
            driver="host_adb",
            metrics=metrics,
        )

        def event(kind, boot, serial=sn, owner=host["name"], **kwargs):
            r["events"].append(
                dict(
                    event=kind,
                    seq=len(r["events"]) + 1,
                    boot_id=f"boot{boot}",
                    host=owner,
                    instance=owner,
                    serial=serial,
                    **kwargs,
                )
            )

        if bad:
            traces.append(dict(job_id=job, step_id=scenario.STEPS[5], status="FAILED"))
            event("fault", 0, command="ignore-reboot", ignore_reboot=True)
            for _ in range(3):
                event("reboot_accepted", 0)
                event("reboot_ignored", 0, result="injected")
            event("fault", 0, command="allow-reboot", ignore_reboot=False)
            r["injections"] = [dict(action="ignore-reboot"), dict(action="allow-reboot")]
        else:
            for k in range(1, 4):
                event("reboot_accepted", k - 1)
                event("rebooted", k, old_boot_id=f"boot{k - 1}")
                event("ready", k, old_boot_id=f"boot{k - 1}", ready=True, state="device")
    return cfg, manifest, r


def test_147_real_vs_150_platform_duplicate_and_missing_file():
    cfg, _, row = sample(True)
    row["events"].append(row["events"][0].copy())
    v = judge.verdict(cfg, row)
    assert v["status"] == "PASS" and v["effective"] == 147
    assert v["by_host"] == dict(H01=30, H02=30, H03=27, H04=30, H05=30)
    bad = next(r for r in v["devices"] if r["serial"] == TARGET)
    assert (bad["attempts"], bad["retries"], bad["effective"]) == (3, 2, 0)
    row["files"].pop("P1H01D01")
    assert judge.verdict(cfg, row)["status"] == "UNVERIFIED"
    row["platform"]["summary"]["cycles_done"] = 150
    row["platform"]["status"] = "SUCCESS"
    v = judge.verdict(cfg, row)
    assert (
        v["status"] == "FAIL"
        and "aggregate_cycles" in v["failures"]
        and "result_file" in v["missing"]
    )


@pytest.mark.parametrize(
    "mutation", ["owner", "claim", "host", "job", "file", "trace", "retry", "duplicate"]
)
def test_positive_contradictions_cannot_pass(mutation):
    cfg, _, r = sample(True)
    if mutation == "owner":
        r["events"][0]["host"] = "H02"
    elif mutation == "claim":
        r["returned"][TARGET]["active_lease_type"] = "JOB"
    elif mutation == "host":
        r["platform"]["devices"][0]["host_id"] = "wrong"
    elif mutation == "job":
        r["platform"]["jobs"][0]["plan_run_id"] = 10
    elif mutation == "file":
        r["files"][TARGET]["entries"][0]["reason"] = "random_failure"
    elif mutation == "trace":
        r["platform"]["jobs"][0]["traces"][-1]["metrics"]["cycles_done"] = 4
    elif mutation == "retry":
        r["events"] = [e for e in r["events"] if e["event"] != "reboot_ignored"]
    else:
        r["events"].append(dict(r["events"][0], boot_id="conflict"))
    assert judge.verdict(cfg, r)["status"] == "FAIL"


def test_missing_ledger_is_unverified_and_does_not_mask_failure():
    cfg, _, r = sample()
    r["events"] = []
    assert judge.verdict(cfg, r)["status"] == "UNVERIFIED"
    r["platform"]["jobs"][0]["status"] = "FAILED"
    assert judge.verdict(cfg, r)["status"] == "FAIL"


def test_ledger_filters_commands_rejects_replacement_and_gap(tmp_path):
    path = tmp_path / "events.jsonl"
    row = dict(host="H01", instance="abc", schema=1, seq=1, serial="P1H01D01", event="started")
    path.write_text(json.dumps(row) + "\n")
    window = environment.Window(
        {"H01": path}, {"H01": "abc"}, {"P1H01D01": {"name": "H01"}}, ["P1H01D01"]
    )
    record = dict(events=[])
    with path.open("a") as f:
        f.write(json.dumps(dict(row, seq=2, event="received", command="secret-command")) + "\n")
        f.write(json.dumps(dict(row, seq=3, event="rebooted", command="secret-command")))
    window.read(record)
    assert not record["events"]
    with path.open("a") as f:
        f.write("\n" + json.dumps(dict(row, seq=5)) + "\n")
    with pytest.raises(RuntimeError, match="gap"):
        window.read(record)
    assert len(record["events"]) == 1 and "secret-command" not in json.dumps(record)
    path.write_text("")
    with pytest.raises(RuntimeError, match="replaced"):
        window.read(record)


def test_does_not_consume_arbitrary_artifacts(tmp_path):
    item = dict(
        id=42,
        step_id="powercycle_adb_finish",
        output=json.dumps(
            {"detail_uri": "/shared/control/../../admin", "metrics": {"secret": "sample-value"}}
        ),
    )
    with pytest.raises(scenario.Mismatch):
        client.trace(item)
    item["output"] = json.dumps({"metrics": {"cycles_done": 3, "secret": "sample-value"}})
    assert "sample-value" not in json.dumps(client.trace(item))
    directory = tmp_path / "power-cycle/legacy/results"
    directory.mkdir(parents=True)
    (tmp_path / "foreign").write_text("not-json")
    (directory / "fake.json").symlink_to(tmp_path / "foreign")
    assert environment.read_detail(tmp_path, "fake.json") is None


def test_cgroup_checks_even_without_python_in_service():
    data = "40000 100000\n123\n0\n256\n76\n8\nusage_usec 39\noom_kill 0\nfds 27\n"
    seen = []
    eng = SimpleNamespace(check_cgroup=lambda svc, text: seen.append(text))
    assert environment.resource_sample(eng, {}, data)["fds"] == 27
    assert seen == ["40000 100000 123 0 256"]
    with pytest.raises(scenario.Mismatch):
        environment.resource_sample(eng, {}, data.replace("oom_kill 0", "oom_kill 1"))


def test_occupied_or_foreign_lease_rejected():
    cfg, _, r = sample()
    matrix = r["platform"]["devices"]
    matrix[0]["busy_lease_job_id"] = 999
    with pytest.raises(scenario.Mismatch, match="wrong_lease"):
        execute.validate_matrix(r, matrix)
    assert not execute.returned(dict(active_lease_type="JOB", status="ONLINE", adb_connected=True))


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


def timed_sample(profile="diagnostic", rounds=1):
    _, manifest, data = sample()
    diagnostic = profile == "diagnostic"
    period, wait = (1, 1) if diagnostic else (60, 2)
    cfg = config(
        rounds=rounds,
        interval_s=10 if diagnostic else 300,
        settle_s=60 if diagnostic else 360,
        max_stall_s=45 if diagnostic else 150,
        timing=dict(profile=profile, patrol_interval_s=period, wait_s=wait, confirm_timeout_s=5),
    )
    params = dict(test_times=3, wait_seconds=wait, reboot_confirm_timeout_seconds=5)
    clocks = dict(
        patrol_interval_s=period,
        plan_timeout_s=1200,
        setup=dict(params, boot_timeout_seconds=300),
        patrol=dict(params, inline_wait_max_seconds=35),
    )
    data["preview"].update(patrol_interval_s=period)
    data["agents"]["P1H01D01"].update(params)
    data.update(
        terminal_s=21,
        returned_s=23,
        timing=dict(plan=clocks, preview=copy.deepcopy(clocks), requested=cfg.model_dump()),
    )
    add_terminal_audits(manifest, data)
    return cfg, manifest, data


def test_busy_slot_skipped_while_previous_pool_runs(monkeypatch, tmp_path):
    clock = Clock()
    cfg, manifest, data = timed_sample(rounds=2)
    env = SimpleNamespace(
        admit=lambda: None,
        context=None,
        exchange=None,
        images={},
        manifest=manifest,
        versions={"candidate": "e" * 40},
    )
    monkeypatch.setattr(campaign, "plan", lambda *_: {})
    monkeypatch.setattr(campaign, "Client", lambda _: SimpleNamespace(plan=lambda *_: 7))

    def work(env, config, payload, plan_id, devices, pool, record, accepting, publish, *_):
        record.update(copy.deepcopy(data))
        add_terminal_audits(manifest, record)
        publish(record)

    class Executor:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def submit(self, action):
            done_at = clock() + 15
            result = action()
            return SimpleNamespace(done=lambda: clock() >= done_at, result=lambda: result)

        def __exit__(self, *args):
            clock.sleep(15)

    monkeypatch.setattr(campaign, "execute", work)
    monkeypatch.setattr(campaign, "ThreadPoolExecutor", Executor)
    assert campaign.campaign(env, cfg, tmp_path, clock, clock.sleep) == 2
    result = report.summarize(tmp_path)
    assert result["scheduled"] == 2 and result["sent"] == result["missed"]["busy"] == 1


@pytest.mark.parametrize("aborting", [True, False])
def test_timeout_never_forces_abort_and_always_restores_fault(tmp_path, monkeypatch, aborting):
    clock = Clock()
    _, manifest, data = sample()
    sn = "P1H01D01"
    cfg = (
        config(case="abort", settle_s=4)
        if aborting
        else config(case="ignore-reboot", target=sn, window_s=3, settle_s=4)
    )
    pools, devices = cfg.resolve(manifest, {"candidate": cfg.candidate})
    events = tmp_path / "events.jsonl"
    events.write_text(json.dumps(dict(host="H01", instance="H01", seq=0)) + "\n")
    commands, aborts = [], []
    live = {
        sn: dict(
            id=1, host_id="test-1", adb_connected=True, status="ONLINE", active_lease_type=None
        )
    }

    def control(name, action="status", target=None):
        if target:
            commands.append(action)
        return dict(
            host=name,
            gaps=0,
            instance=name,
            devices=[
                dict(
                    serial=sn, boot_id="boot0", ready=True, ignore_reboot=action == "ignore-reboot"
                )
            ],
        )

    def abort(run_id):
        aborts.append((clock(), run_id))
        return dict(plan_run_id=run_id, already_terminal=False)

    def observe(_):
        if clock() == 2:
            with events.open("a") as f:
                f.write(
                    json.dumps(
                        dict(
                            host="H01",
                            instance="H01",
                            seq=1,
                            serial=sn,
                            schema=1,
                            event="ready",
                            boot_id="boot1",
                            old_boot_id="boot0",
                            ready=True,
                        )
                    )
                    + "\n"
                )
        return {}, {sn: dict(job_id=101, cycles_done=1, last_boot_id="boot1")}, {}

    api = SimpleNamespace(
        devices=lambda *_: live,
        preview=lambda *_: {},
        dispatch=lambda *_: 8,
        read=lambda *_: dict(data["platform"], status="RUNNING"),
        abort=abort,
    )
    monkeypatch.setattr(execute, "Client", lambda *_: api)
    env = SimpleNamespace(
        admit=lambda: None,
        exchange=None,
        control=control,
        observe=observe,
        paths={"H01": events},
        instances={"H01": "H01"},
        shared=tmp_path,
    )
    record = {"number": 1}
    execute.execute(
        env, cfg, {}, 7, devices, pools[0], record, lambda: True, lambda _: None, clock, clock.sleep
    )
    assert record["missing"] == ["TimeoutError"]
    assert judge.verdict(cfg, record)["status"] == "UNVERIFIED"
    assert aborts == ([(2, 8)] if aborting else [])
    assert commands == ([] if aborting else ["ignore-reboot", "allow-reboot"])


def test_replay_and_stop_do_not_call_a_live_backend(tmp_path, monkeypatch, capsys):

    cfg, manifest, r = sample()
    campaign.save(tmp_path / "round-00001.json", r)
    digest = hashlib.sha256((tmp_path / "round-00001.json").read_bytes()).hexdigest()
    index = dict(
        config=cfg.model_dump(),
        complete=False,
        stopped=False,
        scheduled=1,
        sent=1,
        missed=dict(busy=0, late=0, stopped=0),
        versions=dict(candidate=cfg.candidate),
        manifest=manifest,
        plan_id=7,
        rounds=[dict(number=1, pool=0, run_id=8, sha256=digest)],
    )
    campaign.save(tmp_path / "index.json", index)
    monkeypatch.setattr(sys, "argv", [MODULE, "status", str(tmp_path)])
    assert main() == 0 and '"run": 8' in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [MODULE, "stop", str(tmp_path)])
    assert main() == 0 and (tmp_path / "STOP").exists()
    monkeypatch.setattr(sys, "argv", [MODULE, "replay", str(tmp_path)])
    assert main() == 2
    campaign.save(tmp_path / "index.json", dict(index, complete=True))
    assert main() == 0
    before = (tmp_path / "report.json").read_bytes()
    assert main() == 0 and (tmp_path / "report.json").read_bytes() == before
    r["files"].clear()
    campaign.save(tmp_path / "round-00001.json", r)
    assert main() == 2
    r["platform"]["jobs"][0]["status"] = "FAILED"
    campaign.save(tmp_path / "round-00001.json", r)
    assert main() == 1


def test_examples_are_closed_over_the_pinned_inventory():
    for path in sorted((environment.HERE / "examples").glob("*.json")):
        cfg = scenario.Scenario.model_validate_json(path.read_bytes())
        cfg.resolve(inventory(cfg.stage), {"candidate": cfg.candidate})
        with pytest.raises(scenario.Mismatch, match="candidate"):
            cfg.resolve(inventory(cfg.stage), {"candidate": "a" * 40})


def test_fault_recovery_and_stale_transport():
    cfg, _, r = sample()
    sn = "P1H01D01"
    row = r["expected"][sn]
    cfg = cfg.model_copy(update=dict(case="reconnect", target=sn, window_s=2))
    for e in r["events"]:
        e["seq"] += 2
    faults = [
        dict(
            event="fault",
            host="H01",
            serial=sn,
            instance="H01",
            seq=i,
            generation=i,
            transport_id=i,
            boot_id="boot0",
            ready=i == 2,
            command=action,
        )
        for i, action in enumerate(["offline", "online"], 1)
    ]
    r["injections"] = [dict(action=e["command"]) for e in faults]
    r["events"][:0] = faults
    assert judge.verdict(cfg, r)["status"] == "PASS"
    faults[1]["transport_id"] = 1
    assert judge.verdict(cfg, r)["status"] == "FAIL"
    assert row["initial"]["boot_id"] == "boot0"


def test_redacts_job_failure_and_never_sends_mutation_twice():
    step = dict(step_id="__job__", error_message="secret-should-not-leak package_unavailable")
    job = client.job_record(dict(status="FAILED", status_reason="private-text", step_traces=[step]))
    assert job == dict(status="FAILED", failure="package_unavailable", traces=[])
    sent = []

    def exchange(path, body, token):
        if path == "/auth/token":
            return dict(access_token="temporary")
        sent.append(path)
        return dict(http_error=503)

    with pytest.raises(RuntimeError, match="HTTP 503"):
        client.Client(exchange).dispatch(7, {})
    assert sent == ["/plans/7/run"]


def test_abort_receipt_does_not_hide_a_second_ready_boot():
    cfg, _, r = sample()
    r["started_at"] = 1
    for i, event in enumerate(r["events"], 1):
        event["at"] = f"1970-01-01T00:00:{i + 1:02d}Z"
    cfg = cfg.model_copy(update={"case": "abort"})
    sn = "P1H01D01"
    run = r["platform"]
    run["status"] = "FAILED"
    run["summary"].update(aborted=1, completed=0, abort_requested=True, failed=1)
    run["jobs"][0]["status"] = run["devices"][0]["job_status"] = "ABORTED"
    r["samples"][0]["cycles"][sn] = 1
    r["abort"] = dict(progress={sn: 1}, at=11, already_terminal=False, abort_requested_jobs=[101])
    r["agents"][sn].update(cycles_done=1, last_boot_id="boot1")
    r["files"][sn]["entries"] = r["files"][sn]["entries"][:1]
    for metrics in (r["files"][sn]["metrics"], run["jobs"][0]["traces"][-1]["metrics"]):
        metrics.update(cycles_done=1, final_status="INCOMPLETE")
    original = r["events"]
    r["events"] = original[:3]
    r["expected"][sn]["end"]["boot_id"] = "boot1"
    assert judge.verdict(cfg, r)["status"] == "PASS"
    r["abort"]["abort_requested_jobs"] = [999]
    assert "foreign_abort" in judge.verdict(cfg, r)["failures"]
    r["abort"]["abort_requested_jobs"] = [101]
    r["events"] = original[:6]
    r["expected"][sn]["end"]["boot_id"] = "boot2"
    result = judge.verdict(cfg, r)
    assert result["status"] == "FAIL" and result["effective"] == 2
    assert {"file_boot_ids", "platform_count", "agent_count"} <= set(result["failures"])


def test_cli_proof_rejects_foreign_candidate_before_sandbox(tmp_path, monkeypatch):
    source = environment.HERE / "examples/one.json"
    output = tmp_path / "new"
    lab = SimpleNamespace(
        load=lambda *_: ({}, inventory("1x1"), {}),
        read=lambda *_: dict(candidate="a" * 40),
    )
    monkeypatch.setattr("tools.stp_selftest.runner.proof.u3", lambda *_: lab)
    monkeypatch.setattr(
        sys, "argv", [MODULE, "proof", str(source), str(tmp_path / "u3"), str(output)]
    )
    with pytest.raises(scenario.Mismatch, match="candidate_mismatch"):
        main()
    assert not list(output.iterdir())


def test_compose_http_and_control_are_bound_to_admitted_container_ids(monkeypatch):
    lab = environment.Compose.__new__(environment.Compose)
    lab.members = {"container": {"server": "admitted-server", "h01": "admitted-h01"}}
    lab.owners = {"H01": {"directory": "/evidence/example"}}
    lab.instances = {"H01": "instance"}
    calls = []

    def run(cmd, **kwargs):
        assert cmd[:4] == ["docker", "--host=unix:///var/run/docker.sock", "exec", "-i"]
        assert kwargs["cwd"] == "/" and "DOCKER_HOST" not in kwargs["env"]
        assert "private-canary" not in str(cmd)
        calls.append((cmd[4:], json.loads(kwargs["input"])))
        return SimpleNamespace(returncode=0, stdout=b'{"ok":true}')

    monkeypatch.setattr(environment.subprocess, "run", run)
    assert lab.exchange("/plans/1", None, "private-canary") == {"ok": True}
    assert calls[0][0][:3] == ["admitted-server", "python", "-c"]
    assert calls[0][1]["token"] == "private-canary"
    lab.control("H01", "offline", "P1H01D07")
    assert calls[1][0] == [
        "admitted-h01",
        "python",
        "-m",
        "tools.stp_selftest",
        "control",
        "--run-dir",
        "/evidence/example",
        "--instance",
        "instance",
        "offline",
        "P1H01D07",
    ]
    with pytest.raises(KeyError):
        lab.control("H02")
    assert len(calls) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"case": "normal", "abort_after_accepted": 2},
        {"case": "ignore-reboot", "target": "P1H01D01", "window_s": 5, "abort_after_accepted": 2},
        {"case": "reconnect", "target": "P1H01D01", "window_s": 2, "abort_after_accepted": 2},
        {"case": "abort", "abort_after_accepted": 0},
        {"case": "abort", "abort_after_accepted": 4},
        {"case": "abort", "abort_after_accepted": True},
        {"case": "abort", "abort_after_accepted": "2"},
    ],
)
def test_abort_after_accepted_rejects_invalid_configs(invalid):
    with pytest.raises((ValidationError, scenario.Mismatch)):
        config(**invalid)


def test_abort_after_accepted_preserves_legacy_fingerprint_and_waits_for_nth_attempt(
    tmp_path, monkeypatch
):
    base = config(case="abort")
    assert "abort_after_accepted" not in base.model_dump()
    legacy_raw = json.dumps(base.model_dump(), sort_keys=True, separators=(",", ":"))
    assert base.fingerprint() == hashlib.sha256(legacy_raw.encode()).hexdigest()

    explicit = config(case="abort", abort_after_accepted=2)
    assert explicit.model_dump()["abort_after_accepted"] == 2
    assert explicit.fingerprint() != base.fingerprint()
    assert scenario.Scenario.model_validate(explicit.model_dump()) == explicit

    clock = Clock()
    _, manifest, data = sample()
    sn = "P1H01D01"
    cfg = config(case="abort", settle_s=6, abort_after_accepted=2)
    pools, devices = cfg.resolve(manifest, {"candidate": cfg.candidate})
    events = tmp_path / "events.jsonl"
    events.write_text(json.dumps(dict(host="H01", instance="H01", seq=0)) + "\n")
    aborts = []
    live = {
        sn: dict(
            id=1, host_id="test-1", adb_connected=True, status="ONLINE", active_lease_type=None
        )
    }

    def control(name, action="status", target=None):
        return dict(
            host=name,
            gaps=0,
            instance=name,
            devices=[dict(serial=sn, boot_id="boot0", ready=True, ignore_reboot=False)],
        )

    def abort(run_id):
        aborts.append((clock(), run_id))
        return dict(plan_run_id=run_id, already_terminal=False)

    def observe(_):
        if clock() == 2:
            with events.open("a") as f:
                for seq, row in (
                    (1, dict(event="reboot_accepted", boot_id="boot0")),
                    (2, dict(event="rebooted", boot_id="boot1", old_boot_id="boot0")),
                    (3, dict(event="ready", boot_id="boot1", old_boot_id="boot0", ready=True)),
                ):
                    f.write(
                        json.dumps(dict(host="H01", instance="H01", seq=seq, serial=sn, schema=1, **row))
                        + "\n"
                    )
        elif clock() == 4:
            with events.open("a") as f:
                f.write(
                    json.dumps(
                        dict(
                            host="H01",
                            instance="H01",
                            seq=4,
                            serial=sn,
                            schema=1,
                            event="reboot_accepted",
                            boot_id="boot1",
                        )
                    )
                    + "\n"
                )
        return {}, {sn: dict(job_id=101, cycles_done=1, last_boot_id="boot1")}, {}

    api = SimpleNamespace(
        devices=lambda *_: live,
        preview=lambda *_: {},
        dispatch=lambda *_: 8,
        read=lambda *_: dict(data["platform"], status="RUNNING"),
        abort=abort,
    )
    monkeypatch.setattr(execute, "Client", lambda *_: api)
    env = SimpleNamespace(
        admit=lambda: None,
        exchange=None,
        control=control,
        observe=observe,
        paths={"H01": events},
        instances={"H01": "H01"},
        shared=tmp_path,
    )
    record = {"number": 1}
    execute.execute(
        env, cfg, {}, 7, devices, pools[0], record, lambda: True, lambda _: None, clock, clock.sleep
    )
    assert aborts == [(4, 8)]
