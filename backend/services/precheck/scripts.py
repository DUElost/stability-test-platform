"""Resolve expected script manifests from plan_snapshot."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models.plan_run import PlanRun
from backend.models.script import Script


def expected_scripts_for_run(plan_run: PlanRun, db: Session) -> list[dict]:
    """Build ``[{name, version, sha256, nfs_path}]`` from plan_snapshot ∩ Script table."""
    snapshot = plan_run.plan_snapshot or {}
    snapshot_steps = snapshot.get("steps") or []
    keys = {(s["script_name"], s["script_version"]) for s in snapshot_steps}
    auto_td = snapshot.get("auto_teardown_network")
    if (
        isinstance(auto_td, dict)
        and auto_td.get("script_name")
        and auto_td.get("script_version")
    ):
        keys.add((str(auto_td["script_name"]), str(auto_td["script_version"])))
    if not keys:
        return []

    rows = db.execute(
        select(
            Script.name,
            Script.version,
            Script.content_sha256,
            Script.nfs_path,
            Script.support_files_manifest,
            Script.package_sha256,
        ).where(Script.is_active.is_(True))
    ).all()
    results: list[dict] = []
    for r in rows:
        if (r.name, r.version) not in keys:
            continue
        entry = {
            "name": r.name,
            "version": r.version,
            "sha256": r.content_sha256 or "",
            "nfs_path": r.nfs_path or "",
        }
        manifest = dict(r.support_files_manifest or {})
        if manifest:
            entry["support_files"] = manifest
        # ADR-0051 D4：整包 sha 随 expected 下发；Agent 开关开时按包核验（并预热 tools_cache）。
        if r.package_sha256:
            entry["package_sha256"] = r.package_sha256
        results.append(entry)
    return results


_expected_scripts_for_run = expected_scripts_for_run
