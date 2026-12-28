"""Declarative host capability registry, convergence engine & policy/rollback service.

Implements ADR-0071 / #4392 B17-U2:
- Registers ``usb_net`` and ``flash`` capabilities with target versions/digests,
  required privilege wrapper capabilities, protected env keys, and shared packages.
- Missing DB rows in ``host_capability_policy`` are treated uniformly as
  ``target_state == "unconfigured"`` and upserted on first policy write or
  explicit convergence.
- Reads ``control_plane_verify_pubkey`` strictly from the control-plane Ed25519
  signing key source (never from client input, never exposing the private key).
- Provides three-branch fail-closed read-only remote residual verification
  (``idle`` / ``residual_detected`` / ``probe_failed``).
- Shares ``RunConsole`` + ``wrap_runconsole_with_upgrade_gate`` lifecycle across
  ``hot-update``, ``capabilities/converge``, ``capabilities/{cap_id}/rollback``,
  and delegated ``flash-prereqs/{ensure,status}``.
- Persists heartbeat capability confirmation state on ``HostCapabilityPolicy``
  during ``POST /api/v1/heartbeat``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import shlex
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from cryptography.hazmat.primitives import serialization
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.agent.contracts.capabilities import FLASH, HOST_CAPABILITIES, USB_NET
from backend.agent.contracts.flash_prereqs import (
    ANDROID_USB_UDEV_RULE_PATH,
    FLASH_ALL_PACKAGES,
    FLASH_PREREQS_CONTRACT_DIGEST,
    FLASH_PREREQS_CONTRACT_VERSION,
    MODEMMANAGER_IGNORE_RULE_PATH,
    MTK_TTYACM_UDEV_RULE_PATH,
)
from backend.agent.contracts.usb_net import default_direct_egress_profile
from backend.core import database as _core_database
from backend.core.ssh_security import (
    SshSecurityConfigError,
    create_ssh_client,
    resolve_host_ssh_credentials,
)
from backend.models.host import Host, HostCapabilityPolicy
from backend.services.agent_env_sync import REMOTE_INSTALL_DIR_DEFAULT
from backend.services.audit_writer import record_audit
from backend.services.host_upgrade_gate import (
    active_runconsole_id,
    register_active_runconsole_if_running,
    wrap_runconsole_with_upgrade_gate,
)
from backend.services.host_updater import (
    _resolve_ssh_creds,
    required_priv_wrapper_capabilities,
)
from backend.services.network_grant import (
    UsbnetGrantKeyNotConfiguredError,
    load_ed25519_private_key,
)
from backend.services.run_console import RunConsole, RunConsoleError, RunKeyBusyError
from backend.services.usbnet_host_probe import (
    build_remote_usbnet_probe_cmd,
    get_remote_usbnet_probe_source,
)

logger = logging.getLogger(__name__)

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_CONSOLE_BY_HOST: dict[str, str] = {}

_USB_PORT_RE = re.compile(r"^\d+-\d+(?:\.\d+)*$")
_VALID_EGRESSES = frozenset({"direct", "vpn"})
_VALID_TARGET_STATES = frozenset({"enabled", "disabled", "unconfigured"})
_USBNET_EGRESS_BRIDGE_NAME: dict[str, str] = {
    "direct": "br-stpusb-dir",
    "vpn": "br-stpusb-vpn",
}
_USBNET_PROFILE_KEYS = frozenset({
    "bridge",
    "subnet_cidr",
    "upstream_dns",
    "uplink_iface",
    "local_dns_forward",
    "vpn_gateway_ips",
})
_USBNET_IFACE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,14}\Z")

_DEFAULT_DIRECT_EGRESS_PROFILE: dict[str, Any] = default_direct_egress_profile()

_MIGRATION_BACKFILL_ACTOR = "migration:b17u1a2b3c4d"


class CapabilityServiceError(RuntimeError):
    """Domain error translated to HTTP status + structured detail in routes."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        missing_items: Optional[list[str]] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = code
        self.message = message
        self.missing_items = list(missing_items or [])
        self.details = dict(details or {})

    def to_detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.missing_items:
            payload["missing_items"] = list(self.missing_items)
        payload.update(self.details)
        return payload


@dataclass(frozen=True)
class HostCapabilitySpec:
    """Declarative specification for a registered host capability."""

    capability_id: str
    display_name: str
    target_version: str
    requires_privilege_channel: bool = True
    supports_policy_disable: bool = True
    required_priv_capabilities: tuple[str, ...] = ()
    protected_env_keys: tuple[str, ...] = ()
    shared_packages: tuple[str, ...] = ()
    udev_rules: tuple[str, ...] = ()


CAPABILITY_REGISTRY: dict[str, HostCapabilitySpec] = {
    USB_NET: HostCapabilitySpec(
        capability_id=USB_NET,
        display_name="USB 反向供网 (usb_net)",
        target_version="usbnet/grant-v1",
        requires_privilege_channel=True,
        supports_policy_disable=True,
        required_priv_capabilities=(
            "usbnet",
            "usbnet/grant-v1",
            "usbnet-ensure-bridge",
            "usbnet-attach",
            "usbnet-detach",
            "usbnet-revoke",
            "usbnet-teardown",
            "usbnet-status",
        ),
        protected_env_keys=("STP_USB_NET_ENABLED",),
        shared_packages=("dnsmasq-base", "iptables"),
        udev_rules=(),
    ),
    FLASH: HostCapabilitySpec(
        capability_id=FLASH,
        display_name="刷机前置环境 (flash)",
        target_version=FLASH_PREREQS_CONTRACT_VERSION,
        requires_privilege_channel=True,
        supports_policy_disable=True,
        required_priv_capabilities=("ensure-udev-rule", "restart"),
        protected_env_keys=(),
        shared_packages=FLASH_ALL_PACKAGES,
        udev_rules=(
            MTK_TTYACM_UDEV_RULE_PATH,
            MODEMMANAGER_IGNORE_RULE_PATH,
            ANDROID_USB_UDEV_RULE_PATH,
        ),
    ),
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def get_capability_spec(cap_id: str) -> HostCapabilitySpec:
    spec = CAPABILITY_REGISTRY.get(cap_id)
    if spec is None:
        raise CapabilityServiceError(
            404,
            "UNKNOWN_CAPABILITY",
            f"Unknown host capability {cap_id!r}; registered={sorted(CAPABILITY_REGISTRY)}",
        )
    return spec


def registered_capability_ids() -> tuple[str, ...]:
    return tuple(CAPABILITY_REGISTRY.keys())


def resolve_control_plane_verify_pubkey(*, required: bool = False) -> Optional[str]:
    """Read Ed25519 SPKI PEM verify public key from control-plane signing key source."""
    try:
        priv_key = load_ed25519_private_key()
    except UsbnetGrantKeyNotConfiguredError as exc:
        if required:
            raise CapabilityServiceError(
                503,
                "USBNET_GRANT_KEY_NOT_CONFIGURED",
                str(exc),
                missing_items=["control_plane_verify_pubkey"],
            ) from exc
        return None
    pub_pem = priv_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return pub_pem.decode("ascii")


def _pubkey_fingerprint(pubkey_pem: Optional[str]) -> str:
    if not pubkey_pem:
        return ""
    return hashlib.sha256(pubkey_pem.strip().encode("utf-8")).hexdigest()[:16]


def compute_capability_target_digest(
    cap_id: str,
    *,
    target_state: str,
    allowed_usb_ports: Optional[list[str]] = None,
    allowed_egresses: Optional[list[str]] = None,
    usbnet_max_devices: Optional[int] = None,
    egress_profiles: Optional[dict[str, Any]] = None,
    verify_pubkey: Optional[str] = None,
) -> Optional[str]:
    """Compute deterministic sha256:<hex> target digest for a capability policy."""
    if target_state == "unconfigured":
        return None
    if cap_id == FLASH:
        payload = {
            "capability_id": FLASH,
            "target_state": target_state,
            "contract_digest": FLASH_PREREQS_CONTRACT_DIGEST,
        }
    elif cap_id == USB_NET:
        effective_profiles = (
            dict(egress_profiles)
            if isinstance(egress_profiles, dict) and egress_profiles
            else (
                {"direct": dict(_DEFAULT_DIRECT_EGRESS_PROFILE)}
                if target_state == "enabled"
                else {}
            )
        )
        payload = {
            "capability_id": USB_NET,
            "target_state": target_state,
            "allowed_usb_ports": list(allowed_usb_ports or []),
            "allowed_egresses": list(allowed_egresses or ["direct"]),
            "usbnet_max_devices": usbnet_max_devices,
            "egress_profiles": effective_profiles,
            "verify_pubkey_fp": _pubkey_fingerprint(verify_pubkey),
        }
    else:
        payload = {"capability_id": cap_id, "target_state": target_state}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _normalize_usb_ports(raw: Optional[Iterable[str]]) -> list[str]:
    if raw is None:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise CapabilityServiceError(
                422,
                "INVALID_USB_PORT",
                f"allowed_usb_ports entries must be strings, got {type(item).__name__}",
            )
        port = item.strip()
        if not port or not _USB_PORT_RE.fullmatch(port):
            raise CapabilityServiceError(
                422,
                "INVALID_USB_PORT",
                f"Invalid USB port path {item!r}; expected format like '1-1.2'",
            )
        if port not in seen:
            seen.add(port)
            out.append(port)
    return out


def _normalize_egresses(raw: Optional[Iterable[str]]) -> list[str]:
    if raw is None:
        return ["direct"]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS",
                f"allowed_egresses entries must be strings, got {type(item).__name__}",
            )
        egress = item.strip().lower()
        if egress not in _VALID_EGRESSES:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS",
                f"Unsupported egress {item!r}; allowed={sorted(_VALID_EGRESSES)}",
            )
        if egress not in seen:
            seen.add(egress)
            out.append(egress)
    if not out:
        raise CapabilityServiceError(
            422,
            "INVALID_EGRESS",
            "allowed_egresses must not be empty",
        )
    return out


