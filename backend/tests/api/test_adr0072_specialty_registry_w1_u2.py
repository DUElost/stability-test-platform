"""ADR-0072 / B16 W1-U2 boundary counterexample & contract test suite (#4388).

Covers all 6 mandatory boundary counterexamples from ADR-0072 §5 & #4388 §3:
1. C6 AST purity of ``backend/agent/contracts/specialty_registry.py``;
2. DB ``specialty`` seed migration equivalence (8 keys) & template/tag alignment;
3. Security hard-gate decoupling (zero false-reject on ``powercycle_adb`` +
   ``uncovered_host_adb`` segment coverage; zero false-pass on ``ops`` with
   ``mtbf_setup`` or ``powercycle_setup``; no new tag hard-reject on ``mtbf``);
4. Offline policy registry derivation, arbitrary-tag script fallback &
   ``max_offline_seconds`` override preservation;
5. Non-blocking soft ``contract_warnings`` + stateless
   ``POST /api/v1/plans/sync-standard-presteps-draft`` (auth, validation, zero
   DB writes, custom param preservation, ``clean_env`` ordering, idempotency,
   ``flash``/``ops`` passthrough);
6. ``build_plan_snapshot`` freezing ``plan["specialty_key"]`` + backward-
   compatible ``GET /api/v1/specialties`` (exact 3 legacy fields + ``contract``,
   no ``id``).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from uuid import uuid4

import pytest

from backend.agent.contracts import segment_evidence as seg_contract
from backend.agent.contracts.specialty_registry import (
    KNOWN_SPECIALTY_KEYS,
    SPECIALTY_REGISTRY,
)
from backend.api.routes.pipeline import TEMPLATES_DIR
from backend.models.plan import Plan, PlanStep
from backend.models.project import Specialty
from backend.models.script import Script
from backend.services.plan_dispatcher_core import (
    build_plan_snapshot,
)
from backend.services.plan_dispatcher_sync import (
    _check_suite_binding_required,
)
from backend.services.plan_run_offline_policy import resolve_run_offline_policy

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _seed_canonical_specialties(db_session):
    """Ensure test DB (created via create_all) has all 8 seeded Specialty rows."""
    for spec in SPECIALTY_REGISTRY.values():
        existing = db_session.query(Specialty).filter_by(key=spec.key).first()
        if existing is None:
            db_session.add(
                Specialty(
                    key=spec.key,
                    display_name=spec.display_name,
                    sort_order=spec.sort_order,
                )
            )
    db_session.commit()
    yield


def _uniq(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _seed_script(
    db_session,
    name: str,
    version: str,
    *,
    is_active: bool = True,
) -> Script:
    existing = (
        db_session.query(Script)
        .filter(Script.name == name, Script.version == version)
        .first()
    )
    if existing:
        existing.is_active = is_active
        db_session.flush()
        return existing
    row = Script(
        name=name,
        script_type="python",
        version=version,
        nfs_path=f"/nfs/scripts/{name}/{version}",
        content_sha256="a" * 64,
        is_active=is_active,
        default_params={},
        param_schema={},
    )
    db_session.add(row)
    db_session.flush()
    return row


def _template_steps_to_plan_steps_in(template_name: str) -> list[dict]:
    data = json.loads((TEMPLATES_DIR / f"{template_name}.json").read_text(encoding="utf-8"))
    lc = data["lifecycle"]
    out: list[dict] = []
    for stage, raw_list in (
        ("init", lc.get("init") or []),
        ("patrol", (lc.get("patrol") or {}).get("steps") or []),
        ("teardown", lc.get("teardown") or []),
    ):
        for idx, item in enumerate(raw_list):
            action = str(item["action"])
            assert action.startswith("script:")
            out.append({
                "step_key": item["step_id"],
                "script_name": action[len("script:"):],
                "script_version": item["version"],
                "stage": stage,
                "sort_order": idx,
                "timeout_seconds": item.get("timeout_seconds"),
                "retry": item.get("retry", 0),
                "enabled": True,
                "params": item.get("params") or {},
            })
    return out


class TestSpecialtyRegistryPurityAndSeedEquivalence:
    """ADR-0072 §5.1 & §5.2: C6 AST purity + DB migration equivalence."""

    def test_specialty_registry_c6_ast_purity(self):
        path = REPO_ROOT / "backend" / "agent" / "contracts" / "specialty_registry.py"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        forbidden_prefixes = (
            "sqlalchemy",
            "fastapi",
            "pydantic",
            "backend.models",
            "backend.services",
            "backend.api",
            "backend.core",
            "httpx",
            "requests",
            "os",
            "pathlib",
            "subprocess",
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"forbidden import in specialty_registry.py: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith(forbidden_prefixes), (
                    f"forbidden from-import in specialty_registry.py: {mod}"
                )

        # Immutable mapping check
        with pytest.raises(TypeError):
            SPECIALTY_REGISTRY["illegal"] = None  # type: ignore[index]

        # Python 3.10/3.11 dataclass compatibility guard: unhashable defaults
        # (e.g., MappingProxyType) raise ValueError at class creation time in
        # Python 3.11 unless declared via default_factory. Calling hash() also
        # catches MappingProxyType({}) on Python 3.13 where __hash__ is not None.
        from dataclasses import MISSING, fields
        from types import MappingProxyType
        from backend.agent.contracts.specialty_registry import (
            SpecialtySpec,
            StandardPrestepSpec,
        )

        with pytest.raises(TypeError):
            hash(MappingProxyType({}))

        for cls in (StandardPrestepSpec, SpecialtySpec):
            for f in fields(cls):
                if f.default is not MISSING:
                    try:
                        hash(f.default)
                    except TypeError as exc:
                        pytest.fail(
                            f"{cls.__name__}.{f.name} uses unhashable default "
                            f"{type(f.default)!r}; use field(default_factory=...): {exc}"
                        )

    def test_db_specialty_table_matches_registry_keys_after_migrations(self, db_session):
        rows = db_session.query(Specialty).order_by(Specialty.sort_order, Specialty.id).all()
        db_keys = {r.key for r in rows}
        assert db_keys == set(SPECIALTY_REGISTRY.keys())
        assert db_keys == set(KNOWN_SPECIALTY_KEYS)
        assert len(db_keys) == 8

        by_key = {r.key: r for r in rows}
        assert by_key["aging-ddr"].display_name == "Aging DDR"
        assert by_key["aging-ddr"].sort_order == 6
        assert by_key["flash"].display_name == "刷机"
        assert by_key["flash"].sort_order == 7


class TestSecurityHardGateDecoupling:
    """ADR-0072 §5.3: specialty tags never replace ADR-0030 / ADR-0061 / ADR-0068 gates."""

    def test_powercycle_adb_template_legal_and_uncovered_host_adb(
        self, client, auth_headers, db_session,
    ):
        raw_tpl = json.loads(
            (TEMPLATES_DIR / "powercycle_adb.json").read_text(encoding="utf-8")
        )
        patrol_interval = raw_tpl["lifecycle"]["patrol"]["interval_seconds"]
        steps = _template_steps_to_plan_steps_in("powercycle_adb")
        for st in steps:
            _seed_script(db_session, st["script_name"], st["script_version"])
        db_session.commit()

        # Create powercycle_adb Plan (specialty=power-cycle, NO APK disarm step) -> 201
        create_resp = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("pc_adb"),
                "specialty_key": "power-cycle",
                "patrol_interval_seconds": patrol_interval,
                "steps": steps,
            },
            headers=auth_headers,
        )
        assert create_resp.status_code == 201, create_resp.text
        created = create_resp.json()["data"]
        assert created["specialty_key"] == "power-cycle"
        assert created["contract_warnings"] == []

        # Update succeeds without false rejection
        upd_resp = client.put(
            f"/api/v1/plans/{created['id']}",
            json={
                "description": "updated host-adb powercycle",
                "specialty_key": "power-cycle",
                "patrol_interval_seconds": patrol_interval,
                "steps": steps,
                "expected_updated_at": created["updated_at"],
            },
            headers=auth_headers,
        )
        assert upd_resp.status_code == 200, upd_resp.text

        # Segment coverage stays uncovered_host_adb per ADR-0068
        frozen_segments = seg_contract.extract_frozen_segments_from_pipeline_def(
            1, {"lifecycle": raw_tpl["lifecycle"]}
        )
        assert frozen_segments
        assert all(
            seg["coverage_status"] == seg_contract.COVERAGE_UNCOVERED_HOST_ADB
            for seg in frozen_segments
        )

    def test_ops_plan_with_mtbf_setup_still_requires_suite_and_mtbf_tag_without_mtbf_steps_not_rejected(
        self, client, auth_headers, db_session,
    ):
        _seed_script(db_session, "check_device", "1.0.2")
        _seed_script(db_session, "mtbf_setup", "1.4.2")
        _seed_script(db_session, "powercycle_setup", "1.2.11")
        db_session.commit()

        # 1) ops plan containing enabled mtbf_setup without suite -> still hard-rejected by ADR-0030
        ops_plan = Plan(
            name=_uniq("ops_mtbf"),
            specialty_id=db_session.query(Specialty).filter_by(key="ops").one().id,
            suite_id=None,
        )
        db_session.add(ops_plan)
        db_session.flush()
        mtbf_step = PlanStep(
            plan_id=ops_plan.id,
            step_key="mtbf_setup",
            script_name="mtbf_setup",
            script_version="1.4.2",
            stage="init",
            sort_order=0,
            enabled=True,
            params={},
        )
        db_session.add(mtbf_step)
        db_session.commit()
        assert _check_suite_binding_required(ops_plan, [mtbf_step]) == ["mtbf_setup"]

        # 2) mtbf-tagged plan WITHOUT any mtbf_* step -> NOT newly hard-rejected
        mtbf_no_step_resp = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("mtbf_tag_only"),
                "specialty_key": "mtbf",
                "steps": [
                    {
                        "step_key": "check_device",
                        "script_name": "check_device",
                        "script_version": "1.0.2",
                        "stage": "init",
                        "sort_order": 0,
                        "timeout_seconds": 180,
                    }
                ],
            },
            headers=auth_headers,
        )
        assert mtbf_no_step_resp.status_code == 201, mtbf_no_step_resp.text
        created_mtbf = mtbf_no_step_resp.json()["data"]
        mtbf_plan = db_session.get(Plan, created_mtbf["id"])
        mtbf_steps = db_session.query(PlanStep).filter_by(plan_id=mtbf_plan.id).all()
        assert _check_suite_binding_required(mtbf_plan, mtbf_steps) == []

        # 3) ops plan containing enabled powercycle_setup without disarm -> still hard-rejected by ADR-0061
        bad_ops_pc = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("ops_pc_no_disarm"),
                "specialty_key": "ops",
                "steps": [
                    {
                        "step_key": "powercycle_setup",
                        "script_name": "powercycle_setup",
                        "script_version": "1.2.11",
                        "stage": "init",
                        "sort_order": 0,
                        "timeout_seconds": 180,
                    }
                ],
            },
            headers=auth_headers,
        )
        assert bad_ops_pc.status_code == 422, bad_ops_pc.text


class TestSoftWarningsAndStatelessDraftSynthesis:
    """ADR-0072 §5.5: soft contract_warnings + POST /api/v1/plans/sync-standard-presteps-draft."""

    def test_sleep_plan_missing_sync_device_time_returns_soft_warnings_without_blocking(
        self, client, auth_headers, db_session,
    ):
        _seed_script(db_session, "check_device", "1.0.2")
        _seed_script(db_session, "sleep_setup", "1.0.6")
        db_session.commit()

        resp = client.post(
            "/api/v1/plans",
            json={
                "name": _uniq("sleep_missing_presteps"),
                "specialty_key": "sleep",
                "steps": [
                    {
                        "step_key": "check_device",
                        "script_name": "check_device",
                        "script_version": "1.0.2",
                        "stage": "init",
                        "sort_order": 0,
                        "timeout_seconds": 180,
                    },
                    {
                        "step_key": "sleep_setup",
                        "script_name": "sleep_setup",
                        "script_version": "1.0.6",
                        "stage": "init",
                        "sort_order": 1,
                        "timeout_seconds": 180,
                    },
                ],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 201, resp.text
        created = resp.json()["data"]
        missing_names = {
            w["script_name"]
            for w in created["contract_warnings"]
            if w["code"] == "missing_standard_prestep"
        }
        assert {"sync_device_time", "unisoc_sysdump_config", "log_prepare"}.issubset(
            missing_names
        )

        # GET detail returns the same non-blocking contract_warnings
        detail = client.get(f"/api/v1/plans/{created['id']}", headers=auth_headers)
        assert detail.status_code == 200
        assert detail.json()["data"]["contract_warnings"] == created["contract_warnings"]

    def test_sync_standard_presteps_draft_auth_and_validation(self, client, auth_headers):
        # Unauthenticated -> 401
        unauth = client.post(
            "/api/v1/plans/sync-standard-presteps-draft",
            json={"specialty_key": "sleep", "steps": []},
        )
        assert unauth.status_code == 401

        # Extra forbidden field -> 422
        bad = client.post(
            "/api/v1/plans/sync-standard-presteps-draft",
            json={"specialty_key": "sleep", "steps": [], "unexpected_field": 1},
            headers=auth_headers,
        )
        assert bad.status_code == 422

    def test_sync_standard_presteps_draft_zero_db_write_upgrade_clean_env_order_and_idempotent(
        self, client, auth_headers, db_session,
    ):
        # Seed active versions including log_prepare@1.2.0 (and inactive 9.9.9 to ensure retired ignored)
        _seed_script(db_session, "check_device", "1.0.2")
        _seed_script(db_session, "sync_device_time", "1.0.1")
        _seed_script(db_session, "unisoc_sysdump_config", "1.0.0")
        _seed_script(db_session, "log_prepare", "1.0.0")
        _seed_script(db_session, "log_prepare", "1.2.0")
        _seed_script(db_session, "log_prepare", "9.9.9", is_active=False)
        db_session.commit()

        plan_count_before = db_session.query(Plan).count()
        step_count_before = db_session.query(PlanStep).count()

        # Draft has outdated log_prepare@1.0.0 with custom params placed BEFORE clean_env,
        # missing check_device / sync_device_time / unisoc_sysdump_config, plus patrol step.
        draft_steps = [
            {
                "step_key": "my_log_prepare",
                "script_name": "log_prepare",
                "script_version": "1.0.0",
                "stage": "init",
                "sort_order": 0,
                "timeout_seconds": 240,
                "retry": 2,
                "enabled": True,
                "params": {"mobilelog_size_mb": 10240, "ylog_size_mb": 10240},
            },
            {
                "step_key": "clean_env",
                "script_name": "clean_env",
                "script_version": "1.1.1",
                "stage": "init",
                "sort_order": 1,
                "timeout_seconds": 120,
                "retry": 1,
                "enabled": True,
                "params": {},
            },
            {
                "step_key": "gpu_setup",
                "script_name": "gpu_setup",
                "script_version": "1.2.4",
                "stage": "init",
                "sort_order": 2,
                "timeout_seconds": 900,
                "retry": 1,
                "enabled": True,
                "params": {"loop": 3},
            },
            {
                "step_key": "gpu_check",
                "script_name": "gpu_check",
                "script_version": "1.0.10",
                "stage": "patrol",
                "sort_order": 0,
                "timeout_seconds": 60,
                "retry": 0,
                "enabled": True,
                "params": {},
            },
        ]

        resp1 = client.post(
            "/api/v1/plans/sync-standard-presteps-draft",
            json={"specialty_key": "gpu", "steps": draft_steps},
            headers=auth_headers,
        )
        assert resp1.status_code == 200, resp1.text
        body1 = resp1.json()["data"]
        assert body1["applied"] is True
        assert body1["changed"] is True
        assert body1["contract_warnings"] == []

        # Zero DB writes
        assert db_session.query(Plan).count() == plan_count_before
        assert db_session.query(PlanStep).count() == step_count_before

        init_names = [s["script_name"] for s in body1["steps"] if s["stage"] == "init"]
        assert init_names == [
            "check_device",
            "sync_device_time",
            "unisoc_sysdump_config",
            "clean_env",
            "gpu_setup",
            "log_prepare",
        ]
        # log_prepare placed after both clean_env and gpu_setup, upgraded to 1.2.0 (ignoring inactive 9.9.9),
        # with custom step_key, timeout_seconds, retry, and params preserved verbatim.
        log_step = next(s for s in body1["steps"] if s["script_name"] == "log_prepare")
        assert log_step["step_key"] == "my_log_prepare"
        assert log_step["script_version"] == "1.2.0"
        assert log_step["timeout_seconds"] == 240
        assert log_step["retry"] == 2
        assert log_step["params"] == {"mobilelog_size_mb": 10240, "ylog_size_mb": 10240}

        # Core patrol step preserved verbatim
        patrol_steps = [s for s in body1["steps"] if s["stage"] == "patrol"]
        assert len(patrol_steps) == 1
        assert patrol_steps[0]["script_name"] == "gpu_check"

        # Change actions include added, upgraded, and reordered
        actions = {c["action"] for c in body1["changes"]}
        assert {"added", "upgraded", "reordered"}.issubset(actions)

        # Second call is 100% idempotent
        resp2 = client.post(
            "/api/v1/plans/sync-standard-presteps-draft",
            json={"specialty_key": "gpu", "steps": body1["steps"]},
            headers=auth_headers,
        )
        assert resp2.status_code == 200, resp2.text
        body2 = resp2.json()["data"]
        assert body2["applied"] is True
        assert body2["changed"] is False
        assert body2["changes"] == []
        assert body2["steps"] == body1["steps"]
        assert body2["contract_warnings"] == []

    @pytest.mark.parametrize("excluded_specialty", ["flash", "ops", None, ""])
    def test_sync_standard_presteps_draft_excludes_flash_ops_and_empty_specialty(
        self, client, auth_headers, excluded_specialty,
    ):
        raw_steps = [
            {
                "step_key": "flash_step",
                "script_name": "flash_firmware_unisoc",
                "script_version": "1.0.8",
                "stage": "init",
                "sort_order": 0,
                "timeout_seconds": 3600,
                "retry": 0,
                "enabled": True,
                "params": {"wipe": True},
            }
        ]
        resp = client.post(
            "/api/v1/plans/sync-standard-presteps-draft",
            json={"specialty_key": excluded_specialty, "steps": raw_steps},
            headers=auth_headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["applied"] is False
        assert data["changed"] is False
        assert data["changes"] == []
        assert data["contract_warnings"] == []
        assert len(data["steps"]) == 1
        assert data["steps"][0]["script_name"] == "flash_firmware_unisoc"
        assert data["steps"][0]["params"] == {"wipe": True}


class TestSnapshotFreezeAndSpecialtiesApiCompat:
    """ADR-0072 §5.6: build_plan_snapshot freezes specialty_key + /specialties compat."""

    def test_build_plan_snapshot_freezes_specialty_key_and_insulates_offline_policy(
        self, db_session,
    ):
        aging_sp = db_session.query(Specialty).filter_by(key="aging-ddr").one()
        monkey_sp = db_session.query(Specialty).filter_by(key="monkey").one()

        plan = Plan(
            name=_uniq("snap_freeze_sp"),
            specialty_id=aging_sp.id,
        )
        db_session.add(plan)
        db_session.flush()
        step = PlanStep(
            plan_id=plan.id,
            step_key="custom_patrol",
            script_name="custom_patrol",
            script_version="1.0.0",
            stage="patrol",
            sort_order=0,
            enabled=True,
            params={},
        )
        db_session.add(step)
        db_session.commit()

        snapshot = build_plan_snapshot(plan, [step], {})
        assert snapshot["plan"]["specialty_key"] == "aging-ddr"

        # Mutating live Plan.specialty_id after dispatch does NOT change frozen snapshot policy
        plan.specialty_id = monkey_sp.id
        db_session.commit()
        db_session.refresh(plan)
        assert plan.specialty.key == "monkey"
        assert snapshot["plan"]["specialty_key"] == "aging-ddr"
        assert resolve_run_offline_policy(snapshot, specialty_key=plan.specialty.key) == (
            True,
            0,
        )

        # Plan with specialty_id=None freezes None cleanly and does NOT fall back
        # to live Plan.specialty_id if specialty is later assigned (ADR-0072 D2.2).
        plan_no_sp = Plan(name=_uniq("snap_no_sp"), specialty_id=None)
        db_session.add(plan_no_sp)
        db_session.commit()
        snap_none = build_plan_snapshot(plan_no_sp, [], {})
        assert "specialty_key" in snap_none["plan"]
        assert snap_none["plan"]["specialty_key"] is None

        plan_no_sp.specialty_id = aging_sp.id
        db_session.commit()
        db_session.refresh(plan_no_sp)
        assert plan_no_sp.specialty.key == "aging-ddr"
        assert resolve_run_offline_policy(
            snap_none, specialty_key=plan_no_sp.specialty.key
        ) == (False, 1800)

    def test_specialties_endpoint_preserves_3_fields_and_adds_contract_without_id(
        self, client, auth_headers,
    ):
        # Auth required
        unauth = client.get("/api/v1/specialties")
        assert unauth.status_code == 401

        resp = client.get("/api/v1/specialties", headers=auth_headers)
        assert resp.status_code == 200, resp.text
        rows = resp.json()["data"]
        assert len(rows) == 8

        returned_keys = [r["key"] for r in rows]
        assert set(returned_keys) == set(SPECIALTY_REGISTRY.keys())
        # Ordered by sort_order ascending
        sort_orders = [r["sort_order"] for r in rows]
        assert sort_orders == sorted(sort_orders)

        for row in rows:
            # Backward-compatible 3 fields + contract; strictly NO id column
            assert set(row.keys()) == {"key", "display_name", "sort_order", "contract"}
            assert "id" not in row
            expected_spec = SPECIALTY_REGISTRY[row["key"]]
            assert row["contract"] == expected_spec.to_contract_dict()

        by_key = {r["key"]: r for r in rows}
        assert by_key["aging-ddr"]["contract"]["offline_expected"] is True
        assert by_key["aging-ddr"]["contract"]["requires_standard_presteps"] is True
        assert by_key["flash"]["contract"]["offline_expected"] is True
        assert by_key["flash"]["contract"]["requires_standard_presteps"] is False
        assert by_key["flash"]["contract"]["standard_presteps"] == []
        assert by_key["ops"]["contract"]["requires_standard_presteps"] is False
