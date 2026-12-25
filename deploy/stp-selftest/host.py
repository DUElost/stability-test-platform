"""One container, one private ADB server, one real Python Agent."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from tools.stp_selftest.__main__ import verify
from tools.stp_selftest.state import load_profile

from .layout import emit, require, write
from .network import check_identity, check_listener, interfaces, isolated_probes, routes_allowed

STATE = Path("/tmp/owner.json")
PROFILE = Path("/tmp/profile.json")
ADB = [sys.executable, "-m", "tools.stp_selftest"]


def validate(owner):
    check_listener(owner["server"])
    result = asyncio.run(verify(5037, Path(owner["directory"]), owner["instance"], load_profile(PROFILE)))
    for key in ("guard", "agent", "supervisor"):
        os.kill(owner[key], 0)
    return result


def hello(child):
    line = child.stdout.readline()
    require(line, "child exited without startup record")
    return json.loads(line)


def stop(child):
    if child and child.poll() is None:
        child.terminate()
        try:
            child.wait(25)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def start():
    require("Version 34.0.5-debian" in subprocess.check_output(
        ["/usr/bin/adb", "version"], text=True).splitlines(), "wrong adb binary")
    for mount in ("/state", "/evidence", "/shared/control", "/shared/logs"):
        require(os.path.ismount(mount) and os.access(mount, os.W_OK), "missing test volume")
    for name in ("hdd", "ssd"):
        (Path("/state") / name).mkdir(exist_ok=True)
    write(PROFILE, json.loads(os.environ["P1_PROFILE"]))
    load_profile(PROFILE)
    pending = []
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGUSR1, signal.SIGUSR2):
        signal.signal(sig, lambda signum, _: pending.append(signum))
    server = guard = agent = None
    owner = dict(supervisor=os.getpid())
    try:
        action = None
        while action not in (signal.SIGTERM, signal.SIGINT):
            STATE.unlink(missing_ok=True)
            if action in (None, signal.SIGUSR2):
                # Idle maintenance only. Prevent a client from spawning adb during the handoff.
                if agent:
                    os.killpg(agent.pid, signal.SIGSTOP)
                    stop(guard)
                    stop(server)
                directory = Path("/evidence") / uuid.uuid4().hex
                common = ["--profile", PROFILE, "--run-dir", directory]
                server = subprocess.Popen([*ADB, "serve", *common], stdout=subprocess.PIPE)
                info = hello(server)
                require(info["pid"] == server.pid and info["port"] == 5037, "unexpected server")
                check_listener(server.pid)
                owner.update(server=server.pid, directory=str(directory), instance=info["instance"])
                guard = subprocess.Popen([*ADB, "guard", *common, "--instance", info["instance"]],
                                         stdout=subprocess.PIPE)
                require(hello(guard)["permit"], "virtual ADB admission denied")
                owner.update(guard=guard.pid)
                if agent:
                    os.killpg(agent.pid, signal.SIGCONT)
            if action in (None, signal.SIGUSR1):
                stop(agent)
                subprocess.run([*ADB, "check", *common, "--instance", owner["instance"]], check=True,
                               timeout=6, stdout=subprocess.DEVNULL)
                env = dict(os.environ, AGENT_SECRET=Path("/run/secrets/agent").read_text().strip(),
                           PYTHONPATH="/opt/stp/backend:/opt/stp")
                owner["since"] = time.time()
                agent = subprocess.Popen(["/opt/agent/bin/python", "-m", "agent.main"], cwd="/state",
                                         start_new_session=True, env=env)
                owner.update(agent=agent.pid)
            validate(owner)
            write(STATE.with_suffix(".tmp"), owner)
            STATE.with_suffix(".tmp").replace(STATE)
            emit(dict(event="started", **owner))
            while not pending:
                for proc in (guard, server, agent):
                    require(proc.poll() is None, "guard, server or Agent exited")
                time.sleep(0.2)
            action = pending.pop(0)
    finally:
        STATE.unlink(missing_ok=True)
        emit(dict(event="admission_stopped", permit=False, **owner))
        if agent and agent.poll() is None:
            os.killpg(agent.pid, signal.SIGCONT)
        for child in (agent, guard, server):
            stop(child)


def main(action, peers):
    check_identity(os.environ, interfaces())
    routes_allowed([os.environ["P1_BUSINESS"]], Path("/proc/net/route").read_text())
    if action == "start":
        return start()
    owner = json.loads(STATE.read_text())
    status = validate(owner)
    if action == "check":
        isolated_probes([os.environ["P1_BUSINESS"]], peers)
        require(all(d["ready"] for d in status["devices"]), "device not ready at admission")
    elif action in ("restart-agent", "restart-adb"):
        os.kill(owner["supervisor"], signal.SIGUSR1 if action == "restart-agent" else signal.SIGUSR2)
    else:
        require(action == "health", "unknown host operation")
    emit(dict(**owner, status=status))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
