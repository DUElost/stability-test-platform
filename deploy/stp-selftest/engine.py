"""Engine-side admission checks and exact-resource teardown. No Docker socket in the lab."""

import ipaddress
import json
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from .layout import LABEL, require, verify_site, write

COMPOSE = "com.docker.compose.project"
GIB = 1 << 30
START_WAIT_TIMEOUT = 65
START_WAIT_POLL = 2


def verify_storage(root):
    base = root.parent
    require(base != Path("/") and base.is_mount() and {p.name for p in base.iterdir()} <=
            {"lost+found", root.name}, "need a dedicated self-test mount")
    mounts = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    require(any(m[4] == str(base) and m[m.index("-") + 1] in {"ext4", "xfs"} for m in mounts),
            "expected a local ext4/xfs filesystem")
    require(not any(m[4].startswith(str(base) + "/") for m in mounts), "unexpected nested mount")
    require(root.stat().st_dev == base.stat().st_dev and all(
        (root / p).resolve() == root / p for p in ("evidence", "private", "state")), "redirected storage")
    usage = shutil.disk_usage(base)
    # 36 GiB + 8 x 3 x 8 MiB Docker logs. tmpfs writes are charged to memory.
    require(usage.total <= 36 * GIB, "filesystem exceeds write budget")
    return dict(total=usage.total, free=usage.free)


def reject_overlap(configured, existing):
    for cidr in existing:
        if cidr == "default":
            continue
        other = ipaddress.ip_network(cidr, strict=False)
        require(not any(ipaddress.ip_network(n).overlaps(other) for n in configured), "subnet conflict")


def ip(*args):
    return json.loads(subprocess.check_output(["ip", "-j", "-4", *args], text=True))


def preflight(docker, cfg, existing):
    # Existing routes from *our* bridges may be present during expansion.
    own = {entry["driver_opts"]["com.docker.network.bridge.name"]
           for entry in cfg["networks"].values() if entry["name"] in existing}
    routes = [r["dst"] for r in ip("route", "show", "table", "all")
              if r.get("dst") and r.get("dev") not in own]
    for name in docker("network", "ls", "--format", "{{.Name}}").splitlines():
        if name not in existing:
            data = docker("network", "inspect", "-f", "{{json .IPAM.Config}}", name)
            routes.extend(r["Subnet"] for r in json.loads(data) or [] if r.get("Subnet"))
    reject_overlap([n["ipam"]["config"][0]["subnet"] for n in cfg["networks"].values()], routes)


def inspect(docker, kind, name, field):
    return json.loads(docker(kind, "inspect", "-f", "{{json ." + field + "}}", name))


def owned(docker, cfg):
    """Resolve by project and independently verify the run label, name, driver and storage."""
    project = cfg["name"]
    found = {}
    for kind in ("container", "network", "volume"):
        if kind == "container":
            targets = {s["container_name"]: k for k, s in cfg["services"].items()}
            field = "Names"
        else:
            targets = {v["name"]: k for k, v in cfg[kind + "s"].items()}
            field = "Name"
        names = set(docker(kind, "ls", *(["-a"] if kind == "container" else []),
                           "--format", "{{." + field + "}}").splitlines())
        group = set(docker(kind, "ls", *(["-a"] if kind == "container" else []),
                           "--filter", f"label={COMPOSE}={project}",
                           "--format", "{{." + field + "}}").splitlines())
        require(group == names.intersection(targets), "foreign resource or unplanned stage")
        found[kind] = members = {}
        for name in sorted(group):
            key = targets[name]
            labels = inspect(docker, kind, name, "Config.Labels" if kind == "container" else "Labels")
            require(labels.get(LABEL) == labels.get(COMPOSE) == project, "foreign owner")
            if kind == "container":
                require(labels.get("com.docker.compose.service") == key, "foreign service")
                members[key] = inspect(docker, kind, name, "Id")
            elif kind == "volume":
                require(inspect(docker, kind, name, "Options") == cfg["volumes"][key]["driver_opts"],
                        "unexpected volume binding")
                members[key] = name
            else:
                row = cfg["networks"][key]
                require(inspect(docker, kind, name, "Internal") and
                        inspect(docker, kind, name, "Options") == row["driver_opts"] and
                        [r["Subnet"] for r in inspect(docker, kind, name, "IPAM.Config")] ==
                        [row["ipam"]["config"][0]["subnet"]], "unexpected bridge")
                endpoints = inspect(docker, kind, name, "Containers") or {}
                require(set(endpoints) <= set(found["container"].values()), "foreign network endpoint")
                members[key] = name
    return found


