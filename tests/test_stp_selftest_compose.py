"""U3 offline contracts. No Docker daemon, host ADB or database access."""

import copy
import errno
import importlib
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

layout = importlib.import_module("deploy.stp-selftest.layout")
lab = importlib.import_module("deploy.stp-selftest.lab")
engine = importlib.import_module("deploy.stp-selftest.engine")
network = importlib.import_module("deploy.stp-selftest.network")

PROJECT = "stp-p1-012345abcdef"
USER = "1001:1001"
IMAGE = PROJECT + ":candidate"


@pytest.fixture
def spec():
    return lab.read(layout.HERE / "inventory.json")


@pytest.fixture
def manifest(spec):
    return layout.inventory(spec, PROJECT, "5x10")


@pytest.mark.parametrize("field", ["offset", "name", "volume", "serial_prefix"])
def test_duplicate_in_future_stage_blocks_first_host(spec, field):
    spec["hosts"][4][field] = spec["hosts"][0][field]
    with pytest.raises(ValueError, match="duplicate"):
        layout.inventory(spec, PROJECT, "1x1")


@pytest.mark.parametrize("field,value", [
    ("volume", "../db"), ("offset", 2), ("offset", 255), ("host_id", "AUTO"),
    ("serial_prefix", "foreign"), ("name", "v2"),
])
def test_bad_host_mapping(spec, field, value):
    spec["hosts"][0][field] = value
    with pytest.raises(ValueError):
        layout.inventory(spec, PROJECT, "5x10")


def test_site_move_without_site_access(spec, manifest):
    rehearsal, control = "192.0.2.201", "192.0.2.200"
    layout.verify_site(manifest, rehearsal, control, {rehearsal})
    for addresses in ({control}, {rehearsal, control}, set()):
        with pytest.raises(ValueError, match="designated"):
            layout.verify_site(manifest, rehearsal, control, addresses)
    for new in (rehearsal, manifest["hosts"][3]["ip"]):
        with pytest.raises(ValueError):
            layout.verify_site(manifest, rehearsal, new)
    spec["data"] = spec["business"]
    with pytest.raises(ValueError):
        layout.inventory(spec, PROJECT, "1x1")
    with pytest.raises(ValueError):
        layout.inventory(spec, "v2", "1x1")


def test_three_shapes_share_the_same_server_and_keep_h01(tmp_path, spec):
    lab.render(tmp_path, spec, PROJECT, IMAGE, USER)
    initial, single, full = [lab.read(tmp_path / f"{s}.json") for s in layout.STAGES]
    assert initial["hosts"][0]["devices"] == single["hosts"][0]["devices"][:1]
    assert single["hosts"][0] == full["hosts"][0]
    serials = {d["serial"] for row in full["hosts"] for d in row["devices"]}
    assert len(serials) == 50 and {"P1H01D07", "P1H03D07"} <= serials
    assert len({h["host_id"] for h in full["hosts"]}) == 5
    assert len({h["ip"] for h in full["hosts"]}) == 5
    assert full["specialty_key"] == "power-cycle"
    files = [lab.read(tmp_path / f"{s}.compose.json") for s in layout.STAGES]
    assert files[0]["services"]["server"] == files[1]["services"]["server"]
    assert files[1]["services"].items() <= files[2]["services"].items()
    assert files[1]["volumes"].items() <= files[2]["volumes"].items()


