"""Offline byte-for-byte deterministic archive judge and report generator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .archive import (
    ARCHIVE_SCHEMA,
    SanitizationError,
    assert_sanitized,
    atomic_write_bytes,
    canonical_json_bytes,
    sha256_bytes,
)
from .config import GATE_TIERS, assert_path_has_no_symlinks
from .metrics import summarize_metric_samples
from .scenarios import SCENARIOS

REPORT_SCHEMA = "stp.v2_twin_report"
REPORT_SCHEMA_VERSION = "1.0"

EXIT_CODES: dict[str, int] = {
    "PASS": 0,
    "FAIL": 1,
    "UNVERIFIED": 2,
}


def _extract_nested_int(
    evidence: Mapping[str, Any],
    section: str,
    key: str,
) -> int | None:
    sub = evidence.get(section)
    if isinstance(sub, Mapping) and key in sub:
        val = sub[key]
        if type(val) is int:
            return val
        return None
    if key in evidence:
        val = evidence[key]
        if type(val) is int:
            return val
    return None


def _judge_universal_evidence(
    evidence: Mapping[str, Any],
    *,
    expected_gate_tier: str,
) -> tuple[list[str], list[str]]:
    failures: list[str] = []
    missing: list[str] = []

    gaps = _extract_nested_int(evidence, "virtual_adb", "gaps")
    if gaps is None:
        missing.append("missing_virtual_adb_gaps")
    elif gaps != 0:
        failures.append("virtual_adb_gaps_nonzero")

    deadlocks = _extract_nested_int(evidence, "pg", "deadlocks")
    if deadlocks is None:
        missing.append("missing_pg_deadlocks")
    elif deadlocks != 0:
        failures.append("pg_deadlocks_nonzero")

    orphans = _extract_nested_int(evidence, "virtual_adb", "orphan_processes")
    if orphans is None:
        missing.append("missing_orphan_processes")
    elif orphans != 0:
        failures.append("orphan_processes_nonzero")

    ev_tier = evidence.get("gate_tier")
    if ev_tier is not None and str(ev_tier) != expected_gate_tier:
        failures.append("gate_tier_mismatch")

    return failures, missing


def _load_json_no_symlink(path: Path) -> tuple[Any, str]:
    assert_path_has_no_symlinks(path, label=path.name)
    raw = path.read_bytes()
    return json.loads(raw.decode("utf-8")), sha256_bytes(raw)


def _load_metrics_jsonl(
    out_dir: Path,
    index: Mapping[str, Any],
    global_failures: list[str],
    global_missing: list[str],
    evidence_digests: dict[str, str],
) -> dict[str, Any]:
    rel_metrics = str(index.get("metrics_file") or "metrics.jsonl")
    metrics_path = out_dir / rel_metrics
    if not metrics_path.is_file():
        if index.get("metrics_sha256"):
            global_missing.append("metrics_file_missing")
        return summarize_metric_samples([])
    assert_path_has_no_symlinks(metrics_path, label="metrics.jsonl")
    raw = metrics_path.read_bytes()
    digest = sha256_bytes(raw)
    evidence_digests[rel_metrics] = digest
    expected_sha = index.get("metrics_sha256")
    if isinstance(expected_sha, str) and expected_sha and expected_sha != digest:
        global_failures.append("metrics_digest_mismatch")

    samples: list[dict[str, Any]] = []
    for line in raw.decode("utf-8").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            obj = json.loads(cleaned)
        except ValueError:
            global_failures.append("metrics_jsonl_malformed")
            break
        if not isinstance(obj, dict):
            global_failures.append("metrics_jsonl_malformed")
            break
        try:
            assert_sanitized(obj, context="metrics.jsonl")
        except SanitizationError:
            global_failures.append("archive_sanitization_violation")
            break
        samples.append(obj)
    return summarize_metric_samples(samples)


def render_report_markdown(report: Mapping[str, Any]) -> str:
    """Render deterministic Markdown summary strictly from report data (zero wall clock)."""
    lines: list[str] = [
        "# V2 Digital Twin Verification Report",
        "",
        f"- **Status**: `{report['status']}` (exit code `{report['exit_code']}`)",
        f"- **Gate Tier**: `{report['gate_tier']}`",
        f"- **Run ID**: `{report['run_id']}`",
        (
            f"- **Topology**: preset=`{report['preset']}` "
            f"({report['hosts']} hosts x {report['devices_per_host']} devices = "
            f"{report['total_devices']} devices)"
        ),
        "",
    ]
    if report.get("global_failures"):
        lines.append("## Global Failures")
        lines.append("")
        for code in report["global_failures"]:
            lines.append(f"- `{code}`")
        lines.append("")
    if report.get("global_missing"):
        lines.append("## Global Missing Evidence")
        lines.append("")
        for code in report["global_missing"]:
            lines.append(f"- `{code}`")
        lines.append("")

    lines.append("## Scenarios")
    lines.append("")
    lines.append("| Scenario | Status | Failures | Missing |")
    lines.append("|---|---|---|---|")
    for name, item in sorted((report.get("scenarios") or {}).items()):
        fail_str = ", ".join(item.get("failures") or []) or "-"
        miss_str = ", ".join(item.get("missing") or []) or "-"
        lines.append(f"| `{name}` | `{item['status']}` | {fail_str} | {miss_str} |")
    lines.append("")

    metrics = report.get("metrics_summary") or {}
    health = metrics.get("health") or {}
    pg = metrics.get("pg") or {}
    cp = metrics.get("control_plane") or {}
    agents = metrics.get("agents") or {}
    lines.extend(
        [
            "## Telemetry Summary",
            "",
            f"- Samples: `{metrics.get('sample_count', 0)}`",
            (
                f"- `/health` latency (ms): p50=`{health.get('p50_ms')}`, "
                f"p95=`{health.get('p95_ms')}`, p99=`{health.get('p99_ms')}`"
            ),
            (
                f"- Control plane: max RSS=`{cp.get('rss_max_mb')}` MiB, "
                f"max FDs=`{cp.get('fd_max')}`"
            ),
            (
                f"- Go agents: max alive=`{agents.get('max_alive')}`, "
                f"total max RSS=`{agents.get('rss_total_max_mb')}` MiB"
            ),
            (
                f"- PostgreSQL: write QPS avg=`{pg.get('write_qps_avg')}`, "
                f"peak=`{pg.get('write_qps_peak')}`, "
                f"deadlocks delta=`{pg.get('deadlocks_delta')}`"
            ),
            "",
        ]
    )
    return "\n".join(lines)


def judge_archive(
    out_dir: Path,
    *,
    write_reports: bool = True,
) -> dict[str, Any]:
    """Deterministically evaluate an archived evidence directory completely offline.

    Zero network calls, zero database access, and zero current wall-clock values
    are written into report.json or report.md so repeated replay runs produce
    byte-for-byte identical SHA-256 digests.
    """
    target_dir = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
    assert_path_has_no_symlinks(target_dir, label="out_dir")

    global_failures: list[str] = []
    global_missing: list[str] = []
    evidence_digests: dict[str, str] = {}
    scenario_reports: dict[str, dict[str, Any]] = {}

    index_path = target_dir / "index.json"
    if not index_path.is_file():
        global_missing.append("missing_index_json")
        index: dict[str, Any] = {}
    else:
        try:
            loaded, index_sha = _load_json_no_symlink(index_path)
            evidence_digests["index.json"] = index_sha
            if not isinstance(loaded, dict):
                global_failures.append("invalid_index_json")
                index = {}
            else:
                index = loaded
                try:
                    assert_sanitized(index, context="index.json")
                except SanitizationError:
                    global_failures.append("archive_sanitization_violation")
        except (OSError, ValueError):
            global_failures.append("invalid_index_json")
            index = {}

    if index:
        if index.get("schema") != ARCHIVE_SCHEMA:
            global_missing.append("invalid_or_missing_schema")
        for req_key in ("run_id", "gate_tier", "scenarios", "complete"):
            if req_key not in index or index[req_key] is None:
                global_missing.append(f"missing_index_{req_key}")
        if index.get("complete") is not True:
            global_missing.append("archive_incomplete")

    raw_tier = str(index.get("gate_tier") or "")
    if raw_tier not in GATE_TIERS:
        if index:
            global_missing.append("invalid_or_missing_gate_tier")
        gate_tier = raw_tier or "unknown"
    else:
        gate_tier = raw_tier

    metrics_summary = _load_metrics_jsonl(
        target_dir, index, global_failures, global_missing, evidence_digests
    )

    raw_scenarios = index.get("scenarios")
    if isinstance(raw_scenarios, list) and raw_scenarios:
        ordered_entries = sorted(
            (e for e in raw_scenarios if isinstance(e, Mapping)),
            key=lambda item: str(item.get("name") or ""),
        )
        for entry in ordered_entries:
            name = str(entry.get("name") or "").strip()
            if not name:
                global_missing.append("scenario_entry_missing_name")
                continue
            rel_path = str(entry.get("path") or f"scenarios/{name}/evidence.json")
            ev_path = target_dir / rel_path
            s_failures: list[str] = []
            s_missing: list[str] = []
            ev_sha = ""
            if not ev_path.is_file():
                s_missing.append("missing_evidence_file")
                evidence_obj: dict[str, Any] | None = None
            else:
                try:
                    loaded_ev, ev_sha = _load_json_no_symlink(ev_path)
                    evidence_digests[rel_path] = ev_sha
                    if not isinstance(loaded_ev, dict):
                        s_failures.append("invalid_evidence_json")
                        evidence_obj = None
                    else:
                        evidence_obj = loaded_ev
                        expected_sha = entry.get("sha256")
                        if isinstance(expected_sha, str) and expected_sha and expected_sha != ev_sha:
                            s_failures.append("evidence_digest_mismatch")
                        try:
                            assert_sanitized(evidence_obj, context=f"scenarios.{name}")
                        except SanitizationError:
                            s_failures.append("archive_sanitization_violation")
                except (OSError, ValueError):
                    s_failures.append("invalid_evidence_json")
                    evidence_obj = None

            if evidence_obj is not None:
                u_fail, u_miss = _judge_universal_evidence(
                    evidence_obj, expected_gate_tier=gate_tier
                )
                s_failures.extend(u_fail)
                s_missing.extend(u_miss)

                spec = SCENARIOS.get(name)
                if spec is None:
                    s_missing.append("unregistered_scenario_judge")
                else:
                    sc_fail, sc_miss = spec.judge(
                        evidence_obj,
                        gate_tier=gate_tier,
                        metrics_summary=metrics_summary,
                    )
                    s_failures.extend(sc_fail)
                    s_missing.extend(sc_miss)

            unique_fail = sorted(set(s_failures))
            unique_miss = sorted(set(s_missing))
            s_status = "FAIL" if unique_fail else "UNVERIFIED" if unique_miss else "PASS"
            scenario_reports[name] = {
                "evidence_path": rel_path,
                "evidence_sha256": ev_sha,
                "failures": unique_fail,
                "missing": unique_miss,
                "status": s_status,
            }
    elif index:
        global_missing.append("no_scenarios_recorded")

    unique_global_fail = sorted(set(global_failures))
    unique_global_miss = sorted(set(global_missing))
    any_fail = bool(unique_global_fail) or any(
        item["status"] == "FAIL" for item in scenario_reports.values()
    )
    any_unverified = (
        bool(unique_global_miss)
        or not scenario_reports
        or any(item["status"] == "UNVERIFIED" for item in scenario_reports.values())
    )
    overall_status = "FAIL" if any_fail else "UNVERIFIED" if any_unverified else "PASS"
    exit_code = EXIT_CODES[overall_status]

    report: dict[str, Any] = {
        "devices_per_host": int(index.get("devices_per_host") or 0),
        "evidence_digests": {k: evidence_digests[k] for k in sorted(evidence_digests)},
        "exit_code": exit_code,
        "gate_tier": gate_tier,
        "global_failures": unique_global_fail,
        "global_missing": unique_global_miss,
        "hosts": int(index.get("hosts") or 0),
        "metrics_summary": metrics_summary,
        "preset": str(index.get("preset") or ""),
        "run_id": str(index.get("run_id") or ""),
        "scenarios": {k: scenario_reports[k] for k in sorted(scenario_reports)},
        "schema": REPORT_SCHEMA,
        "schema_version": REPORT_SCHEMA_VERSION,
        "status": overall_status,
        "total_devices": int(index.get("total_devices") or 0),
    }

    report_bytes = canonical_json_bytes(report)
    report_sha256 = sha256_bytes(report_bytes)
    report_md = render_report_markdown(report)

    if write_reports and target_dir.is_dir():
        assert_sanitized(report, context="report.json")
        assert_sanitized(report_md, context="report.md")
        atomic_write_bytes(target_dir / "report.json", report_bytes)
        atomic_write_bytes(target_dir / "report.md", report_md.encode("utf-8"))

    return {
        "status": overall_status,
        "exit_code": exit_code,
        "gate_tier": gate_tier,
        "report_sha256": report_sha256,
        "report": report,
    }