def limits(service, host):
    memory = int(service["mem_limit"][:-1]) << 20
    require(host["NanoCpus"] == int(service["cpus"] * 1e9) and
            host["Memory"] == host["MemorySwap"] == memory and host["PidsLimit"] == service["pids_limit"],
            "runtime resource limit mismatch")
    logs = host["LogConfig"]
    require(logs["Type"] == "json-file" and logs["Config"] == service["logging"]["options"], "unbounded logs")
    require(host["ReadonlyRootfs"] and not host["Privileged"] and not host["Devices"] and
            not host["PortBindings"] and not host["PublishAllPorts"] and host["PidMode"] in ("", "private") and
            host["NetworkMode"] != "host" and "ALL" in host["CapDrop"], "container isolation failed")


def check_cgroup(service, values):
    quota, period, memory, swap, pids = values.split()
    require(int(quota) == round(service["cpus"] * int(period)) and
            int(memory) == int(service["mem_limit"][:-1]) << 20 and int(swap) == 0 and
            int(pids) == service["pids_limit"], "cgroup limits not effective")


def validate_resources(docker, cfg, members, images, *, running):
    require(set(members["container"]) == set(cfg["services"]) and
            set(members["network"]) == set(cfg["networks"]) and
            set(members["volume"]) == set(cfg["volumes"]), "incomplete project")
    for net in cfg["networks"].values():
        bridge = net["driver_opts"]["com.docker.network.bridge.name"]
        require(not any(r["addr_info"] for r in ip("addr", "show", "dev", bridge)), "host gateway exposed")
    for name, service in cfg["services"].items():
        cid = members["container"][name]
        require(inspect(docker, "container", cid, "Image") == images[service["image"]], "image mismatch")
        limits(service, inspect(docker, "container", cid, "HostConfig"))
        wanted = {v["target"]: cfg["volumes"][v["source"]]["name"] for v in service["volumes"]}
        files = {"/run/secrets/" + k: cfg["secrets"][k]["file"] for k in service["secrets"]}
        mounts = [m for m in inspect(docker, "container", cid, "Mounts") if m["Type"] != "tmpfs"]
        require({m["Destination"]: m["Name"] for m in mounts if m["Type"] == "volume"} == wanted
                and {m["Destination"]: m["Source"] for m in mounts if m["Type"] == "bind" and not m["RW"]} == files
                and len(mounts) == len(wanted) + len(files), "unexpected mount")
        if running:
            require(inspect(docker, "container", cid, "State.Health.Status") == "healthy", "unhealthy service")
            check_cgroup(service, docker("exec", cid, "cat", *[
                "/sys/fs/cgroup/" + key for key in ("cpu.max", "memory.max", "memory.swap.max", "pids.max")]))
            attached = inspect(docker, "container", cid, "NetworkSettings.Networks")
            require({key: val["IPAddress"] for key, val in attached.items()} ==
                    {cfg["networks"][key]["name"]: val["ipv4_address"] for key, val in service["networks"].items()},
                    "container address mismatch")


