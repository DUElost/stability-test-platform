"""Private half of the Linux compatibility test. Invoke via .compat only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from backend.agent import device_discovery
from backend.agent.startup_guards import ensure_adb_server_on_startup

from .__main__ import query, request, verify
from .state import load_profile

INPUT = Path("/input")
OUT = Path("/evidence")
CLI = [sys.executable, "-m", "tools.stp_selftest"]


def step(serial, name, params, *, success=True):
    package = json.loads((INPUT / "packages.json").read_text())[name]
    env = dict(os.environ, STP_DEVICE_SERIAL=serial, STP_ADB_PATH="adb",
               STP_AEE_NFS_ROOT=str(OUT), STP_JOB_ID="101", STP_STEP_PARAMS=json.dumps(params))
    run = subprocess.run([sys.executable, INPUT / name / package["script"]], env=env,
                         capture_output=True, text=True, timeout=25)
    if not run.stdout:
        raise AssertionError(f"{name}: {run.stderr[-500:]}")
    output = json.loads(run.stdout)
    with (OUT / "steps.jsonl").open("a") as evidence:
        print(json.dumps(dict(name=name, serial=serial, params=params, rc=run.returncode,
                              output=output)), file=evidence)
    if success is None:
        success = not output.get("patrol_fail", False)
    assert output["success"] is success and run.returncode == int(not success), (name, output)
    return output


def returns(serial):
    # Probe-only clear/not_installed is deliberately not a successful disarm.
    for family, reading in (("gpu_disarm", "clear"), ("powercycle_disarm", "not_installed")):
        probe = step(serial, family, {"mode": "probe"}, success=False)
        assert probe["readback"] == reading, probe
        action = step(serial, family, {"mode": "disarm"})
        assert action["disarm_result"] == "executed_unverified", action
    assert step(serial, "teardown_network", {"mode": "probe"})["readback"] == "clear"


def initialize(serial, platform):
    returns(serial)
    for item in json.loads((INPUT / "steps.json").read_text()):
        name = item["step_id"]
        if name == "powercycle_adb_setup":
            break
        output = step(serial, name, item["params"])
        if name == "unisoc_sysdump_config":
            assert output["skipped"] == (platform == "MTK")
        if name == "log_prepare":
            assert not output.get("skipped") and output["metrics"]["detected_platform"] == platform.lower()


def powercycle(serial, directory, instance, ignored):
    initialize(serial, "MTK")
    if ignored:
        asyncio.run(request(directory, instance, "ignore-reboot", serial))
    params = dict(test_times=3, wait_seconds=1, reboot_confirm_timeout_seconds=5,
                  reboot_retry_attempts=1, inline_wait_max_seconds=2)
    step(serial, "powercycle_adb_setup", params)
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        # patrol_fail is signalled in JSON and exit 1 on a rejected cycle.
        output = step(serial, "powercycle_adb_patrol", params, success=None)
        if output.get("patrol_fail") or output.get("patrol_complete"):
            break
        time.sleep(0.2)
    else:
        raise AssertionError("patrol did not terminate")
    assert bool(output.get("patrol_fail")) == ignored
    result = step(serial, "powercycle_adb_finish", {})
    detail = json.loads(Path(result["detail_uri"]).read_text())
    metrics = detail["metrics"]
    events = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    own = [e for e in events if e["serial"] == serial and e["instance"] == instance]
    accepted = [e for e in own if e["event"] == "reboot_accepted"]
    actual = [e for e in own if e["event"] == "rebooted"]
    ready = [e for e in own if e["event"] == "ready" and e["ready"]]
    assert len(accepted) == (2 if ignored else 3)
    assert metrics["cycles_done"] == len(ready) == len(actual) == (0 if ignored else 3)
    if ignored:
        assert metrics["final_status"] == "FAIL"
        assert detail["entries"][0]["reason"] == "reboot_not_effective"
        assert len({e["boot_id"] for e in own}) == 1
        asyncio.run(request(directory, instance, "allow-reboot", serial))
    else:
        assert metrics["final_status"] == "PASS"
        assert all(e["boot_id"] != e["old_boot_id"] for e in actual)
        ids = [e["boot_id"] for e in actual]
        assert len(set(ids)) == 3
        assert ids == [e["boot_id"] for e in ready] == [e["boot_id"] for e in detail["entries"]]
    print(serial, metrics["final_status"], "accepted", len(accepted), "ready", len(ready))
    returns(serial)


def cli_transfer(serial, directory, instance):
    channels = subprocess.run(["adb", "-s", serial, "shell", "echo out; echo err >&2; exit 7"],
                              capture_output=True, timeout=5)
    assert (channels.returncode, channels.stdout, channels.stderr) == (7, b"out\n", b"err\n")
    path, dest = Path("/tmp/cli.bin"), Path("/tmp/received.bin")
    path.write_bytes(bytes(range(256)) * 1024)
    remote = "/data/local/tmp/cli.bin"
    for op, src, dst in (("push", path, remote), ("pull", remote, dest)):
        asyncio.run(request(directory, instance, f"interrupt-{op}", serial))
        for expect_ok in (False, True):
            proc = subprocess.run(["adb", "-s", serial, op, src, dst], capture_output=True, timeout=10)
            assert (proc.returncode == 0) == expect_ok, (op, proc)
    assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(dest.read_bytes()).digest()


def exercise(count):
    profile = load_profile(Path(__file__).with_name("profile.json"))
    profile["devices"] = profile["devices"][:count]
    directory = OUT / str(count)
    config = OUT / f"profile-{count}.json"
    config.write_text(json.dumps(profile, indent=2))
    common = ["--profile", config, "--run-dir", directory]
    with subprocess.Popen([*CLI, "serve", *common], stdout=subprocess.PIPE) as server:
        try:
            start = json.loads(server.stdout.readline())
            instance = start["instance"]
            assert start["pid"] == server.pid
            args = [*common, "--instance", instance]
            subprocess.run([*CLI, "check", *args], check=True, stdout=subprocess.DEVNULL, timeout=6)
            assert ensure_adb_server_on_startup("adb")
            subprocess.run(["adb", "start-server"], check=True, timeout=5)
            asyncio.run(verify(5037, directory, instance, profile))
            specs = profile["devices"]
            visible = device_discovery.discover_devices()
            assert [d["serial"] for d in visible] == [d["serial"] for d in specs]
            for spec in specs:
                serial = spec["serial"]
                info = device_discovery.collect_device_info("adb", serial)
                assert info["adb_connected"] and info["platform"] == spec["platform"]
                assert info["battery_level"] == 87 and info["usb_current_max_ma"] == 1500
                assert device_discovery.collect_device_disk("adb", serial)["disk_total"] > 0
            env = dict(os.environ, STP_U2_INSTANCE=instance, STP_U2_COUNT=str(count),
                       STP_U2_CONTROL=str(directory / "control.sock"))
            with (directory / "go.log").open("w") as log:
                subprocess.run(["/input/interop", "-test.run=^TestVirtualADBInterop$", "-test.v"],
                               check=True, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=40)
            go_log = (directory / "go.log").read_text()
            print(go_log)
            assert "--- PASS: TestVirtualADBInterop " in go_log
            if count == 1:
                cli_transfer(specs[0]["serial"], directory, instance)
                powercycle(specs[0]["serial"], directory, instance, False)
            else:
                initialize(specs[1]["serial"], "UNISOC")
                powercycle(specs[6]["serial"], directory, instance, True)
                extra = subprocess.run([*CLI, "check", "--profile", OUT / "profile-1.json",
                                        "--run-dir", directory, "--instance", instance],
                                       capture_output=True, timeout=6)
                assert extra.returncode == 2 and not json.loads(extra.stdout)["permit"]
            asyncio.run(verify(5037, directory, instance, profile))
            with subprocess.Popen([*CLI, "guard", *args], stdout=subprocess.PIPE) as guard:
                assert json.loads(guard.stdout.readline())["permit"]
                server.terminate()
                assert guard.wait(timeout=6) == 2
                assert not json.loads(guard.stdout.readline())["permit"]
        finally:
            if server.poll() is None:
                server.terminate()
    if count == 10:
        # Only here, in this private PID/net namespace with a synthetic /dev.
        server_env = dict(os.environ, ADB_SERVER_SOCKET="tcp:5037")
        with subprocess.Popen(["adb", "server", "nodaemon"], env=server_env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as ordinary:
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        if asyncio.run(query(5037, "host:version")) == "0029":
                            break
                    except ConnectionError:
                        time.sleep(0.03)
                else:
                    raise AssertionError("ordinary adb never bound the private test port")
                result = subprocess.run([*CLI, "check", *args], capture_output=True, timeout=6)
                assert result.returncode == 2 and not json.loads(result.stdout)["permit"]
            finally:
                ordinary.terminate()


if __name__ == "__main__":
    if (not __debug__ or Path.cwd() != Path("/project") or len(sys.argv) != 3
            or os.readlink("/proc/self/ns/pid") == sys.argv[1]
            or os.readlink("/proc/self/ns/net") == sys.argv[2] or Path("/dev/bus/usb").exists()):
        raise SystemExit("use the isolated compatibility runner")
    exercise(1)
    exercise(10)
    print("U2 compatibility passed")
