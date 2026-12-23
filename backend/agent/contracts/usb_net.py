"""Shared USB-Net egress/DNS defaults contract for control plane, Agent & Ansible.

ADR-0066 / ADR-0071 / #4212 / #4392:
- Single normalized source of truth for default ``direct`` USB-Net bridge,
  reserved subnet, and upstream DNS candidates consumed by control plane
  (``backend/services/host_capabilities.py``), Ansible defaults
  (``tools/ansible/group_vars/linux_hosts.yml`` + playbooks), and symmetry
  tests.
- Strictly pure standard-library module (ADR-0054 / C6 boundary): zero ORM,
  service, or I/O imports.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Mapping

USBNET_DEFAULT_CONTRACT_VERSION = "2026.12.15"

DEFAULT_USBNET_DIRECT_BRIDGE = "br-stpusb-dir"
DEFAULT_USBNET_DIRECT_SUBNET_CIDR = "10.200.0.0/22"
DEFAULT_USBNET_UPSTREAM_DNS: tuple[str, ...] = (
    "223.5.5.5",
    "223.6.6.6",
)
_USBNET_RFC1918_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


def default_direct_egress_profile() -> dict[str, Any]:
    """Return a fresh copy of the default ``direct`` egress profile."""
    return {
        "bridge": DEFAULT_USBNET_DIRECT_BRIDGE,
        "subnet_cidr": DEFAULT_USBNET_DIRECT_SUBNET_CIDR,
        "upstream_dns": list(DEFAULT_USBNET_UPSTREAM_DNS),
        "uplink_iface": None,
        "local_dns_forward": False,
        "vpn_gateway_ips": [],
    }


def default_usbnet_egress_profiles() -> dict[str, dict[str, Any]]:
    """Return a fresh copy of the default ``egress_profiles`` mapping."""
    return {
        "direct": default_direct_egress_profile(),
    }


def validate_usbnet_subnet_cidr(value: str) -> str:
    """Validate a USB-Net egress ``subnet_cidr`` strictly per RFC 1918.

    Shared contract with ``agent-go/internal/priv/usbnet_conf_ledger.go``
    (``validateUSBNetSubnetCIDR``): only 10.0.0.0/8, 172.16.0.0/12 and
    192.168.0.0/16 networks with prefixlen 16..29 and zero host bits.
    Documentation/benchmarking/reserved ranges (192.0.2.0/24, 198.18.0.0/24,
    240.0.0.0/4), limited broadcast 255.255.255.255, loopback, link-local and
    multicast are rejected. Returns the normalized CIDR string.
    """
    if not isinstance(value, str):
        raise ValueError("must be a string")
    try:
        network = ipaddress.IPv4Network(value.strip(), strict=True)
    except ValueError as exc:
        raise ValueError(f"invalid IPv4 CIDR: {value!r}: {exc}") from exc
    if network.prefixlen < 16 or network.prefixlen > 29:
        raise ValueError(f"prefixlen must be in 16..29, got /{network.prefixlen}")
    if not any(network.subnet_of(rfc1918) for rfc1918 in _USBNET_RFC1918_NETWORKS):
        raise ValueError(f"must be an RFC 1918 IPv4 subnet, got {network}")
    if network.broadcast_address == ipaddress.IPv4Address("255.255.255.255"):
        raise ValueError("must not use broadcast 255.255.255.255")
    if network.is_loopback or network.is_link_local or network.is_multicast:
        raise ValueError(f"must be an RFC 1918 IPv4 subnet, got {network}")
    return str(network)


def validate_usbnet_egress_subnets_disjoint(subnets: Mapping[str, str]) -> None:
    """Reject overlapping ``subnet_cidr`` across egress profiles (direct vs vpn)."""
    parsed: list[tuple[str, ipaddress.IPv4Network]] = []
    for egress in sorted(subnets):
        network = ipaddress.IPv4Network(
            validate_usbnet_subnet_cidr(subnets[egress]), strict=True
        )
        parsed.append((egress, network))
    for index, (egress_a, net_a) in enumerate(parsed):
        for egress_b, net_b in parsed[index + 1:]:
            if net_a.overlaps(net_b):
                raise ValueError(
                    f"egress_profiles[{egress_a}].subnet_cidr {net_a} overlaps "
                    f"egress_profiles[{egress_b}].subnet_cidr {net_b}"
                )


def validate_usbnet_ipv4_unicast(value: str) -> str:
    """Validate a single routable IPv4 unicast address (DNS / VPN gateway).

    Mirrors Go ``validateIPv4Unicast``: rejects unspecified, loopback,
    multicast, link-local and reserved 240.0.0.0/4 (including limited
    broadcast 255.255.255.255). Returns the canonical address string.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("must be a non-empty IPv4 string")
    try:
        addr = ipaddress.IPv4Address(value.strip())
    except ValueError as exc:
        raise ValueError(f"is not a valid IPv4 address: {exc}") from exc
    if (
        addr.is_unspecified
        or addr.is_loopback
        or addr.is_multicast
        or addr.is_link_local
        or addr.is_reserved
    ):
        raise ValueError(f"must be a routable IPv4 unicast address, got {addr}")
    return str(addr)
