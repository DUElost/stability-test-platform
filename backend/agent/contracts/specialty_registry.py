"""Shared specialty classification & soft-contract registry (ADR-0072 / ADR-0054).

Single source of truth for the 8 canonical stability specialty keys, their
display metadata, default offline tolerance policies, default pipeline
templates, and non-blocking standard prestep soft contracts.

Purity boundary (ADR-0054 D2 / C6):
- Standard library imports only; zero ORM, service, disk, or network I/O.
- Classification metadata here NEVER replaces execution-safety hard gates
  (ADR-0030 suite binding by enabled ``mtbf_*`` steps, ADR-0061 device-return
  teardown shape by enabled init footprint, ADR-0068 segment coverage by
  setup/finish actions).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, Optional

DEFAULT_ABNORMAL_OFFLINE_SECONDS = 1800

_EMPTY_PARAMS: Mapping[str, Any] = MappingProxyType({})


def _empty_params() -> Mapping[str, Any]:
    """Python 3.10/3.11-safe default_factory (MappingProxyType is unhashable)."""
    return _EMPTY_PARAMS


@dataclass(frozen=True)
class StandardPrestepSpec:
    """Declarative soft-contract metadata for one standard init prestep."""

    script_name: str
    recommended_min_version: str
    stage: str = "init"
    default_timeout_seconds: int = 120
    default_retry: int = 1
    default_params: Mapping[str, Any] = field(default_factory=_empty_params)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "script_name": self.script_name,
            "recommended_min_version": self.recommended_min_version,
            "default_timeout_seconds": self.default_timeout_seconds,
            "default_retry": self.default_retry,
            "default_params": dict(self.default_params),
        }


@dataclass(frozen=True)
class SpecialtySpec:
    """Read-only classification and soft-contract spec for one specialty."""

    key: str
    display_name: str
    sort_order: int
    offline_expected: bool
    default_abnormal_offline_seconds: int
    requires_standard_presteps: bool
    default_template: Optional[str]
    standard_presteps: tuple[StandardPrestepSpec, ...] = ()

    def to_contract_dict(self) -> dict[str, Any]:
        return {
            "offline_expected": self.offline_expected,
            "default_abnormal_offline_seconds": self.default_abnormal_offline_seconds,
            "requires_standard_presteps": self.requires_standard_presteps,
            "default_template": self.default_template,
            "standard_presteps": [p.to_dict() for p in self.standard_presteps],
        }


# Common init presteps shared across all 6 stability specialties (aligned with
# the 11 built-in stability templates and log_prepare@1.2.0 baseline).
STABILITY_STANDARD_PRESTEPS: tuple[StandardPrestepSpec, ...] = (
    StandardPrestepSpec(
        script_name="check_device",
        recommended_min_version="1.0.2",
        stage="init",
        default_timeout_seconds=180,
        default_retry=1,
        default_params=_EMPTY_PARAMS,
    ),
    StandardPrestepSpec(
        script_name="sync_device_time",
        recommended_min_version="1.0.1",
        stage="init",
        default_timeout_seconds=60,
        default_retry=1,
        default_params=MappingProxyType({"timezone": "Asia/Shanghai"}),
    ),
    StandardPrestepSpec(
        script_name="unisoc_sysdump_config",
        recommended_min_version="1.0.0",
        stage="init",
        default_timeout_seconds=60,
        default_retry=1,
        default_params=MappingProxyType({"enabled": True}),
    ),
    StandardPrestepSpec(
        script_name="log_prepare",
        recommended_min_version="1.2.0",
        stage="init",
        default_timeout_seconds=120,
        default_retry=1,
        default_params=_EMPTY_PARAMS,
    ),
)


# Steps that clear logs during init; ``log_prepare`` must run after them.
LOG_CLEANUP_INIT_SCRIPTS: frozenset[str] = frozenset({
    "clean_env",
    "monkey_setup",
    "gpu_setup",
})


SPECIALTY_REGISTRY: Mapping[str, SpecialtySpec] = MappingProxyType({
    "mtbf": SpecialtySpec(
        key="mtbf",
        display_name="MTBF",
        sort_order=1,
        offline_expected=False,
        default_abnormal_offline_seconds=DEFAULT_ABNORMAL_OFFLINE_SECONDS,
        requires_standard_presteps=True,
        default_template="mtbf",
        standard_presteps=STABILITY_STANDARD_PRESTEPS,
    ),
    "power-cycle": SpecialtySpec(
        key="power-cycle",
        display_name="开关机",
        sort_order=2,
        offline_expected=True,
        default_abnormal_offline_seconds=0,
        requires_standard_presteps=True,
        default_template="powercycle",
        standard_presteps=STABILITY_STANDARD_PRESTEPS,
    ),
    "monkey": SpecialtySpec(
        key="monkey",
        display_name="MONKEY",
        sort_order=3,
        offline_expected=False,
        default_abnormal_offline_seconds=DEFAULT_ABNORMAL_OFFLINE_SECONDS,
        requires_standard_presteps=True,
        default_template="monkey",
        standard_presteps=STABILITY_STANDARD_PRESTEPS,
    ),
    "sleep": SpecialtySpec(
        key="sleep",
        display_name="休眠唤醒",
        sort_order=4,
        offline_expected=False,
        default_abnormal_offline_seconds=DEFAULT_ABNORMAL_OFFLINE_SECONDS,
        requires_standard_presteps=True,
        default_template="sleep",
        standard_presteps=STABILITY_STANDARD_PRESTEPS,
    ),
    "gpu": SpecialtySpec(
        key="gpu",
        display_name="GPU压测",
        sort_order=5,
        offline_expected=False,
        default_abnormal_offline_seconds=DEFAULT_ABNORMAL_OFFLINE_SECONDS,
        requires_standard_presteps=True,
        default_template="gpu",
        standard_presteps=STABILITY_STANDARD_PRESTEPS,
    ),
    "aging-ddr": SpecialtySpec(
        key="aging-ddr",
        display_name="Aging DDR",
        sort_order=6,
        offline_expected=True,
        default_abnormal_offline_seconds=0,
        requires_standard_presteps=True,
        default_template="aging_ddr",
        standard_presteps=STABILITY_STANDARD_PRESTEPS,
    ),
    "flash": SpecialtySpec(
        key="flash",
        display_name="刷机",
        sort_order=7,
        offline_expected=True,
        default_abnormal_offline_seconds=0,
        requires_standard_presteps=False,
        default_template="flash_unisoc",
        standard_presteps=(),
    ),
    "ops": SpecialtySpec(
        key="ops",
        display_name="运维",
        sort_order=10,
        offline_expected=False,
        default_abnormal_offline_seconds=DEFAULT_ABNORMAL_OFFLINE_SECONDS,
        requires_standard_presteps=False,
        default_template=None,
        standard_presteps=(),
    ),
})


KNOWN_SPECIALTY_KEYS: frozenset[str] = frozenset(SPECIALTY_REGISTRY.keys())

OFFLINE_EXPECTED_SPECIALTY_KEYS: frozenset[str] = frozenset(
    key for key, spec in SPECIALTY_REGISTRY.items() if spec.offline_expected
)


def get_specialty_spec(specialty_key: Optional[str]) -> Optional[SpecialtySpec]:
    """Return the canonical SpecialtySpec for ``specialty_key`` (case-normalized)."""
    if not specialty_key or not isinstance(specialty_key, str):
        return None
    return SPECIALTY_REGISTRY.get(specialty_key.strip().lower())


def parse_semver_tuple(version: Optional[str]) -> Optional[tuple[int, ...]]:
    """Parse a dot-separated numeric version like ``1.2.0`` into an int tuple.

    Returns ``None`` for non-numeric or empty versions so callers fail safely
    without raising on legacy/custom version tags.
    """
    if not version or not isinstance(version, str):
        return None
    raw = version.strip()
    if not raw:
        return None
    parts: list[int] = []
    for token in raw.split("."):
        if not token.isdigit():
            return None
        parts.append(int(token))
    return tuple(parts) if parts else None
