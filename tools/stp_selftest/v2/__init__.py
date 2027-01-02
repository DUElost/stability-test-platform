"""V2 Go Agent multi-host digital-twin isolated test harness (#4740 Unit 2)."""

from __future__ import annotations

from .archive import ARCHIVE_SCHEMA, ArchiveWriter, SanitizationError, assert_sanitized
from .client import V2APIError, V2Client
from .config import (
    DEFAULT_NATS_IMAGE,
    DEFAULT_PG_IMAGE,
    DEFAULT_REDIS_IMAGE,
    DEFAULT_S3_IMAGE,
    GATE_TIERS,
    PRESETS,
    TwinConfig,
    TwinSecrets,
    build_sanitized_base_env,
    validate_and_prepare_run_dir,
)
from .judge import EXIT_CODES, REPORT_SCHEMA, judge_archive
from .metrics import TelemetrySampler, summarize_metric_samples
from .scenarios import SCENARIOS, ScenarioSpec
from .stack import TwinStack, is_docker_available, is_go_available

__version__ = "2.0.0"

__all__ = [
    "ARCHIVE_SCHEMA",
    "ArchiveWriter",
    "DEFAULT_NATS_IMAGE",
    "DEFAULT_PG_IMAGE",
    "DEFAULT_REDIS_IMAGE",
    "DEFAULT_S3_IMAGE",
    "EXIT_CODES",
    "GATE_TIERS",
    "PRESETS",
    "REPORT_SCHEMA",
    "SCENARIOS",
    "SanitizationError",
    "ScenarioSpec",
    "TelemetrySampler",
    "TwinConfig",
    "TwinSecrets",
    "TwinStack",
    "V2APIError",
    "V2Client",
    "__version__",
    "assert_sanitized",
    "build_sanitized_base_env",
    "is_docker_available",
    "is_go_available",
    "judge_archive",
    "summarize_metric_samples",
    "validate_and_prepare_run_dir",
]
