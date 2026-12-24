"""U4 (#4624 / #4607 P1 #4 / #4606-3): USB-Net 出口 RFC 1918 与跨出口子网不重叠契约。

Python（本文件）与 Go（agent-go/internal/priv/usbnet_u4_test.go）共用
``backend/agent/contracts/usb_net_egress_vectors.json`` 校验向量，双端断言 100% 一致。
"""

from __future__ import annotations

import os
from pathlib import Path

# 根 tests/ 无 conftest：先给 backend 导入期所需的最小占位（CI 已设时不覆盖）。
os.environ.setdefault("TESTING", "1")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-usbnet-egress-vectors")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test-usbnet-egress-vectors.db")

import pytest

from backend.agent.contracts.usb_net import (
    validate_usbnet_egress_subnets_disjoint,
    validate_usbnet_ipv4_unicast,
    validate_usbnet_subnet_cidr,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VECTORS_PATH = REPO_ROOT / "backend" / "agent" / "contracts" / "usb_net_egress_vectors.json"


def _direct_profile() -> dict[str, object]:
    return {
        "bridge": "br-stpusb-dir",
        "subnet_cidr": "10.200.0.0/22",
        "upstream_dns": ["223.5.5.5", "223.6.6.6"],
        "uplink_iface": "eth0",
        "local_dns_forward": False,
        "vpn_gateway_ips": [],
    }


def _vpn_profile() -> dict[str, object]:
    return {
        "bridge": "br-stpusb-vpn",
        "subnet_cidr": "10.200.4.0/22",
        "upstream_dns": ["223.5.5.5", "223.6.6.6"],
        "uplink_iface": "tun0",
        "local_dns_forward": False,
        "vpn_gateway_ips": ["10.200.4.2"],
    }


def _normalize(raw: dict[str, object], allowed: list[str]):
    from backend.services import host_capabilities as hc

    return hc._normalize_egress_profiles(
        raw, allowed_egresses=allowed, require_allowed_coverage=True
    )


@pytest.mark.parametrize(
    "subnet",
    [
        "192.0.2.0/24",
        "198.18.0.0/24",
        "240.0.0.0/16",
        "255.255.255.0/24",
    ],
)
def test_host_capabilities_rejects_non_rfc1918_reserved_subnet(subnet: str) -> None:
    from backend.services.host_capabilities import CapabilityServiceError

    raw = {"direct": {**_direct_profile(), "subnet_cidr": subnet}}
    with pytest.raises(CapabilityServiceError) as exc_info:
        _normalize(raw, ["direct"])
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "INVALID_EGRESS_PROFILES"


def test_host_capabilities_rejects_overlapping_direct_vpn_subnets() -> None:
    from backend.services.host_capabilities import CapabilityServiceError

    raw = {
        "direct": _direct_profile(),
        "vpn": {**_vpn_profile(), "subnet_cidr": "10.200.2.0/24"},
    }
    with pytest.raises(CapabilityServiceError) as exc_info:
        _normalize(raw, ["direct", "vpn"])
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "INVALID_EGRESS_PROFILES"


def test_host_capabilities_accepts_disjoint_rfc1918_profiles() -> None:
    norm = _normalize({"direct": _direct_profile(), "vpn": _vpn_profile()}, ["direct", "vpn"])
    assert norm["direct"]["subnet_cidr"] == "10.200.0.0/22"
    assert norm["vpn"]["subnet_cidr"] == "10.200.4.0/22"


@pytest.mark.parametrize("addr", ["255.255.255.255", "240.0.0.1"])
def test_host_capabilities_rejects_reserved_and_broadcast_unicast(addr: str) -> None:
    from backend.services import host_capabilities as hc
    from backend.services.host_capabilities import CapabilityServiceError

    with pytest.raises(CapabilityServiceError) as exc_info:
        hc._validate_ipv4_unicast(addr, "upstream_dns")
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "INVALID_EGRESS_PROFILES"


def _load_vectors() -> dict:
    import json

    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


def test_shared_json_vectors_python_contract_matches() -> None:
    vectors = _load_vectors()
    assert vectors["schema"] == 1
    assert vectors["subnet_cidr_cases"]
    assert vectors["unicast_cases"]
    assert vectors["egress_overlap_cases"]

    for case in vectors["subnet_cidr_cases"]:
        try:
            validate_usbnet_subnet_cidr(case["cidr"])
            valid = True
        except ValueError:
            valid = False
        assert valid is case["valid"], case

    for case in vectors["unicast_cases"]:
        try:
            validate_usbnet_ipv4_unicast(case["address"])
            valid = True
        except ValueError:
            valid = False
        assert valid is case["valid"], case

    for case in vectors["egress_overlap_cases"]:
        try:
            validate_usbnet_egress_subnets_disjoint(case["profiles"])
            valid = True
        except ValueError:
            valid = False
        assert valid is case["valid"], case


def test_shared_vector_file_covers_required_rfc1918_counterexamples() -> None:
    vectors = _load_vectors()
    invalid_cidrs = {case["cidr"] for case in vectors["subnet_cidr_cases"] if not case["valid"]}
    assert {
        "192.0.2.0/24",
        "198.18.0.0/24",
        "240.0.0.0/4",
        "255.255.255.0/24",
    } <= invalid_cidrs
    invalid_addresses = {
        case["address"] for case in vectors["unicast_cases"] if not case["valid"]
    }
    assert {"255.255.255.255", "240.0.0.1"} <= invalid_addresses
    overlapping = [
        case
        for case in vectors["egress_overlap_cases"]
        if not case["valid"] and set(case["profiles"]) == {"direct", "vpn"}
    ]
    assert overlapping, "shared vectors must include overlapping direct/vpn subnet rejection"
