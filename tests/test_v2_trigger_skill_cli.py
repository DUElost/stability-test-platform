"""Offline contract tests for V2-S5 U4: v2-plan-trigger Skill & stdlib CLI (#4688)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml

from tools.dev.source_anchor import SourceGuard

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / ".claude" / "skills" / "v2-plan-trigger"
SKILL_MD = SKILL_DIR / "SKILL.md"
AGENTS_SKILL_MD = REPO_ROOT / ".agents" / "skills" / "v2-plan-trigger" / "SKILL.md"
CLI_PATH = SKILL_DIR / "scripts" / "v2_trigger.py"
AGENT_NOTE = REPO_ROOT / "docs" / "notes" / "architecture" / "2026-12-30-v2-s5-u4-trigger-skill-cli.md"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _base_env(base_url: str, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "STP_BASE_URL": base_url,
    }
    env.update(extra)
    return env


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(CLI_PATH), *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )


class _MockControlPlane:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.routes: dict[tuple[str, str], Any] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed = urlsplit(self.path)
                record = {
                    "method": self.command,
                    "path": parsed.path,
                    "query": parsed.query,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": raw_body,
                }
                outer.requests.append(record)
                handler = outer.routes.get((self.command, parsed.path))
                if handler is None:
                    status, body = 404, {"detail": {"code": "NOT_FOUND", "message": "not found"}}
                else:
                    status, body = handler(record)
                encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:  # noqa: N802
                self._handle()

            def do_POST(self) -> None:  # noqa: N802
                self._handle()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _MockControlPlane:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)


def test_cli_uses_only_python_stdlib() -> None:
    source = CLI_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CLI_PATH))
    stdlib = sys.stdlib_module_names
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import forbidden in standalone CLI: {node.module}"
            assert node.module is not None
            imported.add(node.module.split(".", 1)[0])
    non_stdlib = sorted(name for name in imported if name not in stdlib)
    assert non_stdlib == [], f"non-stdlib imports found: {non_stdlib}"

    # Verify the script compiles and prints help under Python isolated mode (-I -S).
    proc = subprocess.run(
        [sys.executable, "-I", "-S", str(CLI_PATH), "--help"],
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for subcmd in ("catalog", "devices", "preview", "dispatch"):
        assert subcmd in proc.stdout


def test_skill_frontmatter_symlink_and_content_hygiene() -> None:
    assert SKILL_MD.is_file()
    assert AGENTS_SKILL_MD.is_file()
    assert os.path.samefile(SKILL_MD, AGENTS_SKILL_MD)

    skill_text = SKILL_MD.read_text(encoding="utf-8")
    gov_mod = _load_module(
        "stp_check_governance_surface_u4",
        REPO_ROOT / "tools" / "dev" / "check_governance_surface.py",
    )
    assert gov_mod.check_skill_frontmatter("v2-plan-trigger", skill_text) == []

    # Full YAML parse check in addition to S7 regex check.
    match = re.match(r"^---\n(.*?)\n---\n", skill_text, re.DOTALL)
    assert match is not None
    fm = yaml.safe_load(match.group(1))
    assert fm["name"] == "v2-plan-trigger"
    assert isinstance(fm["description"], str) and fm["description"].strip()

    # Content hygiene via real check-internal-ip-leak.py scanner.
    leak_mod = _load_module(
        "stp_check_internal_ip_leak_u4",
        REPO_ROOT / "tools" / "dev" / "check-internal-ip-leak.py",
    )
    for path in (SKILL_MD, CLI_PATH, AGENT_NOTE):
        rel = str(path.relative_to(REPO_ROOT))
        hits = leak_mod.scan_text(path.read_text(encoding="utf-8"), rel)
        assert hits == [], f"ip/serial leak hit in {rel}: {hits}"

    # Verify required SOP invariants and ADR-0059 strength-word discipline via SourceGuard.
    skill_guard = SourceGuard.of_repo_path(
        SKILL_MD.relative_to(REPO_ROOT)
    ).anchored("name: v2-plan-trigger")
    for required_token in (
        "v2_enabled=false",
        "STP_BASE_URL",
        "application/x-www-form-urlencoded",
        "sync_device_time@1.0.1",
        "Asia/Shanghai",
        "skip_disarm",
        "firmware_object_key",
        "firmware_manifest_sha256",
        "vbus_slot",
        "network_pool_id",
        "suite_id",
        "confirmation_items",
        "confirmation_fingerprint",
        "V2_TRIGGER_CONFIRMATION_DRIFT",
        "idempotency_key",
        "plan_run_id",
        "monitor_url",
        "delivery_url",
        "https://stp.example.invalid",
        "dev-demo-01",
    ):
        assert required_token in skill_guard.text, f"SKILL.md missing required token: {required_token}"

    for banned_word in ("严禁", "禁止", "应当", "务必"):
        skill_guard.assert_absent(
            banned_word,
            why=f"ADR-0059 写作约定不得使用强度词 {banned_word!r}",
        )


def test_auth_token_form_urlencoded_and_bearer_without_cookies() -> None:
    with _MockControlPlane() as cp:
        secret_pw = "demo-pass-not-real-9876"
        issued_token = "tok-demo-access-value-xyz"

        def token_handler(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            return 200, {
                "access_token": issued_token,
                "refresh_token": "tok-demo-refresh-value-abc",
                "token_type": "bearer",
            }

        cp.routes[("POST", "/api/v1/auth/token")] = token_handler
        cp.routes[("GET", "/api/v2/triggers/catalog")] = lambda req: (
            200,
            {"data": {"v2_enabled": True, "projects": []}, "error": None},
        )

        proc = _run_cli(
            ["catalog"],
            env=_base_env(cp.base_url, STP_USERNAME="operator-demo", STP_PASSWORD=secret_pw),
        )
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout) == {"v2_enabled": True, "projects": []}
        assert secret_pw not in proc.stdout and secret_pw not in proc.stderr
        assert issued_token not in proc.stdout and issued_token not in proc.stderr

        assert len(cp.requests) == 2
        tok_req, cat_req = cp.requests
        assert tok_req["method"] == "POST"
        assert tok_req["path"] == "/api/v1/auth/token"
        assert "application/x-www-form-urlencoded" in tok_req["headers"].get("content-type", "")
        assert "application/json" not in tok_req["headers"].get("content-type", "")
        form = parse_qs(tok_req["body"].decode("utf-8"))
        assert form == {"username": ["operator-demo"], "password": [secret_pw]}

        assert cat_req["path"] == "/api/v2/triggers/catalog"
        assert cat_req["headers"].get("authorization") == f"Bearer {issued_token}"
        assert "cookie" not in cat_req["headers"]


def test_bearer_token_env_skips_auth_endpoint_and_catalog_disabled_notice() -> None:
    with _MockControlPlane() as cp:
        cp.routes[("GET", "/api/v2/triggers/catalog")] = lambda req: (
            200,
            {"data": {"v2_enabled": False, "degraded": True, "projects": []}, "error": None},
        )
        proc = _run_cli(
            ["catalog"],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="preset-tok-demo"),
        )
        assert proc.returncode == 0
        out = json.loads(proc.stdout)
        assert out["v2_enabled"] is False
        assert "v2_enabled=false" in proc.stderr
        assert [r["path"] for r in cp.requests] == ["/api/v2/triggers/catalog"]
        assert cp.requests[0]["headers"].get("authorization") == "Bearer preset-tok-demo"


def test_devices_repeats_query_params_without_brackets() -> None:
    with _MockControlPlane() as cp:
        cp.routes[("GET", "/api/v2/triggers/devices")] = lambda req: (
            200,
            {"data": {"v2_enabled": True, "total": 2, "devices": []}, "error": None},
        )
        proc = _run_cli(
            [
                "devices",
                "--device-ids", "1,2",
                "--device-ids", "3",
                "--serials", "dev-demo-01,dev-demo-02",
                "--serials", "dev-demo-01",
                "--platform", "mtk",
                "--limit", "50",
            ],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="preset-tok-demo"),
        )
        assert proc.returncode == 0, proc.stderr
        assert len(cp.requests) == 1
        raw_query = cp.requests[0]["query"]
        assert "[" not in raw_query and "]" not in raw_query
        assert "%5B" not in raw_query and "%5D" not in raw_query
        parsed = parse_qs(raw_query)
        assert parsed == {
            "device_ids": ["1", "2", "3"],
            "serials": ["dev-demo-01", "dev-demo-02"],
            "platform": ["mtk"],
            "limit": ["50"],
        }


def test_preview_file_and_stdin_and_dispatch_closure(tmp_path: Path) -> None:
    fp = "stp-v2-trigger-v1:" + "a" * 64
    payload_obj = {
        "mode": "declarative",
        "specialty_key": "monkey",
        "project_id": 1,
        "serials": ["dev-demo-01"],
        "network_pool_id": 2,
        "steps": [
            {
                "stage": "WORKFLOW_STAGE_PRE_TEST",
                "action": "script:sync_device_time",
                "action_version": "1.0.1",
                "params": {"timezone": "Asia/Shanghai"},
            }
        ],
    }
    payload_file = tmp_path / "req.json"
    payload_file.write_text(json.dumps(payload_obj), encoding="utf-8")

    with _MockControlPlane() as cp:
        cp.routes[("POST", "/api/v2/triggers/preview")] = lambda req: (
            200,
            {
                "data": {
                    "v2_enabled": True,
                    "confirmation_fingerprint": fp,
                    "confirmation_items": [{"code": "POOL", "title": "WiFi pool", "detail": "id=2", "severity": "info"}],
                    "fatal_blockers": [],
                },
                "error": None,
            },
        )
        cp.routes[("POST", "/api/v2/triggers/dispatch")] = lambda req: (
            200,
            {
                "data": {
                    "v2_enabled": True,
                    "plan_run_id": 901,
                    "root_plan_run_id": 901,
                    "status": "QUEUED",
                    "idempotent_replay": False,
                    "monitor_url": "/execution/plan-runs/901?section=monitoring",
                    "delivery_url": "/execution/plan-runs/901?section=delivery",
                },
                "error": None,
            },
        )

        # Preview from file
        prev_file = _run_cli(
            ["preview", "--payload", str(payload_file)],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert prev_file.returncode == 0, prev_file.stderr
        prev_data = json.loads(prev_file.stdout)
        assert prev_data["confirmation_fingerprint"] == fp
        assert len(prev_data["confirmation_items"]) == 1
        assert json.loads(cp.requests[0]["body"].decode("utf-8")) == payload_obj

        # Preview from stdin
        prev_stdin = _run_cli(
            ["preview"],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
            stdin_text=json.dumps(payload_obj),
        )
        assert prev_stdin.returncode == 0, prev_stdin.stderr
        assert json.loads(cp.requests[1]["body"].decode("utf-8")) == payload_obj

        # Dispatch without fingerprint must fail locally with 0 HTTP requests
        count_before = len(cp.requests)
        missing = _run_cli(
            ["dispatch", "--payload", str(payload_file)],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert missing.returncode == 2
        assert json.loads(missing.stderr)["error"]["code"] == "MISSING_CONFIRMATION_FINGERPRINT"
        assert len(cp.requests) == count_before

        # Dispatch with conflicting flag vs payload fingerprint must fail locally with 0 HTTP requests
        conflict_file = tmp_path / "req_fp.json"
        conflict_file.write_text(
            json.dumps({**payload_obj, "confirmation_fingerprint": fp}),
            encoding="utf-8",
        )
        fp_conflict = _run_cli(
            ["dispatch", "--payload", str(conflict_file), "--fingerprint", "stp-v2-trigger-v1:" + "b" * 64],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert fp_conflict.returncode == 2
        assert json.loads(fp_conflict.stderr)["error"]["code"] == "CONFIRMATION_FINGERPRINT_CONFLICT"
        assert len(cp.requests) == count_before

        # Dispatch with --fingerprint and --idempotency-key
        ok_proc = _run_cli(
            [
                "dispatch",
                "--payload", str(payload_file),
                "--fingerprint", fp,
                "--idempotency-key", "idem-demo-01",
            ],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert ok_proc.returncode == 0, ok_proc.stderr
        sent = json.loads(cp.requests[-1]["body"].decode("utf-8"))
        assert sent["confirmation_fingerprint"] == fp
        assert sent["idempotency_key"] == "idem-demo-01"
        out = json.loads(ok_proc.stdout)
        assert out["plan_run_id"] == 901
        assert out["monitor_url"] == "/execution/plan-runs/901?section=monitoring"
        assert out["delivery_url"] == "/execution/plan-runs/901?section=delivery"

        # Dispatch with embedded confirmation_fingerprint in payload
        embed_proc = _run_cli(
            ["dispatch", "--payload", str(conflict_file)],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert embed_proc.returncode == 0, embed_proc.stderr
        assert json.loads(cp.requests[-1]["body"].decode("utf-8"))["confirmation_fingerprint"] == fp


def test_dispatch_409_drift_idempotency_conflict_and_503_abort_without_retry(tmp_path: Path) -> None:
    fp = "stp-v2-trigger-v1:" + "c" * 64
    leaked_new_fp = "stp-v2-trigger-v1:" + "d" * 64
    payload_file = tmp_path / "req.json"
    payload_file.write_text(
        json.dumps({"mode": "declarative", "specialty_key": "monkey", "confirmation_fingerprint": fp}),
        encoding="utf-8",
    )

    with _MockControlPlane() as cp:
        cp.routes[("POST", "/api/v2/triggers/dispatch")] = lambda req: (
            409,
            {
                "detail": {
                    "code": "V2_TRIGGER_CONFIRMATION_DRIFT",
                    "message": "state drifted",
                    "requires_preview": True,
                    "confirmation_fingerprint": leaked_new_fp,
                }
            },
        )
        drift = _run_cli(
            ["dispatch", "--payload", str(payload_file)],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert drift.returncode == 3
        assert drift.stdout == ""
        err = json.loads(drift.stderr)["error"]
        assert err["code"] == "V2_TRIGGER_CONFIRMATION_DRIFT"
        assert err["requires_preview"] is True
        assert err["retry_performed"] is False
        assert leaked_new_fp not in drift.stderr
        assert [r["path"] for r in cp.requests] == ["/api/v2/triggers/dispatch"]

        cp.requests.clear()
        cp.routes[("POST", "/api/v2/triggers/dispatch")] = lambda req: (
            409,
            {
                "detail": {
                    "code": "V2_TRIGGER_IDEMPOTENCY_CONFLICT",
                    "message": "key already used with different fingerprint",
                }
            },
        )
        idem = _run_cli(
            ["dispatch", "--payload", str(payload_file), "--idempotency-key", "idem-dup"],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert idem.returncode == 3
        assert json.loads(idem.stderr)["error"]["code"] == "V2_TRIGGER_IDEMPOTENCY_CONFLICT"
        assert [r["path"] for r in cp.requests] == ["/api/v2/triggers/dispatch"]

        cp.requests.clear()
        cp.routes[("POST", "/api/v2/triggers/dispatch")] = lambda req: (
            503,
            {
                "detail": {
                    "code": "V2_TRIGGER_DISABLED",
                    "message": "V2 trigger API is disabled",
                }
            },
        )
        disabled = _run_cli(
            ["dispatch", "--payload", str(payload_file)],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert disabled.returncode == 4
        assert json.loads(disabled.stderr)["error"]["code"] == "V2_TRIGGER_DISABLED"
        assert [r["path"] for r in cp.requests] == ["/api/v2/triggers/dispatch"]


def test_secret_redaction_and_base_url_safety() -> None:
    secret_pw = "ultra-secret-pw-42"
    secret_tok = "ultra-secret-bearer-token-99"
    secret_field = "ultra-secret-api-value-77"

    with _MockControlPlane() as cp:
        cp.routes[("POST", "/api/v1/auth/token")] = lambda req: (
            401,
            {"detail": f"bad credentials password={secret_pw}"},
        )
        auth_fail = _run_cli(
            ["catalog"],
            env=_base_env(cp.base_url, STP_USERNAME="op", STP_PASSWORD=secret_pw),
        )
        assert auth_fail.returncode == 1
        assert secret_pw not in auth_fail.stdout
        assert secret_pw not in auth_fail.stderr
        assert "***REDACTED***" in auth_fail.stderr

        cp.requests.clear()
        cp.routes[("POST", "/api/v2/triggers/preview")] = lambda req: (
            200,
            {
                "data": {
                    "v2_enabled": True,
                    "nested": {
                        "password": secret_pw,
                        "token": secret_tok,
                        "secret": secret_field,
                        "authorization": f"Bearer {secret_tok}",
                    },
                    "note": f"echoed Bearer {secret_tok} and {secret_pw}",
                },
                "error": None,
            },
        )
        prev = _run_cli(
            ["preview"],
            env=_base_env(cp.base_url, STP_BEARER_TOKEN=secret_tok, STP_PASSWORD=secret_pw),
            stdin_text="{}",
        )
        assert prev.returncode == 0
        for leaked in (secret_pw, secret_tok, secret_field):
            assert leaked not in prev.stdout
            assert leaked not in prev.stderr
        parsed = json.loads(prev.stdout)
        assert parsed["nested"]["password"] == "***REDACTED***"
        assert parsed["nested"]["token"] == "***REDACTED***"
        assert parsed["nested"]["secret"] == "***REDACTED***"
        assert parsed["nested"]["authorization"] == "***REDACTED***"

    # Reject non-http(s) scheme and embedded userinfo locally (0 network calls).
    for bad_url in (
        "file:///etc/passwd",
        f"https://op:{secret_pw}@stp.example.invalid",
    ):
        proc = _run_cli(
            ["catalog"],
            env=_base_env(bad_url, STP_BEARER_TOKEN="tok-demo"),
        )
        assert proc.returncode == 2
        assert secret_pw not in proc.stderr
        assert secret_pw not in proc.stdout