def _validate_ipv4_unicast(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CapabilityServiceError(
            422,
            "INVALID_EGRESS_PROFILES",
            f"{label} must be a non-empty IPv4 string",
        )
    try:
        return str(ipaddress.IPv4Address(validate_usbnet_ipv4_unicast(value.strip())))
    except ValueError as exc:
        raise CapabilityServiceError(
            422,
            "INVALID_EGRESS_PROFILES",
            f"{label} {exc}",
        ) from exc


# 契约单源：USB-Net 出口校验（RFC 1918/不重叠/单播）由 backend/agent/contracts/usb_net.py 提供（#4606-3）。
from backend.agent.contracts.usb_net import (  # noqa: E402
    validate_usbnet_egress_subnets_disjoint,
    validate_usbnet_ipv4_unicast,
    validate_usbnet_subnet_cidr,
)


def _normalize_egress_profiles(
    raw: Any,
    *,
    allowed_egresses: Optional[Iterable[str]] = None,
    require_allowed_coverage: bool = False,
) -> dict[str, dict[str, Any]]:
    """Strictly validate and normalize ``usb_net`` ``egress_profiles`` against ``stp_agent_priv`` schema.

    Prevents invalid keys (e.g. ``dns_servers`` instead of ``upstream_dns``), bad
    bridge names, non-private CIDRs, or invalid DNS/gateway IPs from being persisted
    into ``host_capability_policy`` and rendered into ``/etc/stp-usbnet.conf``
    where ``stp-agent-priv`` would reject them with ``rc=2``.
    """
    if not isinstance(raw, dict):
        raise CapabilityServiceError(
            422,
            "INVALID_EGRESS_PROFILES",
            "egress_profiles must be a JSON object keyed by egress name",
        )
    if not raw:
        raise CapabilityServiceError(
            422,
            "INVALID_EGRESS_PROFILES",
            "egress_profiles must not be empty when explicitly provided",
        )

    normalized: dict[str, dict[str, Any]] = {}
    for egress_raw, profile in raw.items():
        if not isinstance(egress_raw, str):
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles keys must be strings, got {type(egress_raw).__name__}",
            )
        egress = egress_raw.strip().lower()
        if egress not in _VALID_EGRESSES:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles contains unsupported egress key: {egress_raw!r}; allowed={sorted(_VALID_EGRESSES)}",
            )
        if egress in normalized:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles contains duplicate egress key: {egress!r}",
            )
        if not isinstance(profile, dict):
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}] must be an object",
            )
        unknown = set(profile) - _USBNET_PROFILE_KEYS
        if unknown:
            unknown_names = sorted(str(k) for k in unknown)
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                (
                    f"egress_profiles[{egress}] has unknown keys: {','.join(unknown_names)}; "
                    f"allowed={sorted(_USBNET_PROFILE_KEYS)}"
                ),
            )

        expected_bridge = _USBNET_EGRESS_BRIDGE_NAME[egress]
        bridge = profile.get("bridge")
        if not isinstance(bridge, str) or bridge != expected_bridge:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}].bridge must be {expected_bridge!r}, got {bridge!r}",
            )

        cidr_raw = profile.get("subnet_cidr")
        if not isinstance(cidr_raw, str):
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}].subnet_cidr must be a string",
            )
        try:
            subnet_cidr = validate_usbnet_subnet_cidr(cidr_raw.strip())
        except ValueError as exc:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}].subnet_cidr {exc}",
            ) from exc

        dns_list = profile.get("upstream_dns")
        if not isinstance(dns_list, list) or not (1 <= len(dns_list) <= 8):
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}].upstream_dns must be a list of 1..8 IPv4 addresses",
            )
        validated_dns: list[str] = []
        for idx, dns_item in enumerate(dns_list):
            ip_str = _validate_ipv4_unicast(dns_item, f"egress_profiles[{egress}].upstream_dns[{idx}]")
            if ip_str not in validated_dns:
                validated_dns.append(ip_str)

        uplink = profile.get("uplink_iface")
        if uplink is not None:
            if (
                not isinstance(uplink, str)
                or not _USBNET_IFACE_RE.match(uplink)
                or uplink in ("lo", "docker0")
                or uplink.startswith("br-")
            ):
                raise CapabilityServiceError(
                    422,
                    "INVALID_EGRESS_PROFILES",
                    f"egress_profiles[{egress}].uplink_iface invalid: {uplink!r}",
                )

        local_dns_forward = profile.get("local_dns_forward", False)
        if type(local_dns_forward) is not bool:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}].local_dns_forward must be a boolean",
            )

        vpn_gateways_raw = profile.get("vpn_gateway_ips", [])
        if not isinstance(vpn_gateways_raw, list) or len(vpn_gateways_raw) > 8:
            raise CapabilityServiceError(
                422,
                "INVALID_EGRESS_PROFILES",
                f"egress_profiles[{egress}].vpn_gateway_ips must be a list of <= 8 IPv4 addresses",
            )
        vpn_gateways = [
            _validate_ipv4_unicast(item, f"egress_profiles[{egress}].vpn_gateway_ips[{idx}]")
            for idx, item in enumerate(vpn_gateways_raw)
        ]

        normalized[egress] = {
            "bridge": bridge,
            "subnet_cidr": subnet_cidr,
            "upstream_dns": validated_dns,
            "uplink_iface": uplink,
            "local_dns_forward": local_dns_forward,
            "vpn_gateway_ips": vpn_gateways,
        }

    try:
        validate_usbnet_egress_subnets_disjoint(
            {egress: profile_doc["subnet_cidr"] for egress, profile_doc in normalized.items()}
        )
    except ValueError as exc:
        raise CapabilityServiceError(
            422,
            "INVALID_EGRESS_PROFILES",
            f"egress_profiles {exc}",
        ) from exc

    if require_allowed_coverage and allowed_egresses is not None:
        for egress in allowed_egresses:
            if egress not in normalized:
                raise CapabilityServiceError(
                    422,
                    "INVALID_EGRESS_PROFILES",
                    f"egress_profiles missing definition for allowed egress {egress!r}",
                )

    return normalized


def _resolve_effective_egress_profiles(
    raw: Any,
    *,
    allowed_egresses: Iterable[str],
    require_allowed_coverage: bool,
    allow_legacy_direct_unwrap: bool = False,
) -> dict[str, dict[str, Any]]:
    """Resolve effective ``egress_profiles`` (defaulting missing/empty to ``direct``) and validate coverage.

    Matches the exact map rendered into ``/etc/stp-usbnet.conf`` and parsed by
    ``stp_agent_priv.parse_usbnet_conf()``: omitting ``egress_profiles`` falls back
    only to the default ``direct`` profile, so any non-``direct`` allowed egress
    (e.g. ``vpn``) without an explicit definition fails upfront with 422
    ``INVALID_EGRESS_PROFILES``.
    """
    if raw is None or (isinstance(raw, dict) and not raw):
        candidate: Any = {"direct": dict(_DEFAULT_DIRECT_EGRESS_PROFILE)}
    elif (
        allow_legacy_direct_unwrap
        and isinstance(raw, dict)
        and "bridge" in raw
        and "direct" not in raw
    ):
        # Defensively wrap legacy pre-PR2 unwrapped direct profile snapshots.
        candidate = {"direct": dict(raw)}
    else:
        candidate = raw
    return _normalize_egress_profiles(
        candidate,
        allowed_egresses=allowed_egresses,
        require_allowed_coverage=require_allowed_coverage,
    )


def _policy_rows_by_cap(db: Session, host_id: str) -> dict[str, HostCapabilityPolicy]:
    rows = (
        db.query(HostCapabilityPolicy)
        .filter(HostCapabilityPolicy.host_id == host_id)
        .all()
    )
    return {row.capability_id: row for row in rows}


def _policy_is_legacy_backfill_ready(
    host: Host,
    policy: Optional[HostCapabilityPolicy],
) -> bool:
    """Preserve zero-disruption for B17-U1 backfilled usb_net hosts before policy edit."""
    if policy is None:
        return False
    reported = set(host.agent_capabilities or [])
    return (
        policy.capability_id == USB_NET
        and policy.target_state == "enabled"
        and policy.convergence_stage == "ready"
        and policy.target_digest is None
        and policy.updated_by == _MIGRATION_BACKFILL_ACTOR
        and USB_NET in reported
    )


def _usbnet_policy_missing_items(
    policy: Optional[HostCapabilityPolicy],
    *,
    verify_pubkey: Optional[str],
) -> tuple[list[str], Optional[str]]:
    """Validate required site policy fields for enabling ``usb_net`` (ADR-0071 §3.4)."""
    missing: list[str] = []
    ports = list(policy.allowed_usb_ports or []) if policy else []
    if not ports:
        missing.append("allowed_usb_ports")
    max_dev = policy.usbnet_max_devices if policy else None
    if max_dev is None or not (1 <= int(max_dev) <= 32):
        missing.append("usbnet_max_devices")
    egresses = list(policy.allowed_egresses or []) if policy else []
    if not egresses:
        missing.append("allowed_egresses")
    if missing:
        return missing, "MISSING_POLICY"
    if not verify_pubkey:
        return ["control_plane_verify_pubkey"], "USBNET_GRANT_KEY_NOT_CONFIGURED"
    return [], None


