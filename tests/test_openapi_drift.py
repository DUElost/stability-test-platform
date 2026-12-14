"""V2 OpenAPI 3.1 唯一契约与自动生成前端类型零漂移测试（ADR-0078 D1）。"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools.dev import export_openapi

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_export_openapi_self_test_passes():
    assert export_openapi.run_self_test() == 0


def test_committed_openapi_schema_is_valid_31_with_v2_routes():
    openapi_path = REPO_ROOT / "contracts" / "openapi" / "openapi.json"
    ts_path = REPO_ROOT / "frontend" / "src" / "utils" / "api" / "generated" / "schema.d.ts"
    assert openapi_path.exists(), "contracts/openapi/openapi.json missing"
    assert ts_path.exists(), "frontend/src/utils/api/generated/schema.d.ts missing"

    raw = openapi_path.read_bytes()
    parsed, issues = export_openapi.validate_openapi_document(raw)
    assert issues == []
    assert parsed is not None
    assert str(parsed["openapi"]).startswith("3.1.")
    paths = parsed["paths"]
    for expected in (
        "/api/v2/artifacts/presign-upload",
        "/api/v2/artifacts/complete-upload",
        "/api/v2/artifacts/presign-download",
        "/api/v2/artifacts/infra-health",
        "/api/v2/telemetry/hosts/{host_id}/presence",
        "/api/v2/admission/evaluate/{plan_run_id}",
    ):
        assert expected in paths, f"Expected V2 path {expected!r} missing from openapi.json"


def test_live_fastapi_openapi_matches_committed_contract():
    """在装有 FastAPI 的环境中强制校验实时后端与 contracts/openapi/openapi.json 字节级一致。"""
    if not (export_openapi._safe_has_module("fastapi") and export_openapi._safe_has_module("sqlalchemy")):
        pytest.skip("fastapi/sqlalchemy not installed in current interpreter")

    openapi_path = REPO_ROOT / "contracts" / "openapi" / "openapi.json"
    ts_path = REPO_ROOT / "frontend" / "src" / "utils" / "api" / "generated" / "schema.d.ts"

    live_bytes = export_openapi.export_live_openapi_bytes(REPO_ROOT)
    issues = export_openapi.check_contract_bytes(
        committed_openapi_bytes=openapi_path.read_bytes(),
        committed_ts_bytes=ts_path.read_bytes(),
        live_openapi_bytes=live_bytes,
    )
    assert issues == [], f"OpenAPI drift detected: {issues}"


def test_bare_system_python_self_test_and_cli_no_crash():
    """验证脚本顶层纯标准库：在裸系统 Python 下执行 --self-test 不得抛 ModuleNotFoundError。"""
    sys_python = "/usr/bin/python3"
    if not Path(sys_python).exists():
        pytest.skip("/usr/bin/python3 unavailable")
    proc = subprocess.run(
        [sys_python, str(REPO_ROOT / "tools" / "dev" / "export_openapi.py"), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Bare python self-test failed: {proc.stderr or proc.stdout}"


def test_summarize_openapi_diff_pinpoints_changed_schema_and_path():
    base = {
        "openapi": "3.1.0",
        "paths": {"/api/v2/a": {"get": {"responses": {"200": {"description": "ok"}}}}},
        "components": {
            "schemas": {
                "Sample": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                }
            }
        },
    }
    mutated = json.loads(json.dumps(base))
    mutated["paths"]["/api/v2/b"] = {"post": {"responses": {"200": {"description": "ok"}}}}
    mutated["components"]["schemas"]["Sample"]["properties"]["id"]["type"] = "string"

    diffs = export_openapi.summarize_openapi_diff(mutated, base)
    joined = " | ".join(diffs)
    assert "/api/v2/b" in joined
    assert "Sample" in joined
    assert sys.version_info >= (3, 10)


def test_npm_gen_api_matches_export_openapi_bytes():
    """R2 回归：frontend/package.json 的 npm run gen:api 产出必须与 export_openapi.py 字节级一致。"""
    frontend_dir = REPO_ROOT / "frontend"
    if export_openapi.find_openapi_typescript_bin(frontend_dir) is None:
        pytest.skip("openapi-typescript not installed in frontend/node_modules")

    openapi_path = REPO_ROOT / "contracts" / "openapi" / "openapi.json"
    ts_path = REPO_ROOT / "frontend" / "src" / "utils" / "api" / "generated" / "schema.d.ts"
    expected_bytes = export_openapi.generate_ts_schema_bytes(openapi_path, frontend_dir=frontend_dir)
    assert ts_path.read_bytes() == expected_bytes

    pkg_json = json.loads((frontend_dir / "package.json").read_text(encoding="utf-8"))
    gen_cmd = pkg_json.get("scripts", {}).get("gen:api", "")
    assert "openapi-typescript" in gen_cmd
    assert "--alphabetize" in gen_cmd
