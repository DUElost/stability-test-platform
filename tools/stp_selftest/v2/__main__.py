"""CLI entrypoint for V2 digital-twin harness: run scenarios or offline deterministic replay."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .archive import ARCHIVE_SCHEMA, ARCHIVE_SCHEMA_VERSION
from .config import (
    DEFAULT_NATS_IMAGE,
    DEFAULT_PG_IMAGE,
    DEFAULT_REDIS_IMAGE,
    DEFAULT_S3_IMAGE,
    GATE_TIERS,
    PRESETS,
    TwinConfig,
)
from .judge import EXIT_CODES, judge_archive
from .scenarios import SCENARIOS
from .scenarios.smoke_s0 import SCENARIO_NAME as DEFAULT_SCENARIO
from .stack import TwinStack


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False), flush=True)


def run_suite(
    config: TwinConfig,
    *,
    scenario_names: Sequence[str] = (DEFAULT_SCENARIO,),
    scenario_kwargs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Spin up isolated TwinStack, execute scenarios, write sanitized archive, and judge offline."""
    selected = list(scenario_names) if scenario_names else [DEFAULT_SCENARIO]
    for name in selected:
        if name not in SCENARIOS:
            raise ValueError(f"unknown scenario {name!r}; available: {sorted(SCENARIOS)}")

    scenario_entries: list[dict[str, Any]] = []
    out_dir: Path
    resolved_images: dict[str, str] = {}
    agent_git_head = ""

    with TwinStack(config) as stack:
        assert stack.archive is not None
        out_dir = stack.archive.out_dir
        resolved_images = dict(stack.resolved_images)
        agent_git_head = stack.agent_git_head

        for name in selected:
            spec = SCENARIOS[name]
            extra_kw = (scenario_kwargs or {}).get(name, {})
            evidence = spec.run(stack, **extra_kw)
            _path, ev_sha = stack.archive.write_scenario_evidence(name, evidence)
            scenario_entries.append(
                {
                    "name": name,
                    "path": f"scenarios/{name}/evidence.json",
                    "sha256": ev_sha,
                }
            )

        if stack.sampler is not None:
            stack.sampler.stop()
            samples = stack.sampler.samples()
        else:
            samples = []
        _m_path, metrics_sha = stack.archive.write_metrics_jsonl(samples)

        index_doc = {
            "schema": ARCHIVE_SCHEMA,
            "schema_version": ARCHIVE_SCHEMA_VERSION,
            "run_id": config.run_id,
            "gate_tier": config.gate_tier,
            "preset": config.preset,
            "hosts": config.effective_hosts,
            "devices_per_host": config.effective_devices_per_host,
            "total_devices": config.total_devices,
            "resolved_images": resolved_images,
            "agent_git_head": agent_git_head,
            "metrics_file": "metrics.jsonl",
            "metrics_sha256": metrics_sha,
            "scenarios": scenario_entries,
            "complete": True,
        }
        stack.archive.write_index(index_doc)

    # Judge completely offline AFTER the entire stack & Docker containers are torn down.
    verdict = judge_archive(out_dir, write_reports=True)
    return {
        "run_id": config.run_id,
        "out_dir": str(out_dir),
        "gate_tier": verdict["gate_tier"],
        "status": verdict["status"],
        "exit_code": verdict["exit_code"],
        "report_sha256": verdict["report_sha256"],
        "scenarios": {
            name: item["status"]
            for name, item in (verdict["report"].get("scenarios") or {}).items()
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.stp_selftest.v2",
        description="V2 Go Agent multi-host isolated digital-twin harness and offline replay judge.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Launch isolated V2 stack, run scenarios, and archive.")
    run_cmd.add_argument("--run-dir", type=Path, required=True, help="New or empty isolated run dir")
    run_cmd.add_argument("--out-dir", type=Path, default=None, help="Sanitized archive output dir")
    run_cmd.add_argument("--preset", choices=sorted(PRESETS), default="smoke")
    run_cmd.add_argument("--hosts", type=int, default=None, help="Override logical host count (1..150)")
    run_cmd.add_argument(
        "--devices-per-host",
        type=int,
        default=None,
        help="Override virtual devices per host (1..100)",
    )
    run_cmd.add_argument("--gate-tier", choices=GATE_TIERS, default="smoke")
    run_cmd.add_argument(
        "--scenario",
        action="append",
        dest="scenarios",
        default=None,
        help="Scenario name to execute (repeatable; default: s0_six_stage_delivery)",
    )
    run_cmd.add_argument("--pg-image", default=None, help=f"PostgreSQL 16 image (default: {DEFAULT_PG_IMAGE})")
    run_cmd.add_argument("--nats-image", default=None, help=f"NATS image (default: {DEFAULT_NATS_IMAGE})")
    run_cmd.add_argument("--s3-image", default=None, help=f"SeaweedFS image (default: {DEFAULT_S3_IMAGE})")
    run_cmd.add_argument("--redis-image", default=None, help=f"Redis image (default: {DEFAULT_REDIS_IMAGE})")
    run_cmd.add_argument(
        "--supervise-host",
        action="append",
        dest="supervise_hosts",
        default=None,
        help="Host ID to launch with stp-agent --supervise (repeatable)",
    )
    run_cmd.add_argument(
        "--stage4-duration",
        type=int,
        default=12,
        help="Stage 4 active duration in seconds for S0 (default: 12)",
    )
    run_cmd.add_argument(
        "--metrics-interval",
        type=float,
        default=1.0,
        help="Telemetry sampler interval seconds (default: 1.0)",
    )
    run_cmd.add_argument("--keep-stack-on-error", action="store_true", default=False)

    replay_cmd = sub.add_parser("replay", help="Offline deterministic re-judgment of an archive dir.")
    replay_cmd.add_argument("out_dir", type=Path, help="Archived evidence directory")
    replay_cmd.add_argument(
        "--no-write",
        action="store_true",
        default=False,
        help="Do not rewrite report.json/report.md during replay",
    )

    sub.add_parser("list-scenarios", help="List all registered V2 digital-twin scenarios.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "list-scenarios":
        _emit_json(
            {
                "scenarios": [
                    {"name": spec.name, "description": spec.description}
                    for _, spec in sorted(SCENARIOS.items())
                ]
            }
        )
        return 0

    if args.command == "replay":
        verdict = judge_archive(args.out_dir, write_reports=not args.no_write)
        _emit_json(
            {
                "event": "replay_complete",
                "out_dir": str(args.out_dir),
                "gate_tier": verdict["gate_tier"],
                "status": verdict["status"],
                "exit_code": verdict["exit_code"],
                "report_sha256": verdict["report_sha256"],
                "scenarios": {
                    name: item["status"]
                    for name, item in (verdict["report"].get("scenarios") or {}).items()
                },
            }
        )
        return int(verdict["exit_code"])

    config = TwinConfig(
        run_dir=args.run_dir,
        out_dir=args.out_dir,
        preset=args.preset,
        hosts=args.hosts,
        devices_per_host=args.devices_per_host,
        gate_tier=args.gate_tier,
        pg_image=args.pg_image or DEFAULT_PG_IMAGE,
        nats_image=args.nats_image or DEFAULT_NATS_IMAGE,
        s3_image=args.s3_image or DEFAULT_S3_IMAGE,
        redis_image=args.redis_image or DEFAULT_REDIS_IMAGE,
        pg_image_explicit=args.pg_image is not None,
        nats_image_explicit=args.nats_image is not None,
        s3_image_explicit=args.s3_image is not None,
        redis_image_explicit=args.redis_image is not None,
        supervise_hosts=tuple(args.supervise_hosts or ()),
        metrics_interval_seconds=args.metrics_interval,
        keep_stack_on_error=bool(args.keep_stack_on_error),
    )
    selected = list(args.scenarios) if args.scenarios else [DEFAULT_SCENARIO]
    scenario_kwargs: dict[str, dict[str, Any]] = {}
    if DEFAULT_SCENARIO in selected:
        scenario_kwargs[DEFAULT_SCENARIO] = {"stage4_duration_seconds": int(args.stage4_duration)}
    result = run_suite(config, scenario_names=selected, scenario_kwargs=scenario_kwargs)
    _emit_json({"event": "run_complete", **result})
    return int(result.get("exit_code", EXIT_CODES["FAIL"]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