def _is_capability_ready_from_policy(
    host: Host,
    cap_id: str,
    policy: Optional[HostCapabilityPolicy],
) -> bool:
    reported = set(host.agent_capabilities or [])
    if policy is None or policy.target_state == "unconfigured":
        return cap_id in reported
    if policy.target_state == "enabled":
        if _policy_is_legacy_backfill_ready(host, policy):
            return True
        if policy.convergence_stage != "ready" or cap_id not in reported:
            return False
        if policy.target_digest and policy.current_digest:
            return policy.target_digest == policy.current_digest
        return True
    if policy.target_state == "disabled":
        return (
            policy.convergence_stage == "disabled_by_policy"
            and cap_id not in reported
        )
    return False


def _serialize_capability_status(
    host: Host,
    cap_id: str,
    policy: Optional[HostCapabilityPolicy],
    *,
    verify_pubkey_configured: bool,
) -> dict[str, Any]:
    spec = get_capability_spec(cap_id)
    reported = cap_id in set(host.agent_capabilities or [])
    target_state = policy.target_state if policy is not None else "unconfigured"
    stage = policy.convergence_stage if policy is not None else "unconfigured"
    ready = _is_capability_ready_from_policy(host, cap_id, policy)
    return {
        "capability_id": cap_id,
        "display_name": spec.display_name,
        "target_state": target_state,
        "convergence_stage": stage,
        "reported": reported,
        "ready": ready,
        "policy_version": int(policy.policy_version) if policy is not None else 0,
        "allowed_usb_ports": list(policy.allowed_usb_ports)
        if policy is not None and policy.allowed_usb_ports is not None
        else None,
        "allowed_egresses": list(policy.allowed_egresses)
        if policy is not None and policy.allowed_egresses is not None
        else None,
        "usbnet_max_devices": policy.usbnet_max_devices if policy is not None else None,
        "egress_profiles": dict(policy.egress_profiles)
        if policy is not None and isinstance(policy.egress_profiles, dict)
        else None,
        "target_digest": policy.target_digest if policy is not None else None,
        "current_digest": policy.current_digest if policy is not None else None,
        "target_version": (policy.target_version if policy is not None else None)
        or spec.target_version,
        "current_version": policy.current_version if policy is not None else None,
        "missing_items": list(policy.missing_items or []) if policy is not None else [],
        "rollback_available": bool(policy is not None and policy.rollback_snapshot),
        "rollback_snapshot_digest": policy.rollback_snapshot_digest
        if policy is not None
        else None,
        "verify_pubkey_configured": verify_pubkey_configured,
        "last_error": policy.last_error if policy is not None else None,
        "last_converged_at": policy.last_converged_at if policy is not None else None,
        "confirmed_at": policy.confirmed_at if policy is not None else None,
        "confirmed_instance_id": policy.confirmed_instance_id
        if policy is not None
        else None,
        "updated_by": policy.updated_by if policy is not None else None,
        "updated_at": policy.updated_at if policy is not None else None,
    }


def get_host_capability_matrix(db: Session, host: Host) -> dict[str, Any]:
    """Read-only capability matrix for GET /hosts/{id}/capabilities (missing row == unconfigured)."""
    rows = _policy_rows_by_cap(db, host.id)
    pubkey_ok = resolve_control_plane_verify_pubkey(required=False) is not None
    items = [
        _serialize_capability_status(
            host,
            cap_id,
            rows.get(cap_id),
            verify_pubkey_configured=pubkey_ok,
        )
        for cap_id in HOST_CAPABILITIES
    ]
    active_cid = get_active_capability_console_id(host.id)
    return {
        "host_id": host.id,
        "agent_capabilities": list(host.agent_capabilities or []),
        "capabilities": items,
        "active_console_run_id": active_cid,
        "active_room": f"console:{active_cid}" if active_cid else None,
    }


def build_host_capability_summary_map(db: Session, host: Host) -> dict[str, dict[str, Any]]:
    """Lightweight per-capability summary map for HostOut detail projection."""
    rows = _policy_rows_by_cap(db, host.id)
    reported_set = set(host.agent_capabilities or [])
    summary: dict[str, dict[str, Any]] = {}
    for cap_id in HOST_CAPABILITIES:
        policy = rows.get(cap_id)
        target_state = policy.target_state if policy is not None else "unconfigured"
        stage = policy.convergence_stage if policy is not None else "unconfigured"
        missing = list(policy.missing_items or []) if policy is not None else []
        summary[cap_id] = {
            "capability_id": cap_id,
            "target_state": target_state,
            "convergence_stage": stage,
            "reported": cap_id in reported_set,
            "ready": _is_capability_ready_from_policy(host, cap_id, policy),
            "missing_count": len(missing),
            "confirmed_at": policy.confirmed_at if policy is not None else None,
        }
    return summary


def upsert_host_capability_policy(
    db: Session,
    host: Host,
    cap_id: str,
    *,
    target_state: str,
    allowed_usb_ports: Optional[list[str]] = None,
    allowed_egresses: Optional[list[str]] = None,
    usbnet_max_devices: Optional[int] = None,
    egress_profiles: Optional[dict[str, Any]] = None,
    updated_by: Optional[str] = None,
    actor_id: Optional[int] = None,
    request: Any = None,
) -> dict[str, Any]:
    """Upsert per-host capability policy (missing row treated as unconfigured)."""
    spec = get_capability_spec(cap_id)
    if host.retired_at is not None:
        raise CapabilityServiceError(
            409,
            "HOST_RETIRED",
            f"Host {host.id} is retired; unretire it before modifying capability policy.",
        )
    if target_state not in _VALID_TARGET_STATES:
        raise CapabilityServiceError(
            422,
            "INVALID_TARGET_STATE",
            f"target_state must be one of {sorted(_VALID_TARGET_STATES)}",
        )

    policy = (
        db.query(HostCapabilityPolicy)
        .filter(
            HostCapabilityPolicy.host_id == host.id,
            HostCapabilityPolicy.capability_id == cap_id,
        )
        .first()
    )
    prior_state = policy.target_state if policy is not None else "unconfigured"

    norm_ports = policy.allowed_usb_ports if policy is not None else None
    norm_egresses = policy.allowed_egresses if policy is not None else None
    norm_max_devices = policy.usbnet_max_devices if policy is not None else None
    norm_profiles = policy.egress_profiles if policy is not None else None

    if cap_id == USB_NET:
        if allowed_usb_ports is not None:
            norm_ports = _normalize_usb_ports(allowed_usb_ports)
        if allowed_egresses is not None:
            norm_egresses = _normalize_egresses(allowed_egresses)
        elif norm_egresses is None:
            norm_egresses = ["direct"]
        if usbnet_max_devices is not None:
            if not (1 <= int(usbnet_max_devices) <= 32):
                raise CapabilityServiceError(
                    422,
                    "INVALID_USBNET_MAX_DEVICES",
                    "usbnet_max_devices must be between 1 and 32",
                )
            norm_max_devices = int(usbnet_max_devices)
        if egress_profiles is not None:
            norm_profiles = _normalize_egress_profiles(
                egress_profiles,
                allowed_egresses=norm_egresses,
                require_allowed_coverage=(target_state == "enabled"),
            )
        elif target_state == "enabled":
            if norm_profiles is not None:
                norm_profiles = _resolve_effective_egress_profiles(
                    norm_profiles,
                    allowed_egresses=norm_egresses,
                    require_allowed_coverage=True,
                )
            else:
                # Validate that the implicit default {"direct": ...} covers all allowed_egresses
                # (rejects e.g. allowed_egresses=["direct", "vpn"] when egress_profiles is omitted)
                # while keeping stored norm_profiles=None for default direct-only policies.
                _resolve_effective_egress_profiles(
                    None,
                    allowed_egresses=norm_egresses,
                    require_allowed_coverage=True,
                )

        if target_state == "enabled":
            if not norm_ports:
                raise CapabilityServiceError(
                    422,
                    "MISSING_POLICY",
                    "allowed_usb_ports must be non-empty when enabling usb_net",
                    missing_items=["allowed_usb_ports"],
                )
            if norm_max_devices is None:
                raise CapabilityServiceError(
                    422,
                    "MISSING_POLICY",
                    "usbnet_max_devices (1-32) is required when enabling usb_net",
                    missing_items=["usbnet_max_devices"],
                )
    else:
        norm_ports = None
        norm_egresses = None
        norm_max_devices = None
        norm_profiles = None

    verify_pubkey = resolve_control_plane_verify_pubkey(required=False)
    target_digest = compute_capability_target_digest(
        cap_id,
        target_state=target_state,
        allowed_usb_ports=norm_ports,
        allowed_egresses=norm_egresses,
        usbnet_max_devices=norm_max_devices,
        egress_profiles=norm_profiles,
        verify_pubkey=verify_pubkey,
    )

    now = datetime.now(timezone.utc)
    if policy is None:
        policy = HostCapabilityPolicy(
            host_id=host.id,
            capability_id=cap_id,
            target_state=target_state,
            allowed_usb_ports=norm_ports,
            allowed_egresses=norm_egresses,
            usbnet_max_devices=norm_max_devices,
            egress_profiles=norm_profiles,
            policy_version=1,
            updated_by=updated_by,
            updated_at=now,
            target_digest=target_digest,
            target_version=spec.target_version,
            missing_items=[],
        )
        db.add(policy)
    else:
        if (
            target_digest != policy.current_digest
            and _is_policy_converged_for_prechange_snapshot(host, policy)
            and not _has_rollback_snapshot_for_current_digest(policy)
        ):
            prechange_snapshot = capture_rollback_snapshot(
                host, policy, action_label="policy_update"
            )
            policy.rollback_snapshot = prechange_snapshot
            policy.rollback_snapshot_digest = _compute_rollback_snapshot_digest(
                prechange_snapshot
            )
        policy.target_state = target_state
        policy.allowed_usb_ports = norm_ports
        policy.allowed_egresses = norm_egresses
        policy.usbnet_max_devices = norm_max_devices
        policy.egress_profiles = norm_profiles
        policy.policy_version = int(policy.policy_version or 0) + 1
        policy.updated_by = updated_by
        policy.updated_at = now
        policy.target_digest = target_digest
        policy.target_version = spec.target_version

    reported = cap_id in set(host.agent_capabilities or [])
    if target_state == "unconfigured":
        policy.convergence_stage = "unconfigured"
        policy.missing_items = []
        policy.last_error = None
    elif target_state == "enabled":
        if reported and policy.current_digest and policy.current_digest == target_digest:
            policy.convergence_stage = "ready"
            policy.missing_items = []
            policy.last_error = None
        else:
            policy.convergence_stage = "missing"
            policy.missing_items = ["convergence_required"]
            policy.last_error = None
    elif target_state == "disabled":
        if reported:
            policy.convergence_stage = "conflict"
            policy.missing_items = [f"policy_conflict:{cap_id}_still_active"]
            policy.last_error = f"{cap_id} still active on host while policy is disabled"
        elif (
            policy.convergence_stage == "disabled_by_policy"
            and policy.current_digest == target_digest
        ):
            policy.convergence_stage = "disabled_by_policy"
            policy.missing_items = []
            policy.last_error = None
        else:
            policy.convergence_stage = "pending_converge"
            policy.missing_items = ["disable_convergence_required"]
            policy.last_error = None

    record_audit(
        db,
        action="update_host_capability_policy",
        resource_type="host",
        resource_id=host.id,
        details={
            "host_id": host.id,
            "capability_id": cap_id,
            "prior_state": prior_state,
            "target_state": target_state,
            "policy_version": policy.policy_version,
            "allowed_usb_ports": norm_ports,
            "allowed_egresses": norm_egresses,
            "usbnet_max_devices": norm_max_devices,
            "verify_pubkey_configured": verify_pubkey is not None,
        },
        user_id=actor_id,
        username=updated_by,
        request=request,
    )
    db.commit()
    db.refresh(policy)
    return _serialize_capability_status(
        host,
        cap_id,
        policy,
        verify_pubkey_configured=verify_pubkey is not None,
    )


