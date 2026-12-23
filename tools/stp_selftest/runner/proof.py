"""Disposable Linux proof. Only the child namespace can start a backend or connect to loopback."""

import asyncio
import importlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout
from pathlib import Path

from . import bridge
from .campaign import campaign
from .diagnostics import AgentJournal, audit_events
from .environment import HERE, READ_STATE, snapshot, u3
from .reclaim import can_reclaim
from .report import render, summarize
from .scenario import Scenario, check


def sandbox(repo, root, scenarios, output, *, reclaim=None):
    lab = u3(repo)
    configs = [Scenario.model_validate_json(p.read_bytes()) for p in scenarios]
    if reclaim:
        abort = configs[-1]
        probe = Scenario.model_validate_json(reclaim.read_bytes())
        check(abort.case == "abort" and probe.case == "normal" and abort.rounds == probe.rounds == 1
              and abort.pools == probe.pools and abort.concurrency == probe.concurrency == 1
              and (abort.pools == "all" or len(abort.pools) == 1), "reclaim_requires_same_single_pool")
        configs.append(probe)
    cfg = configs[0]
    check(cfg.timing and all(c.timing == cfg.timing for c in configs), "proof_requires_same_timing")
    check(all(c.stage == cfg.stage and c.candidate == cfg.candidate and c.plan_id is None
              for c in configs), "proof_requires_same_candidate_and_stage")
    run, manifest, _ = lab.load(root, cfg.stage)
    context = root / "context"
    versions = lab.read(context / "versions.json")
    for item in configs:
        item.resolve(manifest, versions)
    check(run["context"] == lab.fingerprint(context), "context_changed")
    project = HERE.parents[2]
    with tempfile.TemporaryDirectory(prefix="stp-u4-", dir=Path.home()) as tmp:
        scratch = Path(tmp)
        (scratch / "state").mkdir()
        (scratch / "cases").write_text(json.dumps(dict(cases=[c.model_dump() for c in configs],
                                                       reclaim=bool(reclaim))))
        (scratch / "hosts").write_text("127.0.0.1 localhost server db cache\n")
        (scratch / "passwd").write_text(f"p1:x:{os.getuid()}:{os.getgid()}:p1:/tmp:/bin/sh\n")
        (scratch / "group").write_text(f"p1:x:{os.getgid()}:\n")
        # Wheels are resolved before entering the offline namespace, using U3's hash lock.
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--disable-pip-version-check",
                        "--require-hashes", "-q", "--target", scratch / "extras", "-r", context / "agent-extra.txt"],
                       check=True, timeout=120, capture_output=True)
        cmd = ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent", "--cap-drop", "ALL",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
               "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/shared/control",
               "--tmpfs", "/shared/logs", "--tmpfs", "/evidence", "--bind", scratch / "state", "/state",
               "--ro-bind", context, "/opt/stp", "--ro-bind", root / "private", "/run/secrets",
               "--ro-bind", scratch / "extras", "/extras", "--ro-bind", (project / ".venv").resolve(),
               "/project/.venv", "--ro-bind", project / "scripts/project_python.sh", "/project/scripts/project_python.sh",
               "--ro-bind", lab.HERE, "/project/deploy/stp-selftest", "--ro-bind", HERE, "/project/runner",
               "--ro-bind", root / (cfg.stage + ".json"), "/input.json", "--ro-bind", scratch / "cases", "/scenario.json",
               "--bind", output, "/report"]
        for name in ("hosts", "passwd", "group"):
            cmd += ["--ro-bind", scratch / name, "/etc/" + name]
        cmd += ["--chdir", "/project", "--", "env", "-i", "LANG=C.UTF-8", "HOME=/tmp", "PATH=/usr/bin:/bin",
                "PYTHONPATH=/opt/stp:/project", "PYTHONDONTWRITEBYTECODE=1", "./scripts/project_python.sh", "-m",
                "runner.proof", os.readlink("/proc/self/ns/net"), os.readlink("/proc/self/ns/pid")]
        # The only exported writable mount is the new, private report directory.
        status = subprocess.run(cmd, stderr=subprocess.DEVNULL).returncode
        return status if status in (0, 1, 2) and (output / "report.json").exists() else 2


