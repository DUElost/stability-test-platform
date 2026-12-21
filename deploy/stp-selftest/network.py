"""Local interface, route, listener and negative-probe checks."""

import errno
import fcntl
import ipaddress
import os
import socket
import struct
from pathlib import Path

from .layout import require


def interfaces():
    addresses = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
        for _, name in socket.if_nameindex():
            if name != "lo":
                packed = struct.pack("256s", name.encode())
                data = fcntl.ioctl(channel, 0x8915, packed)  # SIOCGIFADDR
                addresses.add(socket.inet_ntoa(data[20:24]))
    return addresses


def check_identity(env, addresses):
    ip = env["STP_AGENT_REPORT_IP"]
    require(addresses == {ip} and env["HOST_ID"] == ip.replace(".", "-") and
            ipaddress.IPv4Address(ip) in ipaddress.IPv4Network(env["P1_BUSINESS"]), "interface mismatch")
    require("STP_STATIC_DEVICE_SERIALS" not in env and env["ADB_SERVER_SOCKET"] == "tcp:127.0.0.1:5037",
            "unsafe ADB environment")


def routes_allowed(networks, routes):
    allowed = {ipaddress.ip_network(network) for network in networks}
    for line in routes.splitlines()[1:]:
        fields = line.split()
        dest, mask = (socket.inet_ntoa(bytes.fromhex(fields[i])[::-1]) for i in (1, 7))
        require(ipaddress.ip_network(f"{dest}/{mask}") in allowed, "unexpected IPv4 route")


def check_listener(pid, port=5037):
    listeners = []
    for tcp in ("tcp", "tcp6"):
        path = Path("/proc/net") / tcp
        if not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            fields = line.split()
            if fields[3] == "0A" and fields[1].endswith(f":{port:04X}"):
                listeners.append((fields[1], f"socket:[{fields[9]}]"))
    require(len(listeners) == 1 and listeners[0][0] == f"0100007F:{port:04X}", "5037 must be loopback-only")
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        try:
            if os.readlink(fd) == listeners[0][1]:
                return
        except FileNotFoundError:
            continue  # transient client socket
    raise ValueError("5037 listener ownership mismatch")


def isolated_probes(networks, peers):
    # Only synthetic TEST-NET destinations, after rejecting any route out. Never probe a site address.
    routes_allowed(networks, Path("/proc/net/route").read_text())
    for port in (5037, 4222, 9000, 19000):
        with socket.socket() as channel:
            channel.settimeout(0.5)
            require(channel.connect_ex(("192.0.2.1", port)) == errno.ENETUNREACH, "egress possible")
    for address in peers:
        require(ipaddress.ip_address(address) in ipaddress.ip_network(networks[0]), "foreign peer")
        with socket.socket() as channel:
            channel.settimeout(0.5)
            require(channel.connect_ex((address, 5037)) == errno.ECONNREFUSED, "peer 5037 not refused")