@dataclass
class CapabilityEvaluationPlan:
    capability_status: str
    needs_converge: bool
    converge_targets: list[str]
    capability_outcomes: dict[str, dict[str, Any]]
    active_console_run_id: Optional[str] = None


def evaluate_host_capabilities_plan(
    db: Session,
    host: Host,
    *,
    requested_capabilities: Optional[Iterable[str]] = None,
    explicit_request: bool = False,
) -> CapabilityEvaluationPlan:
    """Evaluate target states vs reported capabilities for hot-update or converge."""
    if requested_capabilities is not None:
        targets = []
        seen: set[str] = set()
        for cid in requested_capabilities:
            get_capability_spec(cid)
            if cid not in seen:
                seen.add(cid)
                targets.append(cid)
    else:
        targets = list(HOST_CAPABILITIES)

    rows = _policy_rows_by_cap(db, host.id)
    reported = set(host.agent_capabilities or [])
    verify_pubkey = resolve_control_plane_verify_pubkey(required=False)
    active_cid = get_active_capability_console_id(host.id)

    outcomes: dict[str, dict[str, Any]] = {}
    converge_targets: list[str] = []
    has_enabled_ready = False
    has_disabled_ready = False
    has_pending_verify = False
    has_blocked = False
    has_in_progress = False

    for cap_id in targets:
        policy = rows.get(cap_id)
        target_state = policy.target_state if policy is not None else "unconfigured"

        if target_state == "unconfigured":
            if explicit_request and cap_id == FLASH:
                # Explicit request for flash on an unconfigured host schedules flash convergence.
                converge_targets.append(cap_id)
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "enabled",
                    "status": "pending_converge",
                    "error_code": None,
                    "missing_items": [],
                    "message": "flash prerequisites queued for convergence",
                }
            elif explicit_request and cap_id == USB_NET:
                has_blocked = True
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "unconfigured",
                    "status": "blocked",
                    "error_code": "MISSING_POLICY",
                    "missing_items": ["target_state", "allowed_usb_ports", "usbnet_max_devices"],
                    "message": "usb_net policy is unconfigured",
                }
            else:
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "unconfigured",
                    "status": "converged",
                    "error_code": None,
                    "missing_items": [],
                    "message": "unconfigured (no-op)",
                }
            continue

        if policy is not None and policy.convergence_stage == "in_progress" and active_cid:
            has_in_progress = True
            outcomes[cap_id] = {
                "capability_id": cap_id,
                "target_state": target_state,
                "status": "in_progress",
                "error_code": None,
                "missing_items": [],
                "message": "convergence in progress",
            }
            continue

        if target_state == "enabled":
            if _policy_is_legacy_backfill_ready(host, policy) or (
                policy is not None
                and policy.convergence_stage == "ready"
                and cap_id in reported
                and (not policy.target_digest or policy.target_digest == policy.current_digest)
            ):
                has_enabled_ready = True
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "enabled",
                    "status": "converged",
                    "error_code": None,
                    "missing_items": [],
                    "message": "ready",
                }
                continue

            if (
                not explicit_request
                and policy is not None
                and policy.convergence_stage == "pending_verify"
            ):
                has_pending_verify = True
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "enabled",
                    "status": "pending_verify",
                    "error_code": "PENDING_HEARTBEAT_VERIFY",
                    "missing_items": list(policy.missing_items or ["heartbeat_verify"]),
                    "message": "awaiting post-convergence heartbeat confirmation",
                }
                continue

            if cap_id == USB_NET:
                missing, err_code = _usbnet_policy_missing_items(
                    policy, verify_pubkey=verify_pubkey
                )
                if missing:
                    has_blocked = True
                    outcomes[cap_id] = {
                        "capability_id": cap_id,
                        "target_state": "enabled",
                        "status": "blocked",
                        "error_code": err_code,
                        "missing_items": missing,
                        "message": f"usb_net blocked: {', '.join(missing)}",
                    }
                    continue

            converge_targets.append(cap_id)
            outcomes[cap_id] = {
                "capability_id": cap_id,
                "target_state": "enabled",
                "status": "pending_converge",
                "error_code": None,
                "missing_items": list(policy.missing_items or []) if policy else [],
                "message": f"{cap_id} queued for convergence",
            }
            continue

        if target_state == "disabled":
            if (
                policy is not None
                and policy.convergence_stage == "disabled_by_policy"
                and cap_id not in reported
            ):
                has_disabled_ready = True
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "disabled",
                    "status": "disabled_by_policy",
                    "error_code": None,
                    "missing_items": [],
                    "message": "disabled by policy",
                }
                continue
            if (
                not explicit_request
                and policy is not None
                and policy.convergence_stage == "pending_verify"
                and cap_id not in reported
            ):
                has_pending_verify = True
                outcomes[cap_id] = {
                    "capability_id": cap_id,
                    "target_state": "disabled",
                    "status": "pending_verify",
                    "error_code": "PENDING_HEARTBEAT_VERIFY",
                    "missing_items": ["heartbeat_verify"],
                    "message": "awaiting post-disable heartbeat confirmation",
                }
                continue
            converge_targets.append(cap_id)
            outcomes[cap_id] = {
                "capability_id": cap_id,
                "target_state": "disabled",
                "status": "pending_converge",
                "error_code": None,
                "missing_items": list(policy.missing_items or []) if policy else [],
                "message": f"{cap_id} disable convergence required",
            }

    if has_in_progress:
        overall = "in_progress"
    elif converge_targets:
        overall = "partial_failed" if has_blocked else "in_progress"
    elif has_blocked:
        overall = "partial_failed" if (has_enabled_ready or has_disabled_ready) else "blocked"
    elif has_pending_verify:
        overall = "pending_verify"
    elif has_disabled_ready and not has_enabled_ready:
        overall = "disabled_by_policy"
    else:
        overall = "converged"

    return CapabilityEvaluationPlan(
        capability_status=overall,
        needs_converge=bool(converge_targets),
        converge_targets=converge_targets,
        capability_outcomes=outcomes,
        active_console_run_id=active_cid,
    )


