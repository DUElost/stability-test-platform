"""Strict fail-closed sanitization guard and deterministic archive writer."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .config import assert_path_has_no_symlinks, validate_and_prepare_out_dir

ARCHIVE_SCHEMA = "stp.v2_twin_archive"
ARCHIVE_SCHEMA_VERSION = "1.0"

# Benign protocol field names whose names contain "token" or "key" but never carry secrets.
_SAFE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "lease_fencing_token",
        "token_version",
        "project_key",
        "specialty_key",
        "slice_key",
        "object_key",
        "occurrence_key",
        "idempotency_key",
        "step_key",
        "firmware_object_key",
        "confirmation_fingerprint",
        "primary_key",
    }
)

# Forbidden exact field names or sensitive key tokens (checked case-insensitively).
_FORBIDDEN_KEY_EXACT: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secret_key",
        "access_key",
        "private_key",
        "jwt",
        "jwt_secret",
        "jwt_secret_key",
        "agent_secret",
        "access_token",
        "refresh_token",
        "bearer",
        "bearer_token",
        "authorization",
        "auth_token",
        "nats_token",
        "exporter_token",
        "api_key",
        "api_token",
        "database_url",
        "test_database_url",
        "redis_url",
        "dsn",
        "cookie",
        "set_cookie",
        "credentials",
        "s3_secret",
        "s3_secret_key",
        "s3_access_key",
        "pg_password",
        "admin_password",
    }
)

_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "private_key",
    "access_token",
    "refresh_token",
    "bearer",
    "authorization",
    "credential",
    "api_key",
    "cookie",
    "database_url",
)

# Value-level fail-closed secret detectors.
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_CRED_URL_RE = re.compile(
    r"(?i)\b(?:postgresql(?:\+[a-z0-9_]+)?|postgres|redis|rediss|nats|tls|amqp|http|https)://[^/\s:@]+:[^/\s@]+@"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_INLINE_SECRET_RE = re.compile(
    r"(?i)\b[a-z0-9_]*(?:secret_?key|access_?key|agent_?secret|jwt_?secret|api_?key|password|passwd)\s*[:=]\s*[\"']?[^\s\"',}]{4,}"
)
_PRIVATE_DIR_RE = re.compile(r"(?:^|[/\\])private[/\\]secrets\.json\b")


class SanitizationError(ValueError):
    """Raised fail-closed whenever sensitive material is detected in archive data."""


def canonical_json_bytes(document: Any) -> bytes:
    """Serialize to canonical, sorted, compact UTF-8 JSON with trailing newline."""
    return (
        json.dumps(
            document,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    assert_path_has_no_symlinks(path, label="archive_file")
    return sha256_bytes(path.read_bytes())


def _is_forbidden_key(raw_key: str) -> bool:
    low = raw_key.strip().lower()
    if not low or low in _SAFE_FIELD_NAMES:
        return False
    if low in _FORBIDDEN_KEY_EXACT:
        return True
    return any(tok in low for tok in _FORBIDDEN_KEY_SUBSTRINGS)


def _expand_forbidden_literals(literals: Iterable[str]) -> tuple[str, ...]:
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in literals:
        text = str(raw or "").strip()
        if len(text) < 6:
            continue
        for candidate in (text, quote(text, safe="")):
            if len(candidate) >= 6 and candidate not in seen:
                seen.add(candidate)
                expanded.append(candidate)
    return tuple(expanded)


def _scan_text(text: str, *, literals: tuple[str, ...], path: str) -> None:
    if _JWT_RE.search(text):
        raise SanitizationError(f"sanitization blocked JWT token at {path}")
    if _BEARER_RE.search(text):
        raise SanitizationError(f"sanitization blocked Bearer credential at {path}")
    if _CRED_URL_RE.search(text):
        raise SanitizationError(f"sanitization blocked credential-bearing URL at {path}")
    if _PRIVATE_KEY_RE.search(text):
        raise SanitizationError(f"sanitization blocked private key block at {path}")
    if _INLINE_SECRET_RE.search(text):
        raise SanitizationError(f"sanitization blocked inline secret assignment at {path}")
    if _PRIVATE_DIR_RE.search(text):
        raise SanitizationError(f"sanitization blocked private secrets path reference at {path}")
    for literal in literals:
        if literal in text:
            raise SanitizationError(f"sanitization blocked secret literal leak at {path}")


def _walk_value(value: Any, *, literals: tuple[str, ...], path: str) -> None:
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{path}.{key_str}" if path else key_str
            if _is_forbidden_key(key_str):
                raise SanitizationError(f"sanitization blocked forbidden field name {child_path!r}")
            _scan_text(key_str, literals=literals, path=f"{child_path}<key>")
            _walk_value(v, literals=literals, path=child_path)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _walk_value(item, literals=literals, path=f"{path}[{idx}]")
    elif isinstance(value, str):
        _scan_text(value, literals=literals, path=path)
    elif isinstance(value, (bytes, bytearray)):
        _scan_text(value.decode("utf-8", errors="replace"), literals=literals, path=path)


def assert_sanitized(
    payload: Any,
    *,
    forbidden_literals: Iterable[str] = (),
    context: str = "archive",
) -> None:
    """Validate that payload contains zero forbidden field names or secret values."""
    literals = _expand_forbidden_literals(forbidden_literals)
    if isinstance(payload, str):
        _scan_text(payload, literals=literals, path=context)
        return
    if isinstance(payload, (bytes, bytearray)):
        _scan_text(payload.decode("utf-8", errors="replace"), literals=literals, path=context)
        return
    _walk_value(payload, literals=literals, path=context)
    serialized = canonical_json_bytes(payload).decode("utf-8")
    _scan_text(serialized, literals=literals, path=f"{context}<serialized>")


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> str:
    """Write bytes atomically without following symlinks; return hex SHA-256."""
    assert_path_has_no_symlinks(path, label="archive_target")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return sha256_bytes(data)


class ArchiveWriter:
    """Fail-closed sanitized writer for V2 twin evidence archives."""

    def __init__(
        self,
        out_dir: Path,
        *,
        run_dir: Path | None = None,
        forbidden_literals: Iterable[str] = (),
    ) -> None:
        self.out_dir = validate_and_prepare_out_dir(out_dir, run_dir=run_dir)
        self._forbidden: set[str] = set()
        for item in forbidden_literals:
            self.register_secret(item)

    def register_secret(self, value: str | None) -> None:
        text = str(value or "").strip()
        if len(text) >= 6:
            self._forbidden.add(text)

    @property
    def forbidden_literals(self) -> tuple[str, ...]:
        return tuple(sorted(self._forbidden))

    def write_scenario_evidence(
        self,
        scenario_name: str,
        evidence: Mapping[str, Any],
    ) -> tuple[Path, str]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", scenario_name):
            raise ValueError(f"invalid scenario name for archive: {scenario_name!r}")
        assert_sanitized(
            evidence,
            forbidden_literals=self._forbidden,
            context=f"scenarios.{scenario_name}.evidence",
        )
        data = canonical_json_bytes(evidence)
        target = self.out_dir / "scenarios" / scenario_name / "evidence.json"
        digest = atomic_write_bytes(target, data)
        return target, digest

    def write_metrics_jsonl(self, samples: Sequence[Mapping[str, Any]]) -> tuple[Path, str]:
        lines: list[bytes] = []
        for idx, sample in enumerate(samples):
            assert_sanitized(
                sample,
                forbidden_literals=self._forbidden,
                context=f"metrics[{idx}]",
            )
            lines.append(canonical_json_bytes(sample))
        blob = b"".join(lines)
        target = self.out_dir / "metrics.jsonl"
        digest = atomic_write_bytes(target, blob)
        return target, digest

    def write_index(self, index_doc: Mapping[str, Any]) -> tuple[Path, str]:
        assert_sanitized(
            index_doc,
            forbidden_literals=self._forbidden,
            context="index",
        )
        data = canonical_json_bytes(index_doc)
        target = self.out_dir / "index.json"
        digest = atomic_write_bytes(target, data)
        return target, digest

    def write_reports(
        self,
        report_doc: Mapping[str, Any],
        report_markdown: str,
    ) -> tuple[Path, Path, str]:
        assert_sanitized(
            report_doc,
            forbidden_literals=self._forbidden,
            context="report",
        )
        assert_sanitized(
            report_markdown,
            forbidden_literals=self._forbidden,
            context="report.md",
        )
        json_data = canonical_json_bytes(report_doc)
        json_path = self.out_dir / "report.json"
        json_digest = atomic_write_bytes(json_path, json_data)
        md_path = self.out_dir / "report.md"
        atomic_write_bytes(md_path, report_markdown.encode("utf-8"))
        return json_path, md_path, json_digest
