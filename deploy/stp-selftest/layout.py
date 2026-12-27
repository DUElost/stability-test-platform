"""Generate normal Compose JSON. No engine calls and no site/environment inheritance."""

import hashlib
import ipaddress
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STAGES = {"1x1": (1, 1), "1x10": (1, 10), "5x10": (5, 10)}
POSTGRES = "postgres:17@sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9"
REDIS = "redis:7-alpine@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe"
LABEL = "io.stp.selftest.run"
API = "http://server:8000"
SHARED = {
    "STP_CONTROL_PLANE_STORAGE_ROOT": "/shared/control",
    "STP_NFS_ROOT": "/shared/control",
    "STP_AEE_NFS_ROOT": "/shared/logs",
    "STP_PACKAGES_ROOT": "/opt/stp/packages",
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def emit(data, stream=None):
    stream = stream or sys.stdout
    stream.write(json.dumps(data, default=str) + "\n")
    stream.flush()


def verify_site(manifest, rehearsal, control, local=None):
    target, excluded = ipaddress.IPv4Address(rehearsal), ipaddress.IPv4Address(control)
    require(target != excluded, "identical site roles")
    for net in networks(manifest).values():
        require(target not in net and excluded not in net, "site address overlaps lab")
    if local is not None:
        require(rehearsal in local and control not in local, "not the designated rehearsal host")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def networks(spec):
    result = {}
    for key in ("business", "data"):
        net = ipaddress.IPv4Network(spec[key])
        require(net.prefixlen == 24 and any(net.subnet_of(ipaddress.IPv4Network(block))
                for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")), "need private /24")
        result[key] = net
    require(result["business"] != result["data"], "network overlap")
    return result


def inventory(spec, project, stage):
    require(re.fullmatch(r"stp-p1-[0-9a-f]{12}", project), "unsafe project")
    count, per_host = STAGES[stage]
    net = networks(spec)["business"]
    hosts = spec["hosts"]
    require(len(hosts) == 5, "need H01 through H05")
    for field in ("offset", "name", "volume", "serial_prefix"):
        require(len({h[field] for h in hosts}) == 5, f"duplicate {field}")
    rows = []
    for i, host in enumerate(hosts, 1):
        name = f"H{i:02}"
        require(set(host) == {"offset", "name", "volume", "serial_prefix"}, "unknown host field")
        require(type(host["offset"]) is int and 10 <= host["offset"] < 255, "reserved or foreign IP")
        ip = net[host["offset"]]
        require(host["name"] == name, "identity mismatch")
        require(host["volume"] == name.lower() and host["serial_prefix"] == f"P1{name}D", "invalid mapping")
        devices = [dict(serial=host["serial_prefix"] + f"{n:02}", platform="MTK" if n % 2 else "UNISOC")
                   for n in range(1, per_host + 1)]
        rows.append(dict(name=name, host_id=str(ip).replace(".", "-"), ip=str(ip), service=name.lower(),
                         volume=host["volume"], evidence=f"events-{name.lower()}", devices=devices))
    return dict(schema=1, project=project, stage=stage, api=API, project_key="stp-p1",
                specialty_key="power-cycle", business=spec["business"], data=spec["data"],
                hosts=rows[:count])


def profile(row):
    return dict(host=row["name"], devices=row["devices"], offline_ms=300, boot_ms=600)


def compose(root, manifest, image, user):
    project = manifest["project"]
    token = project[-12:]
    nets = networks(manifest)
    services, volumes = {}, {}
    labels = {LABEL: project}
    secrets = {key: {"file": str(root / "private" / key)}
               for key in ("db", "cache", "cache.conf", "jwt", "agent", "admin")}

    def service(name, ref, cpus, memory, bindings, mounts, check, keys):
        volumes.update({key: {
            "name": project + "-" + key, "labels": labels, "driver": "local",
            "driver_opts": {"type": "none", "o": "bind", "device": str(
                root / ("evidence" if key.startswith("events-") else "state") / key)},
        } for key in mounts})
        cfg = dict(
            image=ref, user=user, labels=labels, pull_policy="never", container_name=project + "-" + name,
            read_only=True, cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
            cpus=cpus, mem_limit=f"{memory}m", memswap_limit=f"{memory}m", pids_limit=256,
            tmpfs=[f"/tmp:size=128m,mode=1777,uid={user.split(':')[0]}"],
            logging={"driver": "json-file", "options": {"max-size": "8m", "max-file": "3"}},
            networks={k: {"ipv4_address": v} for k, v in bindings.items()},
            volumes=[{"type": "volume", "source": k, "target": target, "volume": {"nocopy": True}}
                     for k, target in mounts.items()],
            secrets=keys, stop_grace_period="45s",
            healthcheck={"test": check, "interval": "10s", "timeout": "6s",
                         "retries": 6, "start_period": "120s"},
        )
        services[name] = cfg
        return cfg

    db = service("db", POSTGRES, 0.75, 2048, {"data": str(nets["data"][3])},
                 {"postgres": "/var/lib/postgresql/data"},
                 ["CMD", "pg_isready", "-U", "stp", "-d", "stp_p1"], ["db"])
    db["environment"] = dict(POSTGRES_USER="stp", POSTGRES_DB="stp_p1",
                             POSTGRES_PASSWORD_FILE="/run/secrets/db",
                             PGDATA="/var/lib/postgresql/data/pgdata")
    db["tmpfs"].append("/var/run/postgresql:size=8m,mode=1777")
    cache = service("cache", REDIS, 0.25, 512, {"data": str(nets["data"][4])},
                    {"redis": "/data"},
                    ["CMD-SHELL", 'REDISCLI_AUTH="$$(cat /run/secrets/cache)" redis-cli ping | grep -qx PONG'],
                    ["cache", "cache.conf"])
    cache["command"] = ["redis-server", "/run/secrets/cache.conf"]
    shared = {"control": "/shared/control", "logs": "/shared/logs"}
    backend = service("server", image, 1.0, 3328, {k: str(n[2]) for k, n in nets.items()}, shared,
                      ["CMD", "python", "-m", "lab.server", "health"], ["db", "cache", "jwt", "admin", "agent"])
    backend["command"] = ["python", "-m", "lab.server", "start"]
    backend["depends_on"] = {n: {"condition": "service_healthy"} for n in ("db", "cache")}
    backend["environment"] = dict(SHARED, ENV="development", CORS_ORIGINS=API, STP_ENABLE_INPROCESS_SAQ="1",
                                  STP_DB_SYNC_MAX_OVERFLOW="25", P1_NETWORKS=json.dumps(
                                      [manifest["business"], manifest["data"]]),
                                  STP_SKIP_INFRA_CHECK="0", STP_RUN_CONSOLE_LOG_ROOT="/tmp/console",
                                  STP_AEE_LOCAL_ROOT="/tmp/aee", STP_SCRIPT_ROOT="/opt/stp/backend/agent/scripts")
    for row in manifest["hosts"]:
        agent = service(row["service"], image, 0.4, 1280, {"business": row["ip"]},
                        {**shared, row["volume"]: "/state", row["evidence"]: "/evidence"},
                        ["CMD", "python", "-m", "lab.host", "health"], ["agent"])
        agent["command"] = ["python", "-m", "lab.host", "start"]
        agent["depends_on"] = {"server": {"condition": "service_healthy"}}
        agent["hostname"] = row["service"]
        agent["init"] = True
        agent["environment"] = dict(
            SHARED, HOST_ID=row["host_id"], STP_AGENT_REPORT_IP=row["ip"], API_URL=API,
            ADB_PATH="/usr/bin/adb", ADB_SERVER_SOCKET="tcp:127.0.0.1:5037", STP_USB_NET_ENABLED="0",
            AGENT_INSTALL_DIR="/state", HOME="/state", AIMONKEY_RESOURCE_DIR="/state/resources/aimonkey",
            STP_AEE_LOCAL_ROOT="/state/hdd", STP_AEE_SSD_FALLBACK_ROOT="/state/ssd",
            STP_SCRIPT_PACKAGES="strict", MOUNT_POINTS="/shared/control,/shared/logs,/state",
            P1_PROFILE=json.dumps(profile(row), sort_keys=True), P1_BUSINESS=manifest["business"])
    bridges = {
        key: {"driver": "bridge", "name": project + "-" + key, "internal": True,
              "labels": labels, "enable_ipv6": False, "ipam": {"config": [{"subnet": str(net)}]},
              "driver_opts": {"com.docker.network.bridge.name": "p1" + key[0] + token[:10],
                              "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                              "com.docker.network.bridge.inhibit_ipv4": "true"}}
        for key, net in nets.items()
    }
    return dict(name=project, services=services, networks=bridges, volumes=volumes, secrets=secrets)