def check_management_credentials(
    host: Host,
    *,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> tuple[bool, list[str], int, str]:
    """Check control-plane Ansible tools & target host SSH credentials (ADR-0071 §3.3).

    Returns ``(ok, missing_items, suggested_http_status, message)``.
    """
    which_lookup = which_fn or shutil.which
    missing_tools = [cmd for cmd in ("ansible-playbook", "sshpass") if not which_lookup(cmd)]
    if missing_tools:
        return (
            False,
            missing_tools,
            501,
            (
                f"缺少管理通道依赖：{', '.join(missing_tools)}。"
                "控制面请安装：apt install ansible-core sshpass。"
            ),
        )
    if not host.ip:
        return False, ["host_ip"], 400, "Host has no IP address configured"
    try:
        creds, _migrated = resolve_host_ssh_credentials(
            host, inventory_lookup=_resolve_ssh_creds
        )
    except SshSecurityConfigError as exc:
        return False, ["ssh_credentials"], 400, f"SSH credentials error: {exc}"
    if not creds.password and not creds.key_path:
        return (
            False,
            ["ssh_credentials"],
            400,
            "Host has no SSH credentials configured (password or key_path required)",
        )
    return True, [], 200, "ok"


_REMOTE_USBNET_IDLE_STRUCTURED_PROBE = get_remote_usbnet_probe_source()


def verify_usbnet_host_idle_readonly(
    host: Host,
    *,
    ssh_client_factory: Callable[..., Any] = create_ssh_client,
) -> dict[str, Any]:
    """Three-branch fail-closed readonly check (ADR-0071 v1.1 §4.2 bullet 3).

    Returns a dict with ``status`` in ``{"idle", "residual_detected", "probe_failed"}``,
    ``reason``, ``residuals``, ``facility_state``, ``standby_bridges`` and
    ``standby_egresses``. Never interprets a probe error as idle.
    """
    if not host.ip:
        return {"status": "probe_failed", "reason": "missing_host_ip", "residuals": []}
    try:
        creds, _migrated = resolve_host_ssh_credentials(
            host, inventory_lookup=_resolve_ssh_creds
        )
    except SshSecurityConfigError as exc:
        return {
            "status": "probe_failed",
            "reason": f"ssh_security_config_error:{exc}",
            "residuals": [],
        }
    if not creds.password and not creds.key_path:
        return {"status": "probe_failed", "reason": "missing_ssh_credentials", "residuals": []}

    cmd = build_remote_usbnet_probe_cmd(mode="structured")
    client = None
    try:
        client = ssh_client_factory(
            hostname=host.ip,
            port=host.ssh_port or 22,
            username=creds.user,
            password=creds.password,
            key_path=creds.key_path,
            known_hosts_path=creds.known_hosts_path,
            timeout=5,
        )
        _stdin, stdout, _stderr = client.exec_command(cmd, timeout=10)
        rc = stdout.channel.recv_exit_status()
        out_text = stdout.read().decode("utf-8", errors="replace").strip()
        if rc != 0 or not out_text:
            return {
                "status": "probe_failed",
                "reason": f"remote_probe_exit:{rc}",
                "residuals": [],
            }
        parsed = json.loads(out_text.splitlines()[-1])
        if not isinstance(parsed, dict) or parsed.get("status") not in (
            "idle",
            "residual_detected",
            "probe_failed",
        ):
            return {
                "status": "probe_failed",
                "reason": "remote_probe_malformed_output",
                "residuals": [],
            }
        out: dict[str, Any] = {
            "status": str(parsed["status"]),
            "reason": str(parsed.get("reason") or ""),
            "residuals": list(parsed.get("residuals") or []),
        }
        if "facility_state" in parsed:
            out["facility_state"] = str(parsed["facility_state"])
        if "standby_bridges" in parsed:
            out["standby_bridges"] = list(parsed.get("standby_bridges") or [])
        if "standby_egresses" in parsed:
            out["standby_egresses"] = list(parsed.get("standby_egresses") or [])
        return out
    except Exception as exc:
        return {
            "status": "probe_failed",
            "reason": f"remote_probe_exception:{type(exc).__name__}",
            "residuals": [],
        }
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def validate_wrapper_rollback_safety(
    target_wrapper_capabilities: Optional[Iterable[str]],
) -> None:
    """Block wrapper downgrade below running agent-code minimum capabilities (ADR-0071 §6.5)."""
    if target_wrapper_capabilities is None:
        return
    target_set = {str(item).strip() for item in target_wrapper_capabilities if str(item).strip()}
    required = set(required_priv_wrapper_capabilities())
    missing = sorted(required - target_set)
    if missing:
        raise CapabilityServiceError(
            409,
            "WRAPPER_DOWNGRADE_BLOCKED",
            (
                "Refusing rollback: target stp-agent-priv wrapper lacks capabilities "
                f"required by current agent-code: {', '.join(missing)}"
            ),
            missing_items=missing,
        )


def capture_rollback_snapshot(
    host: Host,
    policy: HostCapabilityPolicy,
    *,
    action_label: str = "converge",
) -> dict[str, Any]:
    """Build a pre-change configuration snapshot without uninstalling shared packages."""
    cap_id = policy.capability_id
    if cap_id == USB_NET:
        was_enabled = bool(
            policy.current_digest
            and USB_NET in set(host.agent_capabilities or [])
        ) or (
            policy.convergence_stage == "ready"
            and USB_NET in set(host.agent_capabilities or [])
        )
        return {
            "capability_id": USB_NET,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "captured_for": action_label,
            "usbnet_enabled": was_enabled,
            "stp_usb_net_enabled_env": "true" if was_enabled else "false",
            "allowed_usb_ports": list(policy.allowed_usb_ports or []),
            "allowed_egresses": list(policy.allowed_egresses or ["direct"]),
            "usbnet_max_devices": policy.usbnet_max_devices or 8,
            "egress_profiles": copy.deepcopy(policy.egress_profiles)
            if isinstance(policy.egress_profiles, dict) and policy.egress_profiles
            else {"direct": dict(_DEFAULT_DIRECT_EGRESS_PROFILE)},
            "previous_digest": policy.current_digest,
            "previous_version": policy.current_version,
            "wrapper_capabilities": sorted(
                set(required_priv_wrapper_capabilities())
                | set(CAPABILITY_REGISTRY[USB_NET].required_priv_capabilities)
            ),
        }
    return {
        "capability_id": cap_id,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "captured_for": action_label,
        "previous_digest": policy.current_digest,
        "previous_version": policy.current_version,
        "wrapper_capabilities": sorted(
            set(required_priv_wrapper_capabilities())
            | set(CAPABILITY_REGISTRY[FLASH].required_priv_capabilities)
        ),
    }


def _compute_rollback_snapshot_digest(snapshot: dict[str, Any]) -> str:
    snap_raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(snap_raw).hexdigest()}"


def _has_rollback_snapshot_for_current_digest(policy: HostCapabilityPolicy) -> bool:
    """Return True when ``policy.rollback_snapshot`` already captures ``policy.current_digest``."""
    if not policy.current_digest:
        return False
    snap = policy.rollback_snapshot
    if not isinstance(snap, dict) or not snap:
        return False
    snap_cap = snap.get("capability_id")
    if snap_cap is not None and snap_cap != policy.capability_id:
        return False
    return snap.get("previous_digest") == policy.current_digest


def _is_policy_converged_for_prechange_snapshot(
    host: Host,
    policy: HostCapabilityPolicy,
) -> bool:
    """Return True when ``policy`` fields reflect an actively converged host state."""
    if not policy.current_digest:
        return False
    if policy.target_digest is not None and policy.target_digest != policy.current_digest:
        return False
    reported = set(host.agent_capabilities or [])
    if policy.target_state == "enabled":
        return (
            policy.convergence_stage == "ready"
            and policy.capability_id in reported
        )
    if policy.target_state == "disabled":
        return (
            policy.convergence_stage == "disabled_by_policy"
            and policy.capability_id not in reported
        )
    return False


def get_active_capability_console_id(host_id: str) -> Optional[str]:
    return active_runconsole_id(_ACTIVE_LOCK, _ACTIVE_CONSOLE_BY_HOST, host_id)