class Sandbox:
    context = Path("/opt/stp")
    shared = Path("/shared/control")
    images = {}
    exchange = staticmethod(bridge.request)

    def __init__(self, stack, exercise):
        self.manifest = json.loads(Path("/input.json").read_bytes())
        self.versions = json.loads((self.context / "versions.json").read_bytes())
        self.nodes = {}
        self.journals = {}
        self.psql = [exercise.PG + "psql", "-h", "/tmp"]
        self.control_client = importlib.import_module("tools.stp_selftest.__main__")
        services = exercise.compose(Path("/tmp"), self.manifest, "test", "1000:1000")["services"]
        env = dict(os.environ, **services["server"]["environment"])
        self.server = exercise.service(stack, env)
        for i, row in enumerate(self.manifest["hosts"]):
            sample = services[row["service"]]["environment"]
            journal = self.journals[row["name"]] = AgentJournal()
            with journal.capture(stack):
                self.nodes[row["name"]] = exercise.launch(stack, row, sample, self.manifest["stage"], 5037 + i)
        with redirect_stdout(io.StringIO()):
            exercise.snapshot(self.manifest, env, self.nodes)
        self.instances = {name: node["instance"] for name, node in self.nodes.items()}
        self.paths = {name: node["directory"] / "events.jsonl" for name, node in self.nodes.items()}

    def audit(self, run):
        return audit_events(self.psql, run)

    def signals(self, name, start):
        return self.journals[name].since(start)

    def control(self, name, command="status", serial=None):
        async def send():
            async with asyncio.timeout(4):
                return await self.control_client.request(self.nodes[name]["directory"], self.instances[name],
                                                         command, serial)
        return asyncio.run(send())

    def admit(self):
        if self.server.poll() is not None or any(node[k].poll() is not None for node in self.nodes.values()
                                                  for k in ("agent", "guard", "server")):
            raise RuntimeError("guard_stopped")

    def observe(self, grouped):
        self.admit()
        devices = {}
        for host in grouped:
            devices.update(snapshot(self.control(host), host, self.instances[host]))
        states = json.loads(subprocess.check_output([sys.executable, "-c", READ_STATE,
                                                    *(sn for members in grouped.values() for sn in members)],
                                                   timeout=5))
        cpu = rss = fds = 0
        procs = list(Path("/proc").glob("[0-9]*"))
        for proc in procs:
            try:
                fields = (proc / "stat").read_text().rsplit(")", 1)[-1].split()
                cpu += int(fields[11]) + int(fields[12])
                rss += int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
                fds += len(os.listdir(proc / "fd"))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        fs = os.statvfs(self.shared)
        return devices, states, dict(scope="sandbox", cpu_ticks=cpu, rss=rss, pids=len(procs), fds=fds,
                                     shared_free=fs.f_bavail * fs.f_frsize)


def verify_reclaim(env, probe, root, out):
    """One separate observation of returned devices, never a retry of the abort."""
    follow = out / "reclaim"
    index = json.loads((out / "index.json").read_bytes())
    if (not index.get("stop_requested") and not (root / "STOP").exists()
            and not (out / "STOP").exists() and can_reclaim(summarize(out))):
        follow.mkdir()
        campaign(env, Scenario.model_validate(dict(probe, plan_id=index["plan_id"])), follow,
                 group_stop=root / "STOP")
    return render(out, reclaim=follow)


def isolated():
    check(Path.cwd() == Path("/project") and os.readlink("/proc/self/ns/net") != sys.argv[1]
          and os.readlink("/proc/self/ns/pid") != sys.argv[2] and not Path("/dev/bus/usb").exists()
          and not Path("/var/run/docker.sock").exists() and socket.if_nameindex() == [(1, "lo")], "not_isolated")
    exercise = importlib.import_module("deploy.stp-selftest.exercise")
    with ExitStack() as stack:
        for cmd in (["initdb", "-D", "/tmp/pg", "-U", "stp", "--pwfile=/run/secrets/db",
                     "--auth-host=scram-sha-256", "--auth-local=trust", "--locale=C", "--encoding=UTF8"],
                    ["pg_ctl", "-D", "/tmp/pg", "-l", "/tmp/pg.log", "-o", "-k /tmp -h 127.0.0.1 -F", "-w", "start"],
                    ["createdb", "-h", "/tmp", "-U", "stp", "stp_p1"]):
            subprocess.run([exercise.PG + cmd[0], *cmd[1:]], stdout=sys.stderr, check=True, timeout=30)
        exercise.start(stack, ["redis-server", "/run/secrets/cache.conf", "--dir", "/tmp"], stdout=sys.stderr)
        env = Sandbox(stack, exercise)
        plan_id = None
        root = Path("/report")
        spec = json.loads(Path("/scenario.json").read_bytes())
        cases = spec["cases"]
        probe = cases.pop() if spec["reclaim"] else None
        for i, raw in enumerate(cases):
            if (root / "STOP").exists():
                return 2
            out = root / f"next-{i:02d}" if i else root
            out.mkdir(exist_ok=True)
            cfg = Scenario.model_validate(dict(raw, plan_id=plan_id))
            result = campaign(env, cfg, out, group_stop=root / "STOP")
            if probe and i == len(cases) - 1:
                return verify_reclaim(env, probe, root, out)
            if result:
                return result
            plan_id = json.loads((out / "index.json").read_bytes())["plan_id"]
        return 0


if __name__ == "__main__":
    try:
        sys.exit(isolated())
    except Exception as exc:
        print("UNVERIFIED", type(exc).__name__, flush=True)
        sys.exit(2)
