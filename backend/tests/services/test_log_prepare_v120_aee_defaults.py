"""Tests for log_prepare@1.2.0 seed migration and aee_prepare parameter sync."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.models import Plan, PlanStep, Script
from backend.services.script_catalog import sync_scripts_from_manifest
from backend.services.script_params import merge_effective_params

REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_MIGRATION_PATH = (
    REPO_ROOT
    / "backend"
    / "alembic"
    / "versions"
    / "c20261204a1b2_seed_log_prepare_v120_aee_defaults.py"
)


def _load_seed_migration():
    spec = importlib.util.spec_from_file_location(
        "seed_log_prepare_v120_mod", SEED_MIGRATION_PATH
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_seed_migration_v120_idempotent_scan_and_ref_guard(db_session, tmp_path):
    """log_prepare@1.2.0 种子迁移幂等、publish+scan 保留默认、#942 引用守卫生效。"""
    mod = _load_seed_migration()

    assert mod.LOG_PREPARE_V120_DEFAULT_PARAMS == {
        "mobilelog_size_mb": 4096,
        "mtk_auto_start": True,
        "mtk_sublog_cmd": "set_sublog_4_5_0",
        "aee_mode": "3",
        "ylog_size_mb": 4096,
        "ylog_rotate": True,
        "ylog_required_streams": ["android", "kernel"],
    }
    assert mod.LOG_PREPARE_V120_PARAM_SCHEMA["aee_mode"]["default"] == "3"
    assert (
        mod.LOG_PREPARE_V120_PARAM_SCHEMA["mtk_sublog_cmd"]["default"]
        == "set_sublog_4_5_0"
    )

    db_session.query(PlanStep).filter_by(
        script_name="log_prepare", script_version="1.2.0"
    ).delete()
    db_session.query(Script).filter_by(name="log_prepare", version="1.2.0").delete()
    db_session.commit()

    conn = db_session.connection()
    with patch.object(mod.op, "get_bind", return_value=conn):
        mod.upgrade()
        mod.upgrade()
    db_session.commit()

    row = db_session.query(Script).filter_by(name="log_prepare", version="1.2.0").one()
    assert row.default_params == mod.LOG_PREPARE_V120_DEFAULT_PARAMS
    assert row.param_schema == mod.LOG_PREPARE_V120_PARAM_SCHEMA
    assert row.package_sha256 is None

    # --publish + scan 补齐 package_sha256，不覆写 param_schema / default_params
    packer_spec = importlib.util.spec_from_file_location(
        "check_script_packages_mod",
        REPO_ROOT / "tools" / "dev" / "check_script_packages.py",
    )
    assert packer_spec and packer_spec.loader
    csp = importlib.util.module_from_spec(packer_spec)
    packer_spec.loader.exec_module(csp)
    packer = csp._load_packer()

    manifest_doc = json.loads(
        (REPO_ROOT / "tool_manifest.json").read_text(encoding="utf-8")
    )
    lp_entries = [
        e
        for e in manifest_doc["tools"]["log_prepare"]["versions"]
        if e["version"] == "1.2.0"
    ]
    assert len(lp_entries) == 1

    mini_manifest = tmp_path / "manifest.json"
    mini_manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tools": {
                    "log_prepare": {"kind": "script", "versions": lp_entries}
                },
            }
        ),
        encoding="utf-8",
    )
    pkg_root = tmp_path / "packages"
    tar_dest = pkg_root / "log_prepare" / "1.2.0.tar.gz"
    tar_dest.parent.mkdir(parents=True)
    facts = csp.build_family(
        REPO_ROOT / "backend" / "agent" / "scripts" / "log_prepare",
        packer,
        tar_dest,
    )
    assert facts is not None
    assert facts["package_sha256"] == lp_entries[0]["package_sha256"]

    scan_res = sync_scripts_from_manifest(db_session, mini_manifest, pkg_root)
    assert scan_res.conflicts == []
    assert scan_res.package_conflicts == []
    assert scan_res.package_missing == []
    assert scan_res.package_backfilled == 1

    db_session.refresh(row)
    assert row.package_sha256 == lp_entries[0]["package_sha256"]
    assert row.default_params == mod.LOG_PREPARE_V120_DEFAULT_PARAMS
    assert row.param_schema == mod.LOG_PREPARE_V120_PARAM_SCHEMA

    # #942 引用守卫：被 plan_step 引用时禁止改写或停用
    plan = Plan(name="lp-120-ref-guard-plan")
    db_session.add(plan)
    db_session.flush()
    db_session.add(
        PlanStep(
            plan_id=plan.id,
            stage="init",
            sort_order=35,
            step_key="log_prepare",
            script_name="log_prepare",
            script_version="1.2.0",
            params={},
            timeout_seconds=120,
            retry=1,
            enabled=True,
        )
    )
    db_session.commit()

    row.default_params = {}
    db_session.commit()
    conn2 = db_session.connection()
    with patch.object(mod.op, "get_bind", return_value=conn2):
        with pytest.raises(RuntimeError, match="seed migration aborted"):
            mod.upgrade()
        with pytest.raises(RuntimeError, match="seed migration aborted"):
            mod.downgrade()


def test_v120_layering_inherits_aee_defaults_and_allows_overrides():
    """log_prepare@1.2.0 默认注入 aee_mode=3 与 set_sublog_4_5_0，且支持高层覆盖。"""
    mod = _load_seed_migration()
    schema = mod.LOG_PREPARE_V120_PARAM_SCHEMA
    defaults = mod.LOG_PREPARE_V120_DEFAULT_PARAMS

    # 无项目预设、无步骤覆盖：直接使用 1.2.0 script_default
    resolved_default = merge_effective_params(
        schema, defaults, {}, project_preset=None
    )
    assert resolved_default["aee_mode"] == "3"
    assert resolved_default["mtk_sublog_cmd"] == "set_sublog_4_5_0"
    assert resolved_default["mobilelog_size_mb"] == 4096

    # 步骤显式传 null 可关闭 aee_mode 覆盖
    resolved_null = merge_effective_params(
        schema, defaults, {"aee_mode": None}, project_preset=None
    )
    assert resolved_null["aee_mode"] is None
    assert resolved_null["mtk_sublog_cmd"] == "set_sublog_4_5_0"