def reconcile(manifest, observed, owners, now):
    hosts = {r["host_id"]: r for r in manifest["hosts"]}
    require(len(hosts) == len(observed["hosts"]) and {h["id"] for h in observed["hosts"]} == set(hosts),
            "host inventory mismatch")
    targets = {}
    for host in observed["hosts"]:
        row = hosts[host["id"]]
        owner = owners[row["name"]]
        beat = datetime.fromisoformat(host["heartbeat"]).timestamp() if host["heartbeat"] else 0
        require(host["ip"] == host["address"] == row["ip"] and host["status"] == "ONLINE"
                and host["process"] and owner["since"] <= beat and 0 <= now - beat <= 120,
                "host identity or heartbeat mismatch")
        require(owner["status"]["host"] == row["name"] and owner["instance"] == owner["status"]["instance"]
                and {d["serial"] for d in owner["status"]["devices"]} ==
                {d["serial"] for d in row["devices"]}, "virtual device inventory mismatch")
        for dev in row["devices"]:
            product = {"MTK": "stp_mt6789", "UNISOC": "stp_ums9230"}[dev["platform"]]
            targets[dev["serial"]] = (host["id"], "STP_" + dev["platform"], product)
    require(len(observed["devices"]) == len(targets) and
            {d["serial"]: (d["host"], d["model"], d["product"]) for d in observed["devices"] if d["state"] == "device"}
            == targets, "device assignment mismatch")


def awaiting_first_heartbeat(manifest, observed, owners, now):
    """True only while newly started Agents have not finished initial host/device registration."""
    hosts = {r["host_id"]: r for r in manifest["hosts"]}
    observed_hosts = observed["hosts"]
    seen_hosts = {h["id"]: h for h in observed_hosts}
    if len(seen_hosts) != len(observed_hosts) or not seen_hosts.keys() <= hosts.keys():
        return False
    targets = {}
    for row in manifest["hosts"]:
        owner = owners[row["name"]]
        if not (
            owner["status"]["host"] == row["name"]
            and owner["instance"] == owner["status"]["instance"]
            and {d["serial"] for d in owner["status"]["devices"]}
            == {d["serial"] for d in row["devices"]}
        ):
            return False
        for dev in row["devices"]:
            product = {"MTK": "stp_mt6789", "UNISOC": "stp_ums9230"}[dev["platform"]]
            targets[dev["serial"]] = (row["host_id"], "STP_" + dev["platform"], product)
    pending_host = len(seen_hosts) < len(hosts)
    for host_id, host in seen_hosts.items():
        row = hosts[host_id]
        if not (host["ip"] == host["address"] == row["ip"]):
            return False
        owner = owners[row["name"]]
        beat = datetime.fromisoformat(host["heartbeat"]).timestamp() if host["heartbeat"] else 0
        if not host["process"] or beat < owner["since"]:
            pending_host = True
        elif host["status"] != "ONLINE" or not (0 <= now - beat <= 120):
            return False
    observed_devices = observed["devices"]
    if not {d["serial"] for d in observed_devices} <= targets.keys():
        return False
    ready = {}
    for dev in observed_devices:
        expected_host, expected_model, expected_product = targets[dev["serial"]]
        if dev["state"] == "device":
            actual = (dev["host"], dev["model"], dev["product"])
            if actual != (expected_host, expected_model, expected_product):
                return False
            ready[dev["serial"]] = actual
        else:
            if (
                (dev.get("host") and dev["host"] != expected_host)
                or (dev.get("model") and dev["model"] != expected_model)
                or (dev.get("product") and dev["product"] != expected_product)
            ):
                return False
    return pending_host or len(ready) < len(targets)


def check(docker, manifest, members, wait_s=0, *, poll_s=START_WAIT_POLL,
          now=time.time, monotonic=time.monotonic, sleep=time.sleep):
    names = members["container"]
    peers = [row["ip"] for row in manifest["hosts"]]
    docker("exec", names["server"], "python", "-m", "lab.server", "probe", *peers)
    deadline = monotonic() + wait_s
    while True:
        owners = {}
        for row in manifest["hosts"]:
            output = docker("exec", names[row["service"]], "python", "-m", "lab.host", "check",
                            *[addr for addr in peers if addr != row["ip"]])
            owners[row["name"]] = json.loads(output)
        observed = json.loads(docker("exec", names["server"], "python", "-m", "lab.server", "inventory"))
        stamp = now()
        try:
            reconcile(manifest, observed, owners, stamp)
            break
        except ValueError:
            if (
                wait_s <= 0
                or not awaiting_first_heartbeat(manifest, observed, owners, stamp)
                or monotonic() >= deadline
            ):
                raise
            sleep(min(poll_s, max(0, deadline - monotonic())))
    return dict(permit=True, project=manifest["project"], stage=manifest["stage"], owners=owners, **observed)