def test_bounded_private_stack(tmp_path, manifest):
    cfg = layout.compose(tmp_path, manifest, IMAGE, USER)
    services = cfg["services"]
    assert set(services) == {"server", "cache", "db", "h01", "h02", "h03", "h04", "h05"}
    assert sum(s["cpus"] for s in services.values()) == pytest.approx(4)
    assert sum(int(s["mem_limit"][:-1]) for s in services.values()) == 12 * 1024
    assert len(cfg["networks"]) == 2
    for net in cfg["networks"].values():
        assert net["internal"] and not net["enable_ipv6"]
        assert net["driver_opts"]["com.docker.network.bridge.gateway_mode_ipv4"] == "isolated"
    for name, service in services.items():
        assert not {"ports", "pid", "privileged", "devices", "env_file", "cap_add",
                    "build", "external_links", "network_mode", "extra_hosts"} & service.keys()
        assert service["cap_drop"] == ["ALL"] and service["read_only"] and service["user"] == USER
        assert service["logging"]["options"] == {"max-size": "8m", "max-file": "3"}
        assert service["mem_limit"] == service["memswap_limit"]
        assert all(m["type"] == "volume" for m in service["volumes"])
        assert all(k not in service.get("environment", {}) for k in
                   ("TESTING", "DATABASE_URL", "REDIS_URL", "STP_STATIC_DEVICE_SERIALS", "AGENT_SECRET"))
        if name == "server":
            assert set(service["networks"]) == {"business", "data"}
            assert service["environment"]["STP_ENABLE_INPROCESS_SAQ"] == "1"
        elif name in ("cache", "db"):
            assert set(service["networks"]) == {"data"}
            assert "@sha256:" in service["image"]
        else:
            assert set(service["networks"]) == {"business"}
            assert service["secrets"] == ["agent"]
            env = service["environment"]
            network.check_identity(env, {service["networks"]["business"]["ipv4_address"]})
            assert env["AGENT_INSTALL_DIR"] == "/state"
            assert env["STP_CONTROL_PLANE_STORAGE_ROOT"] == env["STP_NFS_ROOT"] != env["STP_AEE_NFS_ROOT"]
            assert {v["source"] for v in service["volumes"]} == {"logs", "control", name, "events-" + name}
    assert all(Path(v["driver_opts"]["device"]).is_relative_to(tmp_path) for v in cfg["volumes"].values())
    assert "docker.sock" not in json.dumps(cfg)


