"""Use U3 admission and exact container IDs. Never expose a host port or a raw Docker socket to a service."""

import hashlib
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

from .client import select
from .diagnostics import AgentJournal, audit_events
from .scenario import check

HERE = Path(__file__).resolve().parent
DOCKER = ["docker", "--host=unix:///var/run/docker.sock"]
EVENTS = {"fault", "offline", "connected", "reboot_accepted", "reboot_ignored", "rebooted", "ready"}
FIELDS = ("host instance seq monotonic_ns at event result serial boot_id old_boot_id generation "
          "transport_id ready state ignore_reboot")
# The host-side command accepts only generated serials. Return a narrow projection, never the full /tmp tree.
READ_STATE = """
import json, sys
from pathlib import Path
result = {}
for sn in sys.argv[1:]:
    path = Path('/tmp') / ('powercycle_adb_' + sn + '.json')
    if path.is_file() and not path.is_symlink():
        state = json.loads(path.read_bytes())
        result[sn] = {k:state[k] for k in ('serial','job_id','driver','initial_boot_id','test_times',
                        'cycles_done','phase','reboot_failures','last_boot_id','wait_seconds',
                        'reboot_confirm_timeout_seconds','current_cycle','reboot_sent_at',
                        'reboot_retries_used') if k in state}
        if isinstance(state.get('entries'), list):
            result[sn]['confirmed_boots'] = [e.get('boot_id') for e in state['entries']
                                              if e.get('status') == 'PASS']
print(json.dumps(result))
"""
# db and cache images do not ship Python. Read only the current container's counters.
RESOURCE = """
set -eu
cd /sys/fs/cgroup
cat cpu.max memory.max memory.swap.max pids.max memory.current pids.current
awk '/^(usage_usec|throttled_usec) / {print $1, $2}' cpu.stat
awk '/^(oom_kill|oom) / {print $1, $2}' memory.events
if [ -r io.pressure ]; then
    awk '/^some / {split($NF,p,"="); print "io_wait_us",p[2]}' io.pressure
fi
set -- /proc/[0-9]*/fd/*
echo fds "$#"
"""


def resource_sample(engine, service, text):
    lines = text.splitlines()
    engine.check_cgroup(service, " ".join(lines[:4]))
    counters = {k: int(v) for k, v in (line.split() for line in lines[6:])}
    check(counters.get("oom_kill") == 0, "resource_oom")
    return dict(memory=int(lines[4]), pids=int(lines[5]), **counters)


def u3(repo):
    sys.path.insert(0, str(repo.resolve()))
    return importlib.import_module("deploy.stp-selftest.lab")


def read_detail(base, filename):
    file = base / "power-cycle/legacy/results" / filename
    if not file.is_file() or file.resolve() != file or file.stat().st_size > 1024 * 1024:
        return None
    raw = file.read_bytes()
    item = json.loads(raw)
    return dict(filename=filename, sha256=hashlib.sha256(raw).hexdigest(), size=len(raw),
                driver=item["driver"], run_id=item["run_id"],
                metrics=select(item["metrics"], "run_id driver cycles_done expected_cycles final_status "
                               "reboot_failures device_online_on_finish"),
                entries=[select(e, "cycle status boot_id reason") for e in item["entries"]])


class Window:
    """Read only the append interval. Validate the full sequence before discarding unrelated commands."""

    def __init__(self, paths, instances, devices, targets):
        self.cursors = {}
        self.devices = devices
        self.targets = targets
        for host in {devices[sn]["name"] for sn in targets}:
            path = paths[host]
            if not path.is_file():
                raise FileNotFoundError
            check(path.resolve() == path, "foreign_ledger")
            with path.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                stream.seek(max(0, size - 65536))
                tail = stream.read()
                # Only trust newline-committed events.
                complete = tail[:tail.rindex(b"\n")]
                last = json.loads(complete.rsplit(b"\n", 1)[-1])
                check(last["instance"] == instances[host] and last["host"] == host, "foreign_ledger")
                pos = stream.tell() - len(tail) + len(complete) + 1
                self.cursors[host] = (path, os.fstat(stream.fileno()).st_ino, pos, last["seq"], instances[host])

    def read(self, record):
        for host, (path, inode, pos, seq, instance) in self.cursors.items():
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if stat.st_ino != inode or stat.st_size < pos:
                    raise RuntimeError("ledger_replaced")
                stream.seek(pos)
                while stream.tell() < stat.st_size:
                    line = stream.readline()
                    if not line.endswith(b"\n"):
                        break
                    row = json.loads(line)
                    if row["schema"] != 1 or row["seq"] != seq + 1 or row["instance"] != instance:
                        raise RuntimeError("event_gap")
                    seq = row["seq"]
                    pos = stream.tell()
                    sn = row["serial"]
                    check(row["host"] == host and (not sn or self.devices.get(sn, {}).get("name") == host),
                          "foreign_event")
                    if row["event"] in {"stopped", "coverage_gap", "started"}:
                        raise RuntimeError("simulator_unavailable")
                    if sn in self.targets and row["event"] in EVENTS:
                        event = select(row, FIELDS)
                        if row["event"] == "fault":
                            event["command"] = row["command"]
                        record["events"].append(event)
                self.cursors[host] = (path, inode, pos, seq, instance)


