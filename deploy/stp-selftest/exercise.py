"""Private half of proof.py. The actual host network is neither visible nor probed."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import requests

from lab import host

from .engine import reconcile
from .layout import API, STAGES, compose, emit, profile, require, write

PG = "/usr/lib/postgresql/17/bin/"
PY = sys.executable
SERVER = [PY, "-m", "lab.server"]


def start(stack, cmd, **kwargs):
    proc = subprocess.Popen(cmd, **kwargs)
    stack.callback(host.stop, proc)
    return proc


def service(stack, env):
    proc = start(stack, [*SERVER, "start"], env=env, stdout=sys.stderr)
    for _ in range(120):
        require(proc.poll() is None, "backend exited")
        try:
            if requests.get(API + "/health", timeout=3).status_code == 200:
                break
        except requests.ConnectionError:
            pass
        time.sleep(0.5)
    else:
        raise TimeoutError("backend readiness")
    login = requests.post(API + "/api/v1/auth/token", headers={"Origin": API}, timeout=6,
                          data=dict(username="p1-runner", password=Path("/run/secrets/admin").read_text()))
    require(login.ok and login.json().get("access_token"), "runner login failed")
    return proc


def agent(stack, row, env, port):
    folder = Path("/state") if row["name"] == "H01" else Path("/state") / row["name"]
    for leaf in ("hdd", "ssd"):
        (folder / leaf).mkdir(parents=True, exist_ok=True)
    runtime = dict(os.environ, **env)
    runtime.update(AGENT_SECRET=Path("/run/secrets/agent").read_text(), HOME=str(folder),
                   AGENT_INSTALL_DIR=str(folder), AIMONKEY_RESOURCE_DIR=str(folder / "aimonkey"),
                   STP_AEE_LOCAL_ROOT=str(folder / "hdd"), STP_AEE_SSD_FALLBACK_ROOT=str(folder / "ssd"),
                   ANDROID_ADB_SERVER_PORT=str(port), ADB_SERVER_SOCKET=f"tcp:127.0.0.1:{port}",
                   PYTHONPATH="/extras:/opt/stp/backend:/opt/stp")
    since = time.time()
    proc = start(stack, [PY, "-m", "agent.main"], env=runtime, cwd=folder, stdout=sys.stderr)
    return proc, since


def launch(stack, row, sample, stage, port):
    name = row["name"]
    cfg = Path("/tmp") / f"{name}.json"
    write(cfg, json.loads(sample["P1_PROFILE"]))
    folder = Path("/evidence") / (stage + name)
    args = ["--port", str(port), "--run-dir", folder, "--profile", cfg]
    adb = start(stack, [*host.ADB, "serve", *args], stdout=subprocess.PIPE)
    instance = host.hello(adb)["instance"]
    if port == 5037:
        host.check_listener(adb.pid)
    guard = start(stack, [*host.ADB, "guard", *args, "--instance", instance], stdout=subprocess.PIPE)
    require(host.hello(guard)["permit"], "startup denied")
    proc, since = agent(stack, row, sample, port)
    return dict(agent=proc, guard=guard, server=adb, since=since, instance=instance, directory=folder, port=port)


def snapshot(manifest, env, nodes, previous=None):
    end = time.monotonic() + 65
    while True:
        owners = {}
        for row in manifest["hosts"]:
            node = nodes[row["name"]]
            require(all(proc.poll() is None for proc in node.values() if isinstance(proc, subprocess.Popen)),
                    "child exited")
            status = asyncio.run(host.verify(node["port"], node["directory"], node["instance"], profile(row)))
            owners[row["name"]] = dict(instance=node["instance"], since=node["since"], status=status)
        records = json.loads(subprocess.check_output([*SERVER, "inventory"], env=env, timeout=8))
        try:
            reconcile(manifest, records, owners, time.time())
            if previous:
                require(all(h["heartbeat"] > previous[h["id"]] for h in records["hosts"]), "waiting for heartbeat")
            break
        except ValueError:
            if time.monotonic() >= end:
                raise
            time.sleep(1)
    evidence = dict(stage=manifest["stage"], owners=owners, **records)
    emit(evidence)
    return evidence


def supervised(stack, manifest, env, sample):
    # This namespace has loopback only. Exercise the actual supervisor after the NIC check,
    # whose positive and negative cases are covered independently by the interface tests.
    proc = start(stack, [PY, "-c", "from lab.host import start; start()"],
                 env=dict(os.environ, **sample), stdout=subprocess.PIPE)

    def next_owner():
        state = host.hello(proc)
        require(state["event"] == "started" and state["supervisor"] == proc.pid, "supervisor did not start")
        host.validate(state)
        return dict(state, directory=Path(state["directory"]), port=5037, child=proc)

    first = next_owner()
    original = snapshot(manifest, env, {"H01": first})
    proc.send_signal(signal.SIGUSR1)
    second = next_owner()
    require(first["agent"] != second["agent"] and first["instance"] == second["instance"], "Agent restart")
    again = snapshot(manifest, env, {"H01": second})
    require(original["owners"]["H01"]["status"] == again["owners"]["H01"]["status"], "device reset")
    proc.send_signal(signal.SIGUSR2)
    third = next_owner()
    require(second["agent"] == third["agent"] and second["instance"] != third["instance"], "ADB restart")
    host.stop(proc)
    require(proc.returncode == 0 and host.hello(proc)["permit"] is False, "unclean exit")


def run(stack):
    for cmd in (["initdb", "-D", "/tmp/pg", "-U", "stp", "--pwfile=/run/secrets/db",
                 "--auth-host=scram-sha-256", "--auth-local=trust", "--locale=C", "--encoding=UTF8"],
                ["pg_ctl", "-D", "/tmp/pg", "-l", "/tmp/pg.log", "-o", "-k /tmp -h 127.0.0.1 -F", "-w", "start"],
                ["createdb", "-h", "/tmp", "-U", "stp", "stp_p1"]):
        subprocess.run([PG + cmd[0], *cmd[1:]], stdout=sys.stderr, check=True, timeout=30)
    start(stack, ["redis-server", "/run/secrets/cache.conf", "--dir", "/tmp"], stdout=sys.stderr)
    nodes = {}
    for stage in STAGES:
        manifest = json.loads(Path(f"/input/{stage}.json").read_text())
        services = compose(Path("/tmp"), manifest, "test", "1000:1000")["services"]
        if stage == "1x1":
            env = dict(os.environ, **services["server"]["environment"])
            host.stop(service(stack, env))
            service(stack, env)
            supervised(stack, manifest, env, services["h01"]["environment"])
            continue
        for index, row in enumerate(manifest["hosts"]):
            if row["name"] not in nodes:
                sample = services[row["service"]]["environment"]
                nodes[row["name"]] = launch(stack, row, sample, stage, 5037 + index)
        current = snapshot(manifest, env, nodes)
        if stage == "1x10":
            h01 = current["owners"]["H01"]
        if stage == "5x10":
            require(current["owners"]["H01"] == h01, "H01 was replaced on expansion")
    for _ in range(2):
        current = snapshot(manifest, env, nodes, {h["id"]: h["heartbeat"] for h in current["hosts"]})
    row = manifest["hosts"][2]
    node = nodes["H03"]
    host.stop(node["agent"])
    node["agent"], node["since"] = agent(stack, row, services["h03"]["environment"], node["port"])
    after = snapshot(manifest, env, nodes)
    before = {h["id"]: h["process"] for h in current["hosts"]}
    require([h["id"] for h in after["hosts"] if h["process"] != before[h["id"]]] == [row["host_id"]],
            "unexpected Agent replacement")
    for name in nodes:
        require(current["owners"][name]["status"] == after["owners"][name]["status"], "device state changed")
    emit(dict(passed=True, hosts=len(nodes), devices=len(after["devices"]), restarted="H03"))


if __name__ == "__main__":
    require(len(sys.argv) == 3 and Path.cwd() == Path("/project") and not Path("/dev/bus/usb").exists()
            and os.readlink("/proc/self/ns/net") != sys.argv[1] and os.readlink("/proc/self/ns/pid") != sys.argv[2],
            "only run through the isolated proof entry point")
    with ExitStack() as resources:
        run(resources)