def test_actual_compose_parser_when_installed(tmp_path, spec):
    if not shutil.which("docker") or subprocess.run(
            ["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("requires Docker Compose V2 (no daemon needed)")
    lab.render(tmp_path, spec, PROJECT, IMAGE, USER)
    for stage, (n, _) in layout.STAGES.items():
        data = json.loads(lab.dc(tmp_path, PROJECT, stage, "config", "--format", "json"))
        assert data["name"] == PROJECT and len(data["services"]) == 3 + n
        assert set(data["networks"]) == {"business", "data"}
        assert all(not s.get("ports") for s in data["services"].values())


@pytest.mark.parametrize("change", ["duplicate_ip", "duplicate_id", "serial", "volume", "port", "secret"])
def test_edited_input_rejected_before_engine(tmp_path, spec, monkeypatch, change):
    monkeypatch.setattr(lab, "check_root", lambda p: None)
    user = f"{os.getuid()}:{os.getgid()}"
    (tmp_path / "private").mkdir()
    cfg = lab.render(tmp_path, spec, PROJECT, IMAGE, user)
    layout.write(tmp_path / "run.json", dict(root=str(tmp_path), spec=spec, project=PROJECT, user=user,
                                           image=IMAGE, private=lab.fingerprint(tmp_path / "private")))
    for volume in cfg["volumes"].values():
        Path(volume["driver_opts"]["device"]).mkdir(parents=True)
    lab.load(tmp_path, "5x10")
    path = tmp_path / "5x10.compose.json"
    host = cfg["services"]["h05"]
    old = cfg["services"]["h01"]
    if change in ("duplicate_ip", "duplicate_id", "serial"):
        key = {"duplicate_ip": "STP_AGENT_REPORT_IP", "duplicate_id": "HOST_ID", "serial": "P1_PROFILE"}[change]
        host["environment"][key] = old["environment"][key]
    elif change == "volume":
        host["volumes"] = old["volumes"]
    elif change == "port":
        host["ports"] = ["19000:8000"]
    else:
        (tmp_path / "private" / "agent").write_text("changed fixture")
    layout.write(path, cfg)
    with pytest.raises(ValueError):
        lab.load(tmp_path, "5x10")


def test_interface_and_routes_are_checked(manifest):
    row = manifest["hosts"][0]
    env = dict(HOST_ID=row["host_id"], STP_AGENT_REPORT_IP=row["ip"], P1_BUSINESS=manifest["business"],
               ADB_SERVER_SOCKET="tcp:127.0.0.1:5037")
    network.check_identity(env, {row["ip"]})
    for wrong in (set(), {manifest["hosts"][2]["ip"]}, {row["ip"], "192.0.2.5"}):
        with pytest.raises(ValueError):
            network.check_identity(env, wrong)
    with pytest.raises(ValueError):
        network.check_identity(dict(env, STP_STATIC_DEVICE_SERIALS="x"), {row["ip"]})
    cidr = manifest["business"]
    dst = socket.inet_aton(cidr.split("/")[0])[::-1].hex()
    network.routes_allowed([cidr], f"header\neth0 {dst} 0 0 0 0 0 00FFFFFF")
    with pytest.raises(ValueError):
        network.routes_allowed([cidr], "header\neth0 00000000 0 0 0 0 0 00000000")
    with pytest.raises(ValueError):
        engine.reject_overlap([cidr], ["default", row["ip"]])


def test_listener_bound_to_expected_process_only():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        network.check_listener(os.getpid(), port)
        with pytest.raises((OSError, ValueError)):
            network.check_listener(99999999, port)


def test_probes_refuse_unexpected_egress_or_peer(manifest, monkeypatch):
    calls = []
    responses = {}
    monkeypatch.setattr(network, "routes_allowed", lambda *args: None)

    def connect(_, dest):
        calls.append(dest)
        return responses.get(dest, errno.ENETUNREACH if dest[0] == "192.0.2.1" else errno.ECONNREFUSED)

    monkeypatch.setattr(socket.socket, "connect_ex", connect)
    peers = [manifest["hosts"][1]["ip"]]
    network.isolated_probes([manifest["business"]], peers)
    assert calls == [("192.0.2.1", p) for p in (5037, 4222, 9000, 19000)] + [(peers[0], 5037)]
    for address in list(calls):
        responses[address] = 0
        with pytest.raises(ValueError):
            network.isolated_probes([manifest["business"]], peers)
        responses.clear()
    with pytest.raises(ValueError, match="foreign peer"):
        network.isolated_probes([manifest["business"]], ["198.51.100.201"])


def test_declarations_and_effective_limits(tmp_path, manifest):
    service = layout.compose(tmp_path, manifest, IMAGE, USER)["services"]["h01"]
    size = 1280 << 20
    host = dict(NanoCpus=400000000, Memory=size, MemorySwap=size, PidsLimit=256,
                ReadonlyRootfs=True, Privileged=False, Devices=[], PortBindings={},
                PublishAllPorts=False, PidMode="", NetworkMode="business", CapDrop=["ALL"],
                LogConfig=dict(Type="json-file", Config=service["logging"]["options"]))
    engine.limits(service, host)
    for key, value in dict(NanoCpus=0, Memory=0, MemorySwap=-1, PidsLimit=0, Privileged=True,
                           CapDrop=[], Devices=["usb"], NetworkMode="host", PortBindings={"5037": "5037"},
                           PublishAllPorts=True, PidMode="host", ReadonlyRootfs=False,
                           LogConfig=dict(Type="none")).items():
        with pytest.raises(ValueError):
            engine.limits(service, {**host, key: value})
    engine.check_cgroup(service, f"40000 100000\n{size}\n0\n256")
    for missing in ("max 100000", "100000 100000"):
        with pytest.raises(ValueError):
            engine.check_cgroup(service, f"{missing}\n{size}\n0\n256")


def test_admission_rejects_stale_or_wrong_assignment(spec):
    expected = layout.inventory(spec, PROJECT, "1x1")
    row = expected["hosts"][0]
    devices = row["devices"]
    owners = {"H01": dict(since=90, instance="i", status=dict(instance="i", host="H01", devices=devices))}
    observed = dict(
        hosts=[dict(id=row["host_id"], ip=row["ip"], address=row["ip"], status="ONLINE",
                    heartbeat="1970-01-01 00:01:40+00:00", process="p")],
        devices=[dict(serial=devices[0]["serial"], model="STP_MTK", product="stp_mt6789",
                      host=row["host_id"], state="device")])
    engine.reconcile(expected, observed, owners, 101)
    with pytest.raises(ValueError, match="heartbeat"):
        engine.reconcile(expected, observed, owners, 221)
    for kind, field in (("devices", "host"), ("devices", "product"), ("devices", "state"),
                        ("hosts", "address"), ("hosts", "process")):
        actual = copy.deepcopy(observed)
        actual[kind][0][field] = ""
        with pytest.raises(ValueError):
            engine.reconcile(expected, actual, owners, 101)
    owners["H01"]["status"]["instance"] = "replaced"
    with pytest.raises(ValueError, match="virtual device"):
        engine.reconcile(expected, observed, owners, 101)


def test_project_label_alone_is_insufficient(tmp_path, manifest):
    cfg = layout.compose(tmp_path, manifest, IMAGE, USER)
    name = cfg["services"]["h01"]["container_name"]
    labels = {engine.COMPOSE: PROJECT, "com.docker.compose.service": "h01"}

    def docker(kind, operation, *args):
        if kind != "container":
            return ""
        if operation == "ls":
            return name
        return json.dumps(labels if "Labels" in args[1] else "own-id")

    with pytest.raises(ValueError, match="foreign owner"):
        engine.owned(docker, cfg)
    labels[layout.LABEL] = PROJECT
    assert engine.owned(docker, cfg)["container"] == {"h01": "own-id"}
    labels["com.docker.compose.service"] = "server"
    with pytest.raises(ValueError, match="foreign service"):
        engine.owned(docker, cfg)


def test_cleanup_denies_mismatched_owner_and_unlimited_storage(tmp_path, monkeypatch, manifest):
    cfg = layout.compose(tmp_path, manifest, IMAGE, USER)
    args = SimpleNamespace(root=tmp_path, action="clean", project="v2")
    monkeypatch.setattr(engine, "owned", lambda *_: {"container": {"h01": "own-id"}})
    cmds = []
    run = dict(project=PROJECT)
    with pytest.raises(ValueError, match="wrong project"):
        engine.operate(args, run, manifest, cfg, cmds.append, None)
    args.project = PROJECT
    with pytest.raises(ValueError, match="dedicated"):
        engine.operate(args, run, manifest, cfg, cmds.append, None)
    assert not cmds


def test_cleanup_retains_evidence_and_does_not_touch_siblings(tmp_path):
    root = tmp_path / "run"
    for key in ("evidence", "state/logs", "state/control", "state/h01", "private"):
        (root / key).mkdir(parents=True)
        (root / key / "marker").touch()
    sibling = tmp_path / "v2"
    sibling.touch()
    members = dict(container={"h01": "agent-id", "server": "api-id", "cache": "cache-id", "db": "db-id"},
                   network={"business": "bridge-id"}, volume={"h01": "volume-id"})
    calls = []

    def docker(*args):
        calls.append(args)

    engine.stop_owned(docker, members["container"])
    engine.cleanup(root, docker, members)
    assert [args[4:] for args in calls[:3]] == [("agent-id",), ("api-id",), ("cache-id", "db-id")]
    assert {x[-1] for x in calls[3:]} == {v for group in members.values() for v in group.values()}
    assert all(x[1] == "rm" and len(x) == 3 for x in calls[3:])
    assert sibling.exists()
    for sub in ("", "control", "logs"):
        assert (root / "evidence" / sub / "marker").exists()
    assert (root / "closed.json").exists() and not (root / "state").exists() and not (root / "private").exists()


def test_cleanup_rejects_unowned_directory_and_evidence_collision(tmp_path, manifest):
    cfg = layout.compose(tmp_path, manifest, IMAGE, USER)
    (tmp_path / "state/v2").mkdir(parents=True)
    with pytest.raises(ValueError, match="foreign"):
        engine.cleanup_inputs(tmp_path, {"project": PROJECT}, cfg)
    (tmp_path / "state/logs").mkdir()
    (tmp_path / "evidence/logs").mkdir(parents=True)
    calls = []
    with pytest.raises(ValueError, match="replace"):
        engine.cleanup(tmp_path, calls.append, {})
    assert not calls and (tmp_path / "state/v2").is_dir()


def test_expansion_never_removes_h01(tmp_path, manifest, monkeypatch):
    cfg = layout.compose(tmp_path, manifest, IMAGE, USER)
    run = dict(project=PROJECT)
    args = SimpleNamespace(root=tmp_path, action="start", rehearsal_ip="192.0.2.201", control_ip="192.0.2.200")
    (tmp_path / "evidence").mkdir()
    layout.write(tmp_path / "evidence/images.json", {s["image"]: "pinned" for s in cfg["services"].values()})
    layout.write(tmp_path / "stage.json", "1x10")
    monkeypatch.setattr(engine, "ip", lambda *_: [{"addr_info": [{"local": args.rehearsal_ip}]}])
    monkeypatch.setattr(engine, "owned", lambda *_: {"network": {}, "container": {"h01": "keep-me"}})
    monkeypatch.setattr(engine, "verify_storage", lambda *_: {"free": 2 << 30})
    monkeypatch.setattr(engine, "preflight", lambda *_: None)
    monkeypatch.setattr(engine, "validate_resources", lambda *a, **k: None)
    monkeypatch.setattr(engine, "check", lambda *_: {"permit": True})
    calls = []

    def docker(*cmd):
        assert cmd[:2] == ("image", "inspect")
        return json.dumps("pinned")

    assert engine.operate(args, run, manifest, cfg, docker, lambda *args: calls.append(args))["permit"]
    assert [cmd[3] for cmd in calls] == ["create", "up"]
    assert all("--no-recreate" in cmd and "--no-build" in cmd for cmd in calls)


def _stage_fixture(spec, stage="1x1"):
    expected = layout.inventory(spec, PROJECT, stage)
    members = dict(container=dict(server="srv-id", **{row["service"]: row["service"] + "-id" for row in expected["hosts"]}))
    owners = {}
    hosts_obs = []
    devices_obs = []
    for i, row in enumerate(expected["hosts"], 1):
        owners[row["name"]] = dict(
            since=90,
            instance=f"inst-{i}",
            status=dict(instance=f"inst-{i}", host=row["name"], devices=row["devices"]),
        )
        hosts_obs.append(dict(
            id=row["host_id"], ip=row["ip"], address=row["ip"], status="ONLINE",
            heartbeat="1970-01-01 00:01:40+00:00", process=f"p{i}",
        ))
        for dev in row["devices"]:
            product = {"MTK": "stp_mt6789", "UNISOC": "stp_ums9230"}[dev["platform"]]
            devices_obs.append(dict(
                serial=dev["serial"], model="STP_" + dev["platform"], product=product,
                host=row["host_id"], state="device",
            ))
    return expected, members, owners, dict(hosts=hosts_obs, devices=devices_obs)


def _check_fixture(spec):
    expected, members, owners, converged = _stage_fixture(spec, "1x1")
    return expected, members, owners["H01"], converged


def test_start_waits_for_initial_host_and_device_heartbeats(spec):
    expected, members, owner, converged = _check_fixture(spec)
    row = expected["hosts"][0]
    stale_pre_start = dict(
        hosts=[dict(id=row["host_id"], ip=row["ip"], address=row["ip"], status="ONLINE",
                    heartbeat="1970-01-01 00:01:20+00:00", process="old")],
        devices=[],
    )
    host_only = dict(hosts=converged["hosts"], devices=[])
    sequence = iter([dict(hosts=[], devices=[]), stale_pre_start, host_only, converged])
    clock, sleeps = [0.0], []

    def docker(*cmd):
        if "probe" in cmd:
            return ""
        if "lab.host" in cmd:
            return json.dumps(owner)
        if "inventory" in cmd:
            return json.dumps(next(sequence))
        raise AssertionError(cmd)

    def sleep(dt):
        sleeps.append(dt)
        clock[0] += dt

    result = engine.check(
        docker, expected, members, engine.START_WAIT_TIMEOUT,
        poll_s=2, now=lambda: 101, monotonic=lambda: clock[0], sleep=sleep,
    )
    assert result["permit"] is True
    assert sleeps == [2, 2, 2]


def test_start_waits_for_5x10_expansion_partial_hosts_then_converges(spec):
    expected, members, owners, converged = _stage_fixture(spec, "5x10")
    h01_only = dict(hosts=converged["hosts"][:1], devices=converged["devices"][:10])
    partial_devices = dict(hosts=converged["hosts"], devices=converged["devices"][:30])
    sequence = iter([h01_only, partial_devices, converged])
    cid_to_host = {row["service"] + "-id": row["name"] for row in expected["hosts"]}
    clock, sleeps = [0.0], []

    def docker(*cmd):
        if "probe" in cmd:
            return ""
        if "lab.host" in cmd:
            return json.dumps(owners[cid_to_host[cmd[1]]])
        if "inventory" in cmd:
            return json.dumps(next(sequence))
        raise AssertionError(cmd)

    def sleep(dt):
        sleeps.append(dt)
        clock[0] += dt

    result = engine.check(
        docker, expected, members, engine.START_WAIT_TIMEOUT,
        poll_s=2, now=lambda: 101, monotonic=lambda: clock[0], sleep=sleep,
    )
    assert result["permit"] is True
    assert sleeps == [2, 2]


def test_start_wait_timeout_fails_closed(spec):
    expected, members, owner, _ = _check_fixture(spec)
    clock, sleeps = [0.0], []

    def docker(*cmd):
        if "probe" in cmd:
            return ""
        if "lab.host" in cmd:
            return json.dumps(owner)
        return json.dumps(dict(hosts=[], devices=[]))

    def sleep(dt):
        sleeps.append(dt)
        clock[0] += dt

    with pytest.raises(ValueError, match="host inventory mismatch"):
        engine.check(
            docker, expected, members, 5, poll_s=2,
            now=lambda: 101, monotonic=lambda: clock[0], sleep=sleep,
        )
    assert sleeps == [2, 2, 1]


@pytest.mark.parametrize(
    "fault",
    ["probe", "foreign_host", "wrong_ip", "wrong_host_ip", "retired_host", "foreign_device",
     "offline_foreign_device", "wrong_device_host", "wrong_device_model", "wrong_device_product",
     "virtual_device", "stale_after_start", "clock_ahead"],
)
def test_start_wait_never_retries_non_transient_errors(spec, fault):
    expected, members, owner, converged = _check_fixture(spec)
    observed = copy.deepcopy(converged)
    owner = copy.deepcopy(owner)
    now_value = 101
    if fault == "foreign_host":
        observed["hosts"].append(dict(observed["hosts"][0], id="foreign-host"))
    elif fault == "wrong_ip":
        observed["hosts"][0]["address"] = "192.0.2.99"
    elif fault == "wrong_host_ip":
        observed["hosts"][0]["ip"] = "192.0.2.99"
    elif fault == "retired_host":
        observed["hosts"][0]["status"] = "RETIRED"
    elif fault == "foreign_device":
        observed["devices"].append(dict(observed["devices"][0], serial="FOREIGN01"))
    elif fault == "offline_foreign_device":
        observed["devices"].append(dict(observed["devices"][0], serial="FOREIGN01", state="offline"))
    elif fault == "wrong_device_host":
        observed["devices"][0]["host"] = "other-host"
    elif fault == "wrong_device_model":
        observed["devices"][0]["model"] = "OTHER_MODEL"
    elif fault == "wrong_device_product":
        observed["devices"][0]["product"] = "other_product"
    elif fault == "virtual_device":
        owner["status"]["devices"] = []
    elif fault == "stale_after_start":
        now_value = 250
    elif fault == "clock_ahead":
        now_value = 95
    clock, sleeps = [0.0], []

    def docker(*cmd):
        if "probe" in cmd:
            if fault == "probe":
                raise subprocess.CalledProcessError(1, cmd)
            return ""
        if "lab.host" in cmd:
            return json.dumps(owner)
        return json.dumps(observed)

    def sleep(dt):
        sleeps.append(dt)
        clock[0] += dt

    exc_type = subprocess.CalledProcessError if fault == "probe" else ValueError
    with pytest.raises(exc_type):
        engine.check(
            docker, expected, members, 5,
            poll_s=2, now=lambda: now_value, monotonic=lambda: clock[0], sleep=sleep,
        )
    assert sleeps == []


@pytest.mark.parametrize(
    ("stage", "fault"),
    [
        ("5x10", "partial_hosts_foreign_device"),
        ("5x10", "partial_hosts_offline_foreign_device"),
        ("5x10", "partial_hosts_misbound_device_host"),
        ("5x10", "partial_hosts_misbound_device_product"),
        ("5x10", "partial_hosts_h01_stale_after_start"),
        ("5x10", "partial_hosts_h01_clock_ahead"),
        ("5x10", "partial_hosts_transient_foreign_device"),
        ("1x10", "old_beat_foreign_device"),
        ("1x10", "old_beat_misbound_device"),
        ("1x10", "partial_devices_one_misbound"),
        ("1x10", "partial_devices_offline_foreign"),
    ],
)
def test_partial_expansion_and_old_beat_fail_closed_without_retry(spec, stage, fault):
    expected, members, owners, converged = _stage_fixture(spec, stage)
    cid_to_host = {row["service"] + "-id": row["name"] for row in expected["hosts"]}
    now_value = 101
    if stage == "5x10":
        first_obs = dict(
            hosts=copy.deepcopy(converged["hosts"][:1]),
            devices=copy.deepcopy(converged["devices"][:10]),
        )
    else:
        first_obs = dict(
            hosts=copy.deepcopy(converged["hosts"]),
            devices=copy.deepcopy(converged["devices"][:1]),
        )
    if fault == "partial_hosts_foreign_device":
        first_obs["devices"].append(dict(first_obs["devices"][0], serial="FOREIGN01"))
    elif fault == "partial_hosts_offline_foreign_device":
        first_obs["devices"].append(dict(first_obs["devices"][0], serial="FOREIGN01", state="offline"))
    elif fault == "partial_hosts_misbound_device_host":
        first_obs["devices"][0]["host"] = "other-host"
    elif fault == "partial_hosts_misbound_device_product":
        first_obs["devices"][0]["product"] = "other_product"
    elif fault == "partial_hosts_h01_stale_after_start":
        now_value = 250
    elif fault == "partial_hosts_h01_clock_ahead":
        now_value = 95
    elif fault == "partial_hosts_transient_foreign_device":
        first_obs["devices"].append(dict(first_obs["devices"][0], serial="FOREIGN01"))
    elif fault == "old_beat_foreign_device":
        first_obs["hosts"][0]["heartbeat"] = "1970-01-01 00:01:20+00:00"
        first_obs["devices"].append(dict(first_obs["devices"][0], serial="FOREIGN01"))
    elif fault == "old_beat_misbound_device":
        first_obs["hosts"][0]["heartbeat"] = "1970-01-01 00:01:20+00:00"
        first_obs["devices"][0]["host"] = "other-host"
    elif fault == "partial_devices_one_misbound":
        first_obs["devices"][0]["host"] = "other-host"
    elif fault == "partial_devices_offline_foreign":
        first_obs["devices"].append(dict(first_obs["devices"][0], serial="FOREIGN01", state="offline"))

    # If a transient foreign device were erroneously retried, the 2nd poll would converge clean.
    polls = iter([first_obs, converged])
    clock, sleeps = [0.0], []

    def docker(*cmd):
        if "probe" in cmd:
            return ""
        if "lab.host" in cmd:
            return json.dumps(owners[cid_to_host[cmd[1]]])
        return json.dumps(next(polls, first_obs))

    def sleep(dt):
        sleeps.append(dt)
        clock[0] += dt

    with pytest.raises(ValueError):
        engine.check(
            docker, expected, members, 5,
            poll_s=2, now=lambda: now_value, monotonic=lambda: clock[0], sleep=sleep,
        )
    assert sleeps == []


def test_standalone_check_never_retries_and_operate_scopes_wait(tmp_path, spec, monkeypatch):
    expected, members, owner, _ = _check_fixture(spec)
    sleeps = []

    def docker(*cmd):
        if "probe" in cmd:
            return ""
        if "lab.host" in cmd:
            return json.dumps(owner)
        return json.dumps(dict(hosts=[], devices=[]))

    with pytest.raises(ValueError, match="host inventory mismatch"):
        engine.check(
            docker, expected, members, 0, poll_s=2,
            now=lambda: 101, monotonic=lambda: 0.0, sleep=sleeps.append,
        )
    assert sleeps == []

    cfg = layout.compose(tmp_path, expected, IMAGE, USER)
    (tmp_path / "evidence").mkdir()
    layout.write(tmp_path / "evidence/images.json", {s["image"]: "pinned" for s in cfg["services"].values()})
    monkeypatch.setattr(engine, "ip", lambda *_: [{"addr_info": [{"local": "192.0.2.201"}]}])
    monkeypatch.setattr(engine, "owned", lambda *_: {"network": {}, "container": {"h01": "h01-id"}})
    monkeypatch.setattr(engine, "verify_storage", lambda *_: {"free": 2 << 30})
    monkeypatch.setattr(engine, "preflight", lambda *_: None)
    monkeypatch.setattr(engine, "validate_resources", lambda *a, **k: None)
    seen_waits = []
    monkeypatch.setattr(
        engine, "check", lambda _d, _m, _mem, wait_s=0: (seen_waits.append(wait_s) or {"permit": True})
    )
    run = dict(project=PROJECT)
    start_args = SimpleNamespace(
        root=tmp_path, action="start", rehearsal_ip="192.0.2.201", control_ip="192.0.2.200"
    )
    check_args = SimpleNamespace(root=tmp_path, action="check")
    engine.operate(start_args, run, expected, cfg, lambda *_: json.dumps("pinned"), lambda *_: "")
    engine.operate(check_args, run, expected, cfg, lambda *_: json.dumps("pinned"), lambda *_: "")
    assert seen_waits == [engine.START_WAIT_TIMEOUT, 0]