class Compose:
    def __init__(self, root, stage, repo):
        self.root = root
        self.lab = u3(repo)
        self.engine = importlib.import_module("deploy.stp-selftest.engine")
        run, self.manifest, self.cfg = self.lab.load(root, stage)
        self.context = root / "context"
        self.versions = self.lab.read(root / "evidence/versions.json")
        check(self.lab.fingerprint(self.context) == run["context"] and
              self.versions == self.lab.read(self.context / "versions.json"), "candidate_changed")
        self.images = self.lab.read(root / "evidence/images.json")
        self.shared = root / "state/control"
        args = SimpleNamespace(action="check", root=root)
        self.members = self.engine.owned(self.lab.docker, self.cfg)
        access = self.lab.operate(args, run, self.manifest, self.cfg, self.lab.docker, self.lab.dc)
        check(access["permit"] is True and self.members == self.engine.owned(self.lab.docker, self.cfg),
              "admission_denied")
        self.owners = access["owners"]
        self.instances = {h: o["instance"] for h, o in self.owners.items()}
        self.paths = {}
        for name, owner in self.owners.items():
            directory = owner["directory"]
            check(re.fullmatch(r"/evidence/[a-f0-9]{32}", directory), "invalid_control")
            self.paths[name] = root / "evidence" / ("events-" + name.lower()) / Path(directory).name / "events.jsonl"

    def execute(self, name, *cmd, payload=None, counters=False):
        # Same local-engine boundary as U3. Credentials never appear in argv, output files or errors.
        with tempfile.TemporaryDirectory() as tmp:
            cid = self.members["container"][name]
            proc = subprocess.run([*DOCKER, "exec", "-i", cid,
                                   "sh" if counters else "python", *cmd], env={"PATH": "/usr/local/bin:/usr/bin:/bin",
                                                        "HOME": tmp, "DOCKER_CONFIG": tmp},
                                  cwd="/", capture_output=True, timeout=16, input=json.dumps(payload).encode())
        if proc.returncode:
            raise RuntimeError("container_command")
        return proc.stdout.decode() if counters else json.loads(proc.stdout)

    def audit(self, run):
        self.admit()
        cid = self.members["container"]["db"]
        with tempfile.TemporaryDirectory() as tmp:
            return audit_events([*DOCKER, "exec", "-i", cid, "psql", "-h", "/var/run/postgresql"], run,
                                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmp, "DOCKER_CONFIG": tmp}, cwd="/")

    def signals(self, name, start):
        cid = self.members["container"][name.lower()]
        journal = AgentJournal()
        with tempfile.TemporaryDirectory() as tmp:
            # Drain both log streams directly into the allowlist. Never buffer an entire container log.
            command = [*DOCKER, "logs", "--since", f"{start:.6f}", cid]
            with subprocess.Popen(command, cwd="/", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmp, "DOCKER_CONFIG": tmp}) as proc:
                drain = threading.Thread(target=journal.read, args=(proc.stdout,), daemon=True)
                drain.start()
                try:
                    if proc.wait(timeout=8):
                        raise RuntimeError("agent_log_unavailable")
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise
                finally:
                    drain.join(timeout=2)
                if drain.is_alive():
                    raise RuntimeError("agent_log_unavailable")
        return journal.since(start)

    def exchange(self, path, body, token):
        return self.execute("server", "-c", (HERE / "bridge.py").read_text(),
                            payload=dict(path=path, body=body, token=token))

    def control(self, name, command="status", serial=None):
        args = ["-m", "tools.stp_selftest", "control", "--run-dir", self.owners[name]["directory"],
                "--instance", self.instances[name], command]
        return self.execute(name.lower(), *args, *([serial] if serial else []))

    def observe(self, grouped):
        devices, states, resources = {}, {}, {}
        for name, serials in grouped.items():
            current = self.execute(name.lower(), "-m", "lab.host", "health")
            if any(current[k] != self.owners[name][k] for k in ("instance", "agent", "guard", "server")):
                raise RuntimeError("host_changed")
            devices.update(snapshot(current["status"], name, self.instances[name]))
            states.update(self.execute(name.lower(), "-c", READ_STATE, *serials))
        for service in self.members["container"]:
            resources[service] = resource_sample(self.engine, self.cfg["services"][service],
                                                 self.execute(service, "-c", RESOURCE, counters=True))
        usage = self.engine.verify_storage(self.root)
        check(usage["free"] >= 1 << 30, "storage_limit")
        return devices, states, dict(services=resources, storage=usage)

    def admit(self):
        check(self.members == self.engine.owned(self.lab.docker, self.cfg), "membership_changed")
        self.engine.validate_resources(self.lab.docker, self.cfg, self.members, self.images, running=True)


def snapshot(status, name, instance):
    if status["gaps"] or status["instance"] != instance or status["host"] != name:
        raise RuntimeError("simulator_changed")
    return {d["serial"]: select(d, "boot_id ready generation transport_id ignore_reboot")
            for d in status["devices"]}