def clear_active_capability_console(host_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_CONSOLE_BY_HOST.pop(host_id, None)


def capability_outcome_snapshot(console_run_id: str) -> dict[str, Any]:
    console = RunConsole.instance()
    state = console.status(console_run_id)
    log_path = str(console.log_file_path(console_run_id))
    if state is None:
        return {"found": False, "status": None, "exit_code": None, "log_path": log_path}
    return {
        "found": True,
        "status": state.get("status"),
        "exit_code": state.get("exit_code"),
        "log_path": log_path,
    }


def _build_ansible_inventory_file(
    *,
    ansible_dir: Path,
    ip: str,
    port: int,
    creds: Any,
) -> str:
    """Build a 0600 JSON inventory so numeric or special-char passwords stay strings.

    Ansible 2.19's INI inventory parser coerces pure-digit values (even single-quoted)
    to ``_AnsibleTaggedInt``, which breaks ``| length`` filters and can misparse spaces
    or ``#`` in passwords. JSON inventory preserves exact string types while still
    loading ``group_vars/linux_hosts.yml``.
    """
    host_vars: dict[str, Any] = {
        "ansible_host": str(ip),
        "ansible_port": int(port),
        "ansible_user": str(creds.user),
    }
    if creds.password:
        pw = str(creds.password)
        host_vars["ansible_password"] = pw
        host_vars["ansible_become_password"] = pw
    if creds.key_path:
        host_vars["ansible_ssh_private_key_file"] = str(creds.key_path)

    inventory_doc = {
        "linux_hosts": {
            "hosts": {
                str(ip): host_vars,
            }
        }
    }
    inv_fd, inv_path = tempfile.mkstemp(
        prefix=".stp-cap-inv-", suffix=".json", dir=str(ansible_dir), text=True
    )
    try:
        with os.fdopen(inv_fd, "w", encoding="utf-8") as fh:
            json.dump(inventory_doc, fh, ensure_ascii=False)
            fh.write("\n")
    except BaseException:
        _unlink_quietly(inv_path)
        raise
    return inv_path


def _build_extra_vars_file(*, ansible_dir: Path, extra_vars: dict[str, Any]) -> str:
    ev_fd, ev_path = tempfile.mkstemp(
        prefix=".stp-cap-vars-", suffix=".json", dir=str(ansible_dir), text=True
    )
    try:
        with os.fdopen(ev_fd, "w", encoding="utf-8") as fh:
            json.dump(extra_vars, fh, ensure_ascii=False)
    except BaseException:
        _unlink_quietly(ev_path)
        raise
    return ev_path


def _unlink_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def prepare_capability_converge(
    host_id: str,
    *,
    capabilities: list[str],
    action: str = "converge",
    rollback_snapshot: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Resolve SSH creds and build ``converge_host_capabilities.yml`` command."""
    db = _core_database.SessionLocal()
    try:
        host = db.get(Host, host_id)
        if not host:
            return {"ok": False, "code": "HOST_NOT_FOUND", "message": f"host {host_id} not found"}
        creds_ok, missing_items, http_status, msg = check_management_credentials(host)
        if not creds_ok:
            return {
                "ok": False,
                "code": "MISSING_MANAGEMENT_CREDS",
                "http_status": http_status,
                "missing_items": missing_items,
                "message": msg,
            }
        ip = host.ip or ""
        port = host.ssh_port or 22
        creds, _migrated = resolve_host_ssh_credentials(
            host, inventory_lookup=_resolve_ssh_creds
        )
        rows = _policy_rows_by_cap(db, host_id)
        usb_policy = rows.get(USB_NET)

        want_flash = FLASH in capabilities
        want_usbnet = USB_NET in capabilities

        usbnet_enabled = False
        usbnet_pubkey = ""
        usbnet_ports: list[str] = []
        usbnet_egresses: list[str] = ["direct"]
        usbnet_max_dev = 8
        usbnet_profiles: dict[str, Any] = {"direct": dict(_DEFAULT_DIRECT_EGRESS_PROFILE)}

        if want_usbnet:
            if action == "rollback":
                if rollback_snapshot is None:
                    raise CapabilityServiceError(
                        409,
                        "NO_ROLLBACK_SNAPSHOT",
                        f"No rollback snapshot available for {host_id}/{USB_NET}",
                    )
                usbnet_enabled = bool(rollback_snapshot.get("usbnet_enabled", False))
                raw_ports = rollback_snapshot.get("allowed_usb_ports")
                if usbnet_enabled:
                    if raw_ports is not None and not isinstance(raw_ports, (list, tuple)):
                        raise CapabilityServiceError(
                            422,
                            "INVALID_USB_PORT",
                            "rollback snapshot allowed_usb_ports must be a list of USB port paths",
                            missing_items=["allowed_usb_ports"],
                        )
                    usbnet_ports = _normalize_usb_ports(raw_ports)
                    if not usbnet_ports:
                        raise CapabilityServiceError(
                            422,
                            "MISSING_POLICY",
                            (
                                "Cannot roll back usb_net to enabled state: rollback snapshot has no "
                                "allowed_usb_ports (e.g. legacy B17-U1 backfilled host); "
                                "configure explicit allowed_usb_ports and converge instead"
                            ),
                            missing_items=["allowed_usb_ports"],
                        )
                else:
                    usbnet_ports = (
                        list(raw_ports) if isinstance(raw_ports, (list, tuple)) else []
                    )
                usbnet_egresses = _normalize_egresses(
                    rollback_snapshot.get("allowed_egresses") or ["direct"]
                )
                raw_max_dev = rollback_snapshot.get("usbnet_max_devices")
                if usbnet_enabled:
                    if raw_max_dev is None:
                        usbnet_max_dev = 8
                    elif isinstance(raw_max_dev, bool):
                        raise CapabilityServiceError(
                            422,
                            "INVALID_USBNET_MAX_DEVICES",
                            "rollback snapshot usbnet_max_devices must be between 1 and 32",
                            missing_items=["usbnet_max_devices"],
                        )
                    else:
                        try:
                            usbnet_max_dev = int(raw_max_dev)
                        except (TypeError, ValueError) as exc:
                            raise CapabilityServiceError(
                                422,
                                "INVALID_USBNET_MAX_DEVICES",
                                "rollback snapshot usbnet_max_devices must be between 1 and 32",
                                missing_items=["usbnet_max_devices"],
                            ) from exc
                        if not (1 <= usbnet_max_dev <= 32):
                            raise CapabilityServiceError(
                                422,
                                "INVALID_USBNET_MAX_DEVICES",
                                "rollback snapshot usbnet_max_devices must be between 1 and 32",
                                missing_items=["usbnet_max_devices"],
                            )
                else:
                    if isinstance(raw_max_dev, bool):
                        parsed_max = 8
                    else:
                        try:
                            parsed_max = int(raw_max_dev or 8)
                        except (TypeError, ValueError):
                            parsed_max = 8
                    usbnet_max_dev = parsed_max if 1 <= parsed_max <= 32 else 8
                snap_profiles = rollback_snapshot.get("egress_profiles")
                if usbnet_enabled or (isinstance(snap_profiles, dict) and snap_profiles):
                    usbnet_profiles = _resolve_effective_egress_profiles(
                        snap_profiles,
                        allowed_egresses=usbnet_egresses,
                        require_allowed_coverage=usbnet_enabled,
                        allow_legacy_direct_unwrap=True,
                    )
                if usbnet_enabled:
                    usbnet_pubkey = resolve_control_plane_verify_pubkey(required=True) or ""
            else:
                usbnet_enabled = bool(usb_policy and usb_policy.target_state == "enabled")
                if usbnet_enabled and usb_policy is not None:
                    usbnet_pubkey = resolve_control_plane_verify_pubkey(required=True) or ""
                    missing, err_code = _usbnet_policy_missing_items(
                        usb_policy, verify_pubkey=usbnet_pubkey
                    )
                    if missing:
                        return {
                            "ok": False,
                            "code": err_code or "MISSING_POLICY",
                            "missing_items": missing,
                            "message": f"usb_net missing required policy: {', '.join(missing)}",
                        }
                    usbnet_ports = list(usb_policy.allowed_usb_ports or [])
                    usbnet_egresses = _normalize_egresses(
                        usb_policy.allowed_egresses or ["direct"]
                    )
                    usbnet_max_dev = int(usb_policy.usbnet_max_devices or 8)
                    usbnet_profiles = _resolve_effective_egress_profiles(
                        usb_policy.egress_profiles,
                        allowed_egresses=usbnet_egresses,
                        require_allowed_coverage=True,
                    )
    except CapabilityServiceError as exc:
        return {
            "ok": False,
            "code": exc.code,
            "http_status": exc.status_code,
            "missing_items": exc.missing_items,
            "message": exc.message,
        }
    finally:
        db.close()

    ansible_dir = _repo_root() / "tools" / "ansible"
    playbook = ansible_dir / "playbooks" / "converge_host_capabilities.yml"
    ansible_cfg = ansible_dir / "ansible.cfg"
    if not playbook.exists():
        return {"ok": False, "code": "PLAYBOOK_MISSING", "message": f"playbook missing: {playbook}"}

    inv_path = _build_ansible_inventory_file(
        ansible_dir=ansible_dir, ip=ip, port=port, creds=creds
    )
    created_paths: list[str] = [inv_path]
    try:
        extra_vars = {
            "agent_host_id": host_id,
            "agent_install_dir": REMOTE_INSTALL_DIR_DEFAULT,
            "agent_cap_action": action,
            "agent_ensure_flash_prereqs": want_flash,
            "agent_configure_usbnet": want_usbnet,
            "agent_usbnet_enabled": usbnet_enabled,
            "agent_usbnet_verify_pubkey": usbnet_pubkey,
            "agent_usbnet_allowed_usb_ports": usbnet_ports,
            "agent_usbnet_allowed_egresses": usbnet_egresses,
            "agent_usbnet_max_devices": usbnet_max_dev,
            "agent_usbnet_egress_profiles": usbnet_profiles,
            "agent_usbnet_env_value": "true" if usbnet_enabled else "false",
        }
        ev_path = _build_extra_vars_file(ansible_dir=ansible_dir, extra_vars=extra_vars)
        created_paths.append(ev_path)
    except BaseException:
        for p in created_paths:
            _unlink_quietly(p)
        raise

    env = dict(os.environ)
    if ansible_cfg.exists():
        env["ANSIBLE_CONFIG"] = str(ansible_cfg)
    env["ANSIBLE_NO_LOG"] = "true"

    cmd = [
        "ansible-playbook",
        str(playbook),
        "-i",
        inv_path,
        "--limit",
        ip,
        "-e",
        f"@{ev_path}",
    ]

    def cleanup() -> None:
        for p in created_paths:
            _unlink_quietly(p)

    return {
        "ok": True,
        "host_id": host_id,
        "ip": ip,
        "cmd": cmd,
        "env": env,
        "cwd": str(ansible_dir),
        "cleanup": cleanup,
        "cmd_line": " ".join(shlex.quote(c) for c in cmd),
    }


def _detect_missing_creds_in_log(log_path: Optional[str]) -> bool:
    if not log_path:
        return False
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    markers = (
        "STP_MISSING_MANAGEMENT_CREDS",
        "Missing sudo password",
        "Incorrect sudo password",
    )
    return any(m in text for m in markers)


def _persist_capability_run_outcome(
    host_id: str,
    *,
    capabilities: list[str],
    action: str,
    run: Any,
    initiated_by: Optional[str],
    compat_flash_audit: bool = False,
) -> None:
    try:
        status = getattr(run, "status", None)
        exit_code = getattr(run, "exit_code", None)
        run_id = getattr(run, "run_id", None)
        ok = status == "SUCCESS"
        log_path = str(RunConsole.instance().log_file_path(run_id)) if run_id else None
        creds_failed = (not ok) and _detect_missing_creds_in_log(log_path)

        db = _core_database.SessionLocal()
        try:
            host = db.get(Host, host_id)
            now = datetime.now(timezone.utc)
            rows = _policy_rows_by_cap(db, host_id)

            for cap_id in capabilities:
                policy = rows.get(cap_id)
                if policy is None:
                    continue
                if action == "rollback":
                    if ok:
                        snap = (
                            policy.rollback_snapshot
                            if isinstance(policy.rollback_snapshot, dict)
                            else {}
                        )
                        policy.current_digest = snap.get("previous_digest")
                        policy.current_version = snap.get("previous_version")
                        policy.last_converged_at = now
                        policy.last_error = None
                        policy.missing_items = []
                        if cap_id == USB_NET:
                            snap_enabled = bool(snap.get("usbnet_enabled", False))
                            if snap_enabled:
                                # Restoring an enabled snapshot (e.g. disabled -> enabled rollback):
                                # sync DB policy fields & target_state="enabled" so heartbeat
                                # confirms straight to "ready" instead of flagging "conflict".
                                restored_ports = list(
                                    snap.get("allowed_usb_ports")
                                    or policy.allowed_usb_ports
                                    or []
                                )
                                restored_egresses = list(
                                    snap.get("allowed_egresses")
                                    or policy.allowed_egresses
                                    or ["direct"]
                                )
                                restored_max = int(
                                    snap.get("usbnet_max_devices")
                                    or policy.usbnet_max_devices
                                    or 8
                                )
                                raw_snap_profiles = snap.get("egress_profiles")
                                restored_profiles: Optional[dict[str, Any]] = None
                                try:
                                    restored_profiles = _resolve_effective_egress_profiles(
                                        raw_snap_profiles,
                                        allowed_egresses=restored_egresses,
                                        require_allowed_coverage=True,
                                        allow_legacy_direct_unwrap=True,
                                    )
                                except CapabilityServiceError:
                                    if isinstance(raw_snap_profiles, dict) and raw_snap_profiles:
                                        restored_profiles = (
                                            {"direct": dict(raw_snap_profiles)}
                                            if "bridge" in raw_snap_profiles
                                            and "direct" not in raw_snap_profiles
                                            else dict(raw_snap_profiles)
                                        )
                                    else:
                                        restored_profiles = {
                                            "direct": dict(_DEFAULT_DIRECT_EGRESS_PROFILE)
                                        }

                                policy.target_state = "enabled"
                                policy.allowed_usb_ports = restored_ports
                                policy.allowed_egresses = restored_egresses
                                policy.usbnet_max_devices = restored_max
                                policy.egress_profiles = restored_profiles
                                verify_pubkey = resolve_control_plane_verify_pubkey(required=False)
                                policy.target_digest = compute_capability_target_digest(
                                    USB_NET,
                                    target_state="enabled",
                                    allowed_usb_ports=restored_ports,
                                    allowed_egresses=restored_egresses,
                                    usbnet_max_devices=restored_max,
                                    egress_profiles=restored_profiles,
                                    verify_pubkey=verify_pubkey,
                                )
                                policy.target_version = CAPABILITY_REGISTRY[USB_NET].target_version
                                policy.policy_version = int(policy.policy_version or 0) + 1
                                policy.updated_by = initiated_by
                                policy.missing_items = ["heartbeat_verify"]
                                policy.convergence_stage = "pending_verify"
                            elif policy.target_state == "disabled":
                                policy.convergence_stage = "pending_verify"
                            else:
                                policy.convergence_stage = "rolled_back"
                        else:
                            policy.convergence_stage = "pending_verify"
                    else:
                        policy.convergence_stage = "manual_required"
                        policy.last_error = (
                            f"rollback {status or 'FAILED'} (rc={exit_code}); manual verification required"
                        )
                else:
                    if ok:
                        policy.last_converged_at = now
                        policy.last_error = None
                        policy.missing_items = ["heartbeat_verify"]
                        policy.convergence_stage = "pending_verify"
                    else:
                        policy.convergence_stage = "blocked" if creds_failed else "failed"
                        if creds_failed:
                            policy.missing_items = ["become_nopasswd_required"]
                            policy.last_error = "MISSING_MANAGEMENT_CREDS: become sudo failed"
                        else:
                            policy.last_error = f"converge {status or 'FAILED'} (rc={exit_code})"
                policy.updated_at = now

            audit_action = "ensure_flash_prereqs" if compat_flash_audit else "host_capability_converge"
            record_audit(
                db,
                action=audit_action,
                resource_type="host",
                resource_id=host_id,
                details={
                    "host_id": host_id,
                    "ip": host.ip if host else None,
                    "action": action,
                    "capabilities": list(capabilities),
                    "ok": ok,
                    "rc": exit_code,
                    "console_status": status,
                    "log_path": log_path,
                    "console_run_id": run_id,
                    "message": "ok" if ok else f"console {status}",
                    "initiated_by": initiated_by,
                },
                username=initiated_by,
            )
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.warning(
            "host_capability_outcome_persist_failed host=%s", host_id, exc_info=True
        )


def _mark_policies_in_progress(
    db: Session,
    host: Host,
    *,
    capabilities: list[str],
    action: str,
    initiated_by: Optional[str],
    upsert_missing: bool = True,
) -> None:
    """Upsert missing rows when explicitly converging and mark targets ``in_progress``."""
    now = datetime.now(timezone.utc)
    rows = _policy_rows_by_cap(db, host.id)
    verify_pubkey = resolve_control_plane_verify_pubkey(required=False)

    for cap_id in capabilities:
        spec = get_capability_spec(cap_id)
        policy = rows.get(cap_id)
        if policy is None:
            if not upsert_missing:
                continue
            # First write / explicit converge upsert (ADR-0071 / #4392 §1)
            target_state = "enabled"
            target_digest = compute_capability_target_digest(
                cap_id, target_state=target_state, verify_pubkey=verify_pubkey
            )
            policy = HostCapabilityPolicy(
                host_id=host.id,
                capability_id=cap_id,
                target_state=target_state,
                policy_version=1,
                updated_by=initiated_by,
                updated_at=now,
                target_digest=target_digest,
                target_version=spec.target_version,
                missing_items=[],
            )
            db.add(policy)
            rows[cap_id] = policy
        elif policy.target_state == "unconfigured" and action == "converge":
            policy.target_state = "enabled"
            policy.policy_version = int(policy.policy_version or 0) + 1
            policy.updated_by = initiated_by
            policy.updated_at = now
            policy.target_digest = compute_capability_target_digest(
                cap_id, target_state="enabled", verify_pubkey=verify_pubkey
            )
            policy.target_version = spec.target_version

        if action == "converge":
            if not _has_rollback_snapshot_for_current_digest(policy):
                snapshot = capture_rollback_snapshot(host, policy, action_label="converge")
                policy.rollback_snapshot = snapshot
                policy.rollback_snapshot_digest = _compute_rollback_snapshot_digest(snapshot)

        policy.convergence_stage = "in_progress"
        policy.last_error = None
        policy.updated_at = now
    db.commit()


_POLICY_PROGRESS_SNAPSHOT_FIELDS = (
    "target_state",
    "policy_version",
    "updated_by",
    "updated_at",
    "target_digest",
    "target_version",
    "rollback_snapshot",
    "rollback_snapshot_digest",
    "convergence_stage",
    "last_error",
)


def _capture_policy_progress_snapshot(
    db: Session,
    host_id: str,
    *,
    capabilities: list[str],
) -> dict[str, Optional[dict[str, Any]]]:
    """Capture targeted policy state before ``_mark_policies_in_progress`` (#4606-2)."""
    rows = _policy_rows_by_cap(db, host_id)
    snapshot: dict[str, Optional[dict[str, Any]]] = {}
    for cap_id in capabilities:
        policy = rows.get(cap_id)
        if policy is None:
            snapshot[cap_id] = None
            continue
        snapshot[cap_id] = {
            field: copy.deepcopy(getattr(policy, field))
            for field in _POLICY_PROGRESS_SNAPSHOT_FIELDS
        }
    return snapshot


def _restore_policy_progress_snapshot(
    host_id: str,
    snapshot: Optional[dict[str, Optional[dict[str, Any]]]],
) -> None:
    """Restore pre-mark policy state after ``RunConsole.start`` fails (#4606-2)."""
    if snapshot is None:
        return
    db = _core_database.SessionLocal()
    try:
        host = db.get(Host, host_id)
        if host is None:
            return
        rows = _policy_rows_by_cap(db, host_id)
        for cap_id, prev in snapshot.items():
            policy = rows.get(cap_id)
            if policy is None:
                continue
            if prev is None:
                db.delete(policy)
                continue
            for field, value in prev.items():
                setattr(policy, field, value)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning(
            "capability_progress_rollback_failed host=%s", host_id, exc_info=True
        )
    finally:
        db.close()


def start_capability_runconsole(
    host_id: str,
    *,
    capabilities: list[str],
    action: str = "converge",
    initiated_by: Optional[str] = None,
    gate_holder: Optional[str] = None,
    prepare_fn: Optional[Callable[[str], dict[str, Any]]] = None,
    compat_flash_audit: bool = False,
    rollback_snapshot: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Start unified RunConsole convergence/rollback bound to ``host_upgrade_gate``."""
    if prepare_fn is not None:
        prep = prepare_fn(host_id)
    else:
        prep = prepare_capability_converge(
            host_id,
            capabilities=capabilities,
            action=action,
            rollback_snapshot=rollback_snapshot,
        )
    if not prep.get("ok"):
        return {
            "ok": False,
            "code": prep.get("code"),
            "http_status": prep.get("http_status", 400),
            "missing_items": prep.get("missing_items") or [],
            "message": prep.get("message", "prepare failed"),
        }

    cleanup: Callable[[], None] = prep["cleanup"]

    # Persist snapshot and mark targeted capability rows in_progress before spawning RunConsole.
    # Capture pre-mark state so a failed start rolls convergence_stage back instead of leaving
    # rows permanently stuck in in_progress; any DB exception before handoff must also release
    # the credential-bearing temporary files created by prepare.
    progress_snapshot: Optional[dict[str, Optional[dict[str, Any]]]] = None
    try:
        mark_db = _core_database.SessionLocal()
        try:
            host = mark_db.get(Host, host_id)
            if host is not None:
                progress_snapshot = _capture_policy_progress_snapshot(
                    mark_db, host_id, capabilities=capabilities
                )
                _mark_policies_in_progress(
                    mark_db,
                    host,
                    capabilities=capabilities,
                    action=action,
                    initiated_by=initiated_by,
                    upsert_missing=not compat_flash_audit,
                )
        finally:
            mark_db.close()
    except BaseException:
        cleanup()
        raise

    run_key = f"capabilities:{host_id}"
    label = f"capabilities({','.join(capabilities)}) {prep.get('ip') or host_id}"

    completed = threading.Event()
    started_run_id: list[str] = []

    def on_complete(_run: Any) -> None:
        cleanup()

    def on_after_release(run: Any) -> None:
        try:
            _persist_capability_run_outcome(
                host_id,
                capabilities=capabilities,
                action=action,
                run=run,
                initiated_by=initiated_by,
                compat_flash_audit=compat_flash_audit,
            )
        finally:
            with _ACTIVE_LOCK:
                completed.set()
                _ACTIVE_CONSOLE_BY_HOST.pop(host_id, None)

    try:
        wrapped_on_complete, abort_gate = wrap_runconsole_with_upgrade_gate(
            host_id,
            gate_holder,
            on_complete,
            session_factory=lambda: _core_database.SessionLocal(),
            on_limit=lambda: (
                RunConsole.instance().cancel(started_run_id[0], wait=False)
                if started_run_id
                else None
            ),
            on_after_release=on_after_release,
        )
    except BaseException:
        cleanup()
        _restore_policy_progress_snapshot(host_id, progress_snapshot)
        raise

    try:
        console_run_id = RunConsole.instance().start(
            run_key=run_key,
            cmd=prep["cmd"],
            cwd=prep["cwd"],
            env=prep["env"],
            label=label,
            on_complete=wrapped_on_complete,
        )
    except RunKeyBusyError:
        cleanup()
        abort_gate()
        _restore_policy_progress_snapshot(host_id, progress_snapshot)
        existing = get_active_capability_console_id(host_id)
        busy_msg = (
            "flash prereqs already in progress"
            if compat_flash_audit
            else "capability convergence already in progress"
        )
        return {
            "ok": False,
            "code": "CAPABILITY_CONVERGE_BUSY",
            "message": busy_msg,
            "console_run_id": existing,
        }
    except RunConsoleError as exc:
        cleanup()
        abort_gate()
        _restore_policy_progress_snapshot(host_id, progress_snapshot)
        return {"ok": False, "code": "RUN_CONSOLE_ERROR", "message": str(exc)}
    except BaseException:
        cleanup()
        abort_gate()
        _restore_policy_progress_snapshot(host_id, progress_snapshot)
        raise

    started_run_id.append(console_run_id)
    register_active_runconsole_if_running(
        _ACTIVE_LOCK,
        _ACTIVE_CONSOLE_BY_HOST,
        host_id,
        console_run_id,
        completed,
    )
    log_path = RunConsole.instance().log_file_path(console_run_id)
    try:
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"$ {prep['cmd_line']}\n")
            if initiated_by:
                fh.write(f"# initiated_by={initiated_by}\n")
    except OSError:
        logger.warning("capability_log_header_write_failed run_id=%s", console_run_id)

    return {
        "ok": True,
        "console_run_id": console_run_id,
        "room": f"console:{console_run_id}",
        "message": "ok",
    }


def sync_host_capabilities_from_heartbeat(
    db: Session,
    host: Host,
    *,
    reported_capabilities: Iterable[str],
    now: datetime,
    instance_id: Optional[str],
    reported_max_devices: Optional[int] = None,
) -> None:
    """Persist capability confirmation state on existing HostCapabilityPolicy rows.

    Does NOT auto-create rows for unconfigured capabilities (missing row == unconfigured).
    Does NOT overwrite ``in_progress`` policies while convergence is still running.
    """
    rows = db.execute(
        select(HostCapabilityPolicy).where(HostCapabilityPolicy.host_id == host.id)
    ).scalars().all()
    if not rows:
        return

    reported_set = set(reported_capabilities)
    for policy in rows:
        cap_id = policy.capability_id
        reported = cap_id in reported_set

        if policy.target_state == "unconfigured":
            continue

        if policy.convergence_stage == "in_progress":
            # Never prematurely confirm or fail while RunConsole holds the write window.
            continue

        if policy.target_state == "enabled":
            if reported:
                if policy.convergence_stage == "pending_verify":
                    converged_at = policy.last_converged_at
                    if converged_at is not None and converged_at.tzinfo is None:
                        converged_at = converged_at.replace(tzinfo=timezone.utc)
                    if converged_at is not None and now < converged_at:
                        continue
                    # For usb_net, if max_devices is configured and heartbeat reports a mismatched cap,
                    # only confirm when consistent (or when omitted).
                    if (
                        cap_id == USB_NET
                        and policy.usbnet_max_devices is not None
                        and reported_max_devices is not None
                        and int(reported_max_devices) != int(policy.usbnet_max_devices)
                    ):
                        continue
                    policy.convergence_stage = "ready"
                    policy.current_digest = policy.target_digest
                    policy.current_version = policy.target_version
                    policy.missing_items = []
                    policy.last_error = None
                    policy.confirmed_at = now
                    policy.confirmed_instance_id = instance_id
                    policy.updated_at = now
                elif policy.convergence_stage == "ready":
                    if (
                        policy.target_digest is None
                        or policy.current_digest == policy.target_digest
                    ):
                        policy.confirmed_at = now
                        policy.confirmed_instance_id = instance_id
                        policy.missing_items = []
                        policy.last_error = None
                elif policy.convergence_stage in ("missing", "failed", "conflict"):
                    # If no digest drift remains, accept fresh heartbeat confirmation.
                    if (
                        policy.target_digest is None
                        or policy.current_digest == policy.target_digest
                    ):
                        policy.convergence_stage = "ready"
                        policy.missing_items = []
                        policy.last_error = None
                        policy.confirmed_at = now
                        policy.confirmed_instance_id = instance_id
                        policy.updated_at = now
            else:
                if policy.convergence_stage == "ready":
                    policy.convergence_stage = "missing"
                    policy.missing_items = [f"heartbeat_missing:{cap_id}"]
                    policy.last_error = f"{cap_id} withdrawn from agent heartbeat"
                    policy.updated_at = now
        elif policy.target_state == "disabled":
            # ADR-0071 §3.6 / §6.3: never wait for an enable assertion when disabled.
            if reported:
                policy.convergence_stage = "conflict"
                policy.missing_items = [f"policy_conflict:{cap_id}_still_active"]
                policy.last_error = f"{cap_id} still reported in heartbeat while policy is disabled"
                policy.updated_at = now
            else:
                if policy.convergence_stage == "pending_verify":
                    converged_at = policy.last_converged_at
                    if converged_at is not None and converged_at.tzinfo is None:
                        converged_at = converged_at.replace(tzinfo=timezone.utc)
                    if converged_at is not None and now < converged_at:
                        continue
                    policy.convergence_stage = "disabled_by_policy"
                    policy.current_digest = policy.target_digest
                    policy.current_version = policy.target_version
                    policy.missing_items = []
                    policy.last_error = None
                    policy.confirmed_at = now
                    policy.confirmed_instance_id = instance_id
                    policy.updated_at = now
                elif policy.convergence_stage == "disabled_by_policy":
                    policy.confirmed_at = now
                    policy.confirmed_instance_id = instance_id
