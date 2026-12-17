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

from typing import Any

USBNET_DEFAULT_CONTRACT_VERSION = "2026.12.15"

DEFAULT_USBNET_DIRECT_BRIDGE = "br-stpusb-dir"
DEFAULT_USBNET_DIRECT_SUBNET_CIDR = "10.200.0.0/22"
DEFAULT_USBNET_UPSTREAM_DNS: tuple[str, ...] = (
    "223.5.5.5",
    "223.6.6.6",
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