def stop_owned(docker, containers):
    # Hosts first. Leave the backend and storage available during Agent shutdown.
    for group in (sorted(n for n in containers if n.startswith("h")), ["server"], ["cache", "db"]):
        ids = [containers[n] for n in group if n in containers]
        if ids:
            docker("container", "stop", "--time", "45", *ids)


def cleanup(root, docker, members):
    for key in ("control", "logs"):
        old = root / "state" / key
        saved = root / "evidence" / key
        require(not old.is_symlink() and not saved.is_symlink() and not (old.exists() and saved.exists()),
                "refuse to replace results")
    for kind in ("container", "network", "volume"):
        for resource in members[kind].values():
            docker(kind, "rm", resource)
    # Retain results and diagnostics without exporting the DB, cache, or generated credentials.
    for key in ("control", "logs"):
        folder = root / "state" / key
        if folder.exists():
            folder.rename(root / "evidence" / key)
    for key in ("state", "private"):
        if (root / key).exists():
            shutil.rmtree(root / key)
    write(root / "closed.json", dict(closed_at=time.time()))


def cleanup_inputs(root, run, cfg):
    # A dedicated mount is not sufficient authority to delete unrelated directories.
    for directory, allowed in (("state", {k for k in cfg["volumes"] if not k.startswith("events-")}),
                               ("private", set(cfg["secrets"]))):
        folder = root / directory
        if folder.exists():
            require(all(p.name in allowed and not p.is_symlink() for p in folder.iterdir()),
                    "foreign data in run directory")
    require(run["project"] == cfg["name"], "project mismatch")


def operate(args, run, manifest, cfg, docker, dc):
    root, project = args.root, run["project"]
    require(not (root / "closed.json").exists(), "run already closed")
    members = owned(docker, cfg)
    if args.action in ("stop", "clean"):
        if args.action == "clean":
            require(args.project == project, "wrong project")
            verify_storage(root)
            cleanup_inputs(root, run, cfg)
        stop_owned(docker, members["container"])
        if args.action == "clean":
            cleanup(root, docker, members)
        return dict(permit=False, project=project, event=args.action)

    budget = verify_storage(root)
    require(budget["free"] >= GIB, "less than 1 GiB remaining")
    images = json.loads((root / "evidence/images.json").read_text())
    stage = manifest["stage"]
    if args.action == "start":
        addresses = {a["local"] for n in ip("addr", "show") for a in n["addr_info"]}
        verify_site(manifest, args.rehearsal_ip, args.control_ip, addresses)
        preflight(docker, cfg, set(members["network"].values()))
        for ref in {s["image"] for s in cfg["services"].values()}:
            require(inspect(docker, "image", ref, "Id") == images[ref], "image tag changed")
        marker = root / "stage.json"
        previous = json.loads(marker.read_text()) if marker.exists() else None
        if previous == "1x1" and stage != previous and "h01" in members["container"]:
            # The changed device profile requires a new simulator. All named volumes survive.
            cid = members["container"]["h01"]
            docker("container", "stop", "--time", "45", cid)
            docker("container", "rm", cid)
        require(previous != "1x10" or stage != "1x1", "do not shrink the live device pool")
        write(marker, stage)
        dc(root, project, stage, "create", "--no-build", "--no-recreate", "--pull", "never")
        members = owned(docker, cfg)
        validate_resources(docker, cfg, members, images, running=False)
        dc(root, project, stage, "up", "-d", "--no-build", "--no-recreate", "--pull", "never",
           "--wait", "--wait-timeout", "240")
    validate_resources(docker, cfg, members, images, running=True)
    result = check(docker, manifest, members, START_WAIT_TIMEOUT if args.action == "start" else 0)
    result["storage"] = budget
    write(root / "evidence" / f"admission-{time.time_ns()}.json", result)
    return result
