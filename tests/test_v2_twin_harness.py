"""Offline isolation/sanitization/replay tests + real isolated full-stack S0 smoke (#4740 U2)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tools.stp_selftest.v2 import (
    ARCHIVE_SCHEMA,
    EXIT_CODES,
    SCENARIOS,
    ArchiveWriter,
    SanitizationError,
    TwinConfig,
    TwinSecrets,
    V2Client,
    assert_sanitized,
    build_sanitized_base_env,
    is_docker_available,
    is_go_available,
    judge_archive,
    summarize_metric_samples,
    validate_and_prepare_run_dir,
)
from tools.stp_selftest.v2.__main__ import main as v2_cli_main
from tools.stp_selftest.v2.__main__ import run_suite
from tools.stp_selftest.v2.archive import ARCHIVE_SCHEMA_VERSION, canonical_json_bytes, sha256_file
from tools.stp_selftest.v2.config import validate_and_prepare_out_dir
from tools.stp_selftest.v2.stack import (
    build_agent_env,
    build_control_plane_env,
    list_run_containers,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_clean_s0_evidence(*, gate_tier: str = "smoke") -> dict[str, Any]:
    return {
        "scenario": "s0_six_stage_delivery",
        "gate_tier": gate_tier,
        "plan_run_id": 42,
        "plan_run_status": "SUCCESS",
        "expected_devices": 50,
        "spawned_processes": 50,
        "completed_jobs": 50,
        "failed_jobs": 0,
        "aborted_jobs": 0,
        "launch_receipt_count": 50,
        "active_leases_after": 0,
        "api_active_leases_after": 0,
        "pg_active_leases_after": 0,
        "open_return_debts": 0,
        "crashes_injected": 4,
        "expected_issue_groups": 2,
        "injected_platforms": ["mtk", "unisoc"],
        "issue_groups_total": 2,
        "verified_representatives": 2,
        "seaweedfs_verified_objects": 2,
        "delivery_projection": {
            "execution_state": "SETTLED",
            "log_convergence_state": "CONVERGED",
            "delivery_state": "READY",
            "requires_gap_confirmation": False,
            "gaps_count": 0,
            "gap_codes": [],
        },
        "freeze_package": {
            "attempted": True,
            "package_id": "dlv_20270102_120000_deadbeef",
            "status": "PENDING_EXPORT",
            "manifest_sha256": "a" * 64,
            "slice_count": 2,
            "slice_platforms": ["mtk", "unisoc"],
            "artifacts_valid": True,
            "detail_verified": True,
            "exports_count": 0,
            "error": "",
        },
        "virtual_adb": {
            "gaps": 0,
            "orphan_processes": 0,
            "total_hosts": 5,
            "total_devices": 50,
        },
        "pg": {
            "deadlocks": 0,
            "xact_commit_delta": 120,
            "tup_inserted_delta": 240,
            "tup_updated_delta": 180,
        },
    }


def _write_synthetic_archive(
    out_dir: Path,
    evidence: dict[str, Any],
    *,
    gate_tier: str = "smoke",
    complete: bool = True,
    tamper_after_index: dict[str, Any] | None = None,
) -> Path:
    writer = ArchiveWriter(out_dir)
    ev_path, ev_sha = writer.write_scenario_evidence("s0_six_stage_delivery", evidence)
    samples = [
        {
            "at": "2027-01-02T10:00:00+00:00",
            "elapsed_s": 0.0,
            "health_ok": True,
            "health_latency_ms": 12.5,
            "cp_rss_mb": 120.0,
            "cp_fd_count": 48,
            "agents_expected": 5,
            "agents_alive": 5,
            "agents_rss_total_mb": 95.0,
            "agents_rss_max_mb": 20.0,
            "pg": {
                "xact_commit": 100,
                "tup_inserted": 50,
                "tup_updated": 20,
                "tup_deleted": 0,
                "deadlocks": 0,
            },
            "nats": {"reachable": True, "connections": 6, "js_streams": 3, "js_consumers": 6},
        },
        {
            "at": "2027-01-02T10:00:01+00:00",
            "elapsed_s": 1.0,
            "health_ok": True,
            "health_latency_ms": 18.0,
            "cp_rss_mb": 122.0,
            "cp_fd_count": 50,
            "agents_expected": 5,
            "agents_alive": 5,
            "agents_rss_total_mb": 98.0,
            "agents_rss_max_mb": 21.0,
            "pg": {
                "xact_commit": 120,
                "tup_inserted": 75,
                "tup_updated": 35,
                "tup_deleted": 0,
                "deadlocks": 0,
                "dt_seconds": 1.0,
                "xact_commit_delta": 20,
                "tup_inserted_delta": 25,
                "tup_updated_delta": 15,
                "tup_deleted_delta": 0,
                "deadlocks_delta": 0,
                "commit_qps": 20.0,
                "write_qps": 40.0,
            },
            "nats": {"reachable": True, "connections": 6, "js_streams": 3, "js_consumers": 6},
        },
    ]
    _m_path, metrics_sha = writer.write_metrics_jsonl(samples)
    writer.write_index(
        {
            "schema": ARCHIVE_SCHEMA,
            "schema_version": ARCHIVE_SCHEMA_VERSION,
            "run_id": "twin-test-0001",
            "gate_tier": gate_tier,
            "preset": "smoke",
            "hosts": 5,
            "devices_per_host": 10,
            "total_devices": 50,
            "metrics_file": "metrics.jsonl",
            "metrics_sha256": metrics_sha,
            "scenarios": [
                {
                    "name": "s0_six_stage_delivery",
                    "path": "scenarios/s0_six_stage_delivery/evidence.json",
                    "sha256": ev_sha,
                }
            ],
            "complete": complete,
        }
    )
    if tamper_after_index is not None:
        ev_path.write_bytes(canonical_json_bytes(tamper_after_index))
    return out_dir


# ── 1. Isolation & Environment Stripping Tests (Offline Fast) ────────────────


def test_sanitized_env_strips_host_secrets_and_infra(tmp_path: Path) -> None:
    polluted_host_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/tester",
        "DATABASE_URL": "postgresql+asyncpg://prod:supersecret@10.0.0.5:5432/stp",
        "TEST_DATABASE_URL": "postgresql+psycopg://test:testpw@10.0.0.6:5432/stp_test",
        "STP_V2_NATS_URL": "nats://prod-nats:4222",
        "STP_V2_OBJECT_STORE_SECRET_KEY": "prod_s3_secret_value",
        "STP_AGENT_SECRET": "prod_agent_secret_value",
        "REDIS_URL": "redis://:prodredispw@10.0.0.5:6379/0",
        "JWT_SECRET_KEY": "prod_jwt_secret_value",
        "AGENT_SECRET": "prod_agent_secret_value",
        "SSH_CREDENTIALS_FERNET_KEY": "prod_fernet_key",
        "ADB_SERVER_SOCKET": "tcp:10.0.0.9:5037",
        "ANDROID_ADB_SERVER_PORT": "5039",
        "PGPASSWORD": "prod_pg_password",
        "HTTP_PROXY": "http://127.0.0.1:7890",
        "HTTPS_PROXY": "http://127.0.0.1:7890",
    }

    base_env = build_sanitized_base_env(polluted_host_env)
    for forbidden in (
        "DATABASE_URL",
        "TEST_DATABASE_URL",
        "STP_V2_NATS_URL",
        "STP_V2_OBJECT_STORE_SECRET_KEY",
        "STP_AGENT_SECRET",
        "REDIS_URL",
        "JWT_SECRET_KEY",
        "AGENT_SECRET",
        "SSH_CREDENTIALS_FERNET_KEY",
        "ADB_SERVER_SOCKET",
        "ANDROID_ADB_SERVER_PORT",
        "PGPASSWORD",
        "HTTP_PROXY",
        "HTTPS_PROXY",
    ):
        assert forbidden not in base_env
    assert base_env["PATH"] == "/usr/bin:/bin"
    assert "127.0.0.1" in base_env["NO_PROXY"]

    run_secrets = TwinSecrets.generate()
    cp_env = build_control_plane_env(
        run_id="twin-iso001",
        run_dir=tmp_path,
        cp_port=28080,
        pg_port=25432,
        redis_port=26379,
        nats_port=24222,
        s3_port=29000,
        secrets=run_secrets,
        source_env=polluted_host_env,
    )
    assert "prod" not in cp_env["DATABASE_URL"]
    assert "@127.0.0.1:25432/" in cp_env["DATABASE_URL"]
    assert cp_env["REDIS_URL"] == "redis://127.0.0.1:26379/0"
    assert cp_env["STP_V2_NATS_URL"] == "nats://127.0.0.1:24222"
    assert cp_env["STP_V2_OBJECT_STORE_ENDPOINT"] == "127.0.0.1:29000"
    assert cp_env["JWT_SECRET_KEY"] == run_secrets.jwt_secret_key
    assert cp_env["AGENT_SECRET"] == run_secrets.agent_secret
    assert cp_env["TESTING"] == "0"
    assert cp_env["STP_DB_IDLE_IN_TX_TIMEOUT_MS"] == "30000"
    assert cp_env["SSH_CREDENTIALS_FERNET_KEY"] == ""
    assert "ADB_SERVER_SOCKET" not in cp_env
    assert "ANDROID_ADB_SERVER_PORT" not in cp_env
    assert "TEST_DATABASE_URL" not in cp_env

    agent_env = build_agent_env(
        host_id="twin-h001",
        adb_port=25037,
        nats_port=24222,
        cp_port=28080,
        state_dir=tmp_path / "state",
        binary_path=tmp_path / "stp-agent",
        secrets=run_secrets,
        source_env=polluted_host_env,
    )
    assert agent_env["STP_ADB_ADDR"] == "127.0.0.1:25037"
    assert agent_env["STP_NATS_URL"] == "nats://127.0.0.1:24222"
    assert agent_env["STP_CONTROL_PLANE_URL"] == "http://127.0.0.1:28080"
    assert agent_env["STP_AGENT_SECRET"] == run_secrets.agent_secret
    assert "DATABASE_URL" not in agent_env
    assert "ADB_SERVER_SOCKET" not in agent_env
    assert "ANDROID_ADB_SERVER_PORT" not in agent_env
    assert "JWT_SECRET_KEY" not in agent_env


def test_run_dir_rejects_symlink_and_nonempty_and_sets_0700(tmp_path: Path) -> None:
    # 1) New path accepted, 0700 mode, private/ created with 0700.
    fresh = tmp_path / "fresh-run"
    prepared = validate_and_prepare_run_dir(fresh)
    assert prepared == fresh
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o700
    assert stat.S_IMODE((fresh / "private").stat().st_mode) == 0o700

    # Private secrets written with 0600 inside private/.
    sec = TwinSecrets.generate()
    sec_file = sec.write_private_file(fresh / "private")
    assert stat.S_IMODE(sec_file.stat().st_mode) == 0o600

    # Archive out_dir inside private/ is forbidden.
    with pytest.raises(ValueError, match="private"):
        validate_and_prepare_out_dir(fresh / "private" / "archive", run_dir=fresh)

    # 2) Existing empty directory accepted.
    empty_dir = tmp_path / "empty-run"
    empty_dir.mkdir(mode=0o755)
    validate_and_prepare_run_dir(empty_dir)
    assert stat.S_IMODE(empty_dir.stat().st_mode) == 0o700

    # 3) Non-empty directory rejected.
    nonempty = tmp_path / "nonempty-run"
    nonempty.mkdir()
    (nonempty / "marker.txt").write_text("occupied", encoding="utf-8")
    with pytest.raises(ValueError, match="empty directory"):
        validate_and_prepare_run_dir(nonempty)

    # 4) Symlink target rejected.
    real_target = tmp_path / "real-target"
    real_target.mkdir()
    symlink_run = tmp_path / "link-run"
    symlink_run.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink"):
        validate_and_prepare_run_dir(symlink_run)

    # 5) Path traversing a symlink parent rejected.
    with pytest.raises(ValueError, match="symlink"):
        validate_and_prepare_run_dir(symlink_run / "child")


def test_v2_client_refuses_non_loopback_target() -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        V2Client("http://192.168.15.200:8000")
    client = V2Client("http://127.0.0.1:28080")
    assert client.origin == "http://127.0.0.1:28080"


# ── 2. Fail-Closed Sanitization Guard Tests (Offline Fast) ───────────────────


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"note": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456"},
        {"note": "Authorization header Bearer tok_1234567890abcdef"},
        {"note": "postgresql+asyncpg://stp:mySecretPass@127.0.0.1:5432/stp"},
        {"s3_secret_key": "harmless_looking_value"},
        {"nested": {"admin_password": "not_even_matching_regex"}},
        {"detail": "s3_secret_key=s3sk_abcdef123456"},
        {"detail": "-----BEGIN RSA PRIVATE KEY-----"},
    ],
)
def test_sanitization_guard_blocks_secrets_fail_closed(
    tmp_path: Path, bad_payload: dict[str, Any]
) -> None:
    writer = ArchiveWriter(tmp_path / "archive")
    with pytest.raises(SanitizationError):
        writer.write_scenario_evidence("s0_six_stage_delivery", bad_payload)
    # Must never leave a partial/unsanitized evidence file behind.
    assert not (tmp_path / "archive" / "scenarios" / "s0_six_stage_delivery" / "evidence.json").exists()


def test_sanitization_guard_blocks_runtime_secret_literals_and_allows_safe_fields(
    tmp_path: Path,
) -> None:
    sec = TwinSecrets.generate()
    writer = ArchiveWriter(
        tmp_path / "archive",
        forbidden_literals=sec.forbidden_literals(),
    )
    # Benign protocol names containing "token"/"key" are allowed.
    clean = {
        "project_key": "v2-twin",
        "specialty_key": "monkey",
        "lease_fencing_token": 7,
        "object_key": "runs/1/delivery/dlv_1/manifest.json",
    }
    assert_sanitized(clean, forbidden_literals=sec.forbidden_literals())

    # Registered runtime secret literal under an innocent key name must fail closed.
    leaked = {"summary": f"unexpected leak {sec.s3_secret_key} in output"}
    with pytest.raises(SanitizationError):
        writer.write_scenario_evidence("s0_six_stage_delivery", leaked)


# ── 3. Offline Deterministic Replay & Tamper Detection Tests ─────────────────


def test_replay_offline_determinism_and_tamper_verdicts(tmp_path: Path) -> None:
    clean_dir = _write_synthetic_archive(tmp_path / "clean", _make_clean_s0_evidence())

    res1 = judge_archive(clean_dir, write_reports=True)
    bytes1 = (clean_dir / "report.json").read_bytes()
    sha1 = hashlib.sha256(bytes1).hexdigest()
    assert res1["status"] == "PASS"
    assert res1["exit_code"] == EXIT_CODES["PASS"] == 0
    assert res1["gate_tier"] == "smoke"
    assert res1["report_sha256"] == sha1
    assert (clean_dir / "report.md").is_file()

    # Sleep briefly and replay via CLI twice: report.json SHA-256 must be byte-for-byte identical.
    time.sleep(0.05)
    rc_a = v2_cli_main(["replay", str(clean_dir)])
    bytes2 = (clean_dir / "report.json").read_bytes()
    sha2 = hashlib.sha256(bytes2).hexdigest()
    rc_b = v2_cli_main(["replay", str(clean_dir)])
    bytes3 = (clean_dir / "report.json").read_bytes()
    sha3 = hashlib.sha256(bytes3).hexdigest()

    assert rc_a == 0 and rc_b == 0
    assert sha1 == sha2 == sha3
    assert bytes1 == bytes2 == bytes3

    # Tamper 1: virtual_adb.gaps = 1 -> FAIL (rc=1)
    ev_gaps = _make_clean_s0_evidence()
    ev_gaps["virtual_adb"]["gaps"] = 1
    d_gaps = _write_synthetic_archive(tmp_path / "tamper-gaps", ev_gaps)
    r_gaps = judge_archive(d_gaps)
    assert r_gaps["status"] == "FAIL"
    assert r_gaps["exit_code"] == 1
    assert "virtual_adb_gaps_nonzero" in r_gaps["report"]["scenarios"]["s0_six_stage_delivery"]["failures"]

    # Tamper 2: pg.deadlocks = 1 -> FAIL (rc=1)
    ev_dead = _make_clean_s0_evidence()
    ev_dead["pg"]["deadlocks"] = 1
    d_dead = _write_synthetic_archive(tmp_path / "tamper-deadlocks", ev_dead)
    r_dead = judge_archive(d_dead)
    assert r_dead["status"] == "FAIL"
    assert r_dead["exit_code"] == 1
    assert "pg_deadlocks_nonzero" in r_dead["report"]["scenarios"]["s0_six_stage_delivery"]["failures"]

    # Tamper 3: virtual_adb.orphan_processes = 1 -> FAIL (rc=1)
    ev_orphan = _make_clean_s0_evidence()
    ev_orphan["virtual_adb"]["orphan_processes"] = 1
    d_orphan = _write_synthetic_archive(tmp_path / "tamper-orphan", ev_orphan)
    r_orphan = judge_archive(d_orphan)
    assert r_orphan["status"] == "FAIL"
    assert r_orphan["exit_code"] == 1
    assert (
        "orphan_processes_nonzero"
        in r_orphan["report"]["scenarios"]["s0_six_stage_delivery"]["failures"]
    )

    # Tamper 4: Missing critical field -> UNVERIFIED (rc=2)
    ev_missing = _make_clean_s0_evidence()
    del ev_missing["delivery_projection"]
    d_missing = _write_synthetic_archive(tmp_path / "tamper-missing", ev_missing)
    r_missing = judge_archive(d_missing)
    assert r_missing["status"] == "UNVERIFIED"
    assert r_missing["exit_code"] == 2
    assert (
        "s0_missing_delivery_projection"
        in r_missing["report"]["scenarios"]["s0_six_stage_delivery"]["missing"]
    )

    # Tamper 5: Post-index file tampering detected via SHA-256 digest mismatch -> FAIL (rc=1)
    ev_corrupted = _make_clean_s0_evidence()
    ev_corrupted["completed_jobs"] = 49
    d_digest = _write_synthetic_archive(
        tmp_path / "tamper-digest",
        _make_clean_s0_evidence(),
        tamper_after_index=ev_corrupted,
    )
    r_digest = judge_archive(d_digest)
    assert r_digest["status"] == "FAIL"
    assert r_digest["exit_code"] == 1
    assert (
        "evidence_digest_mismatch"
        in r_digest["report"]["scenarios"]["s0_six_stage_delivery"]["failures"]
    )


def test_metrics_summary_percentiles_and_registry() -> None:
    summary = summarize_metric_samples(
        [
            {
                "health_ok": True,
                "health_latency_ms": 10.0,
                "cp_rss_mb": 100.0,
                "cp_fd_count": 40,
                "agents_alive": 5,
                "agents_rss_total_mb": 90.0,
                "agents_rss_max_mb": 19.0,
                "pg": {
                    "write_qps": 12.0,
                    "commit_qps": 4.0,
                    "deadlocks_delta": 0,
                    "xact_commit_delta": 4,
                    "tup_inserted_delta": 8,
                    "tup_updated_delta": 4,
                    "tup_deleted_delta": 0,
                },
            },
            {
                "health_ok": True,
                "health_latency_ms": 30.0,
                "cp_rss_mb": 110.0,
                "cp_fd_count": 44,
                "agents_alive": 5,
                "agents_rss_total_mb": 95.0,
                "agents_rss_max_mb": 20.0,
                "pg": {
                    "write_qps": 28.0,
                    "commit_qps": 10.0,
                    "deadlocks_delta": 0,
                    "xact_commit_delta": 10,
                    "tup_inserted_delta": 18,
                    "tup_updated_delta": 10,
                    "tup_deleted_delta": 0,
                },
            },
        ]
    )
    assert summary["sample_count"] == 2
    assert summary["health"]["p50_ms"] == 20.0
    assert summary["health"]["p99_ms"] == 29.8
    assert summary["pg"]["write_qps_avg"] == 20.0
    assert summary["pg"]["write_qps_peak"] == 28.0
    assert summary["pg"]["deadlocks_delta"] == 0
    assert "s0_six_stage_delivery" in SCENARIOS


# ── 4. Real Isolated Full-Stack S0 Smoke Test (Docker + Go) ──────────────────


def test_real_isolated_full_stack_s0_smoke_and_replay(tmp_path: Path) -> None:
    if not is_docker_available():
        pytest.skip("Docker daemon is unavailable; skipping real isolated full-stack S0 smoke")
    if not is_go_available():
        pytest.skip("Go toolchain is unavailable; skipping real isolated full-stack S0 smoke")

    run_dir = tmp_path / "twin-s0-run"
    out_dir = tmp_path / "twin-s0-archive"
    cfg = TwinConfig(
        run_dir=run_dir,
        out_dir=out_dir,
        preset="smoke",
        hosts=2,
        devices_per_host=5,
        gate_tier="smoke",
        metrics_interval_seconds=1.0,
    )

    result = run_suite(
        cfg,
        scenario_names=("s0_six_stage_delivery",),
        scenario_kwargs={"s0_six_stage_delivery": {"stage4_duration_seconds": 10}},
    )

    # Zero lingering Docker containers after TwinStack teardown.
    assert list_run_containers(cfg.run_id) == []

    assert result["status"] == "PASS", f"S0 failed: {json.dumps(result, indent=2)}"
    assert result["exit_code"] == 0
    assert result["gate_tier"] == "smoke"
    assert result["scenarios"] == {"s0_six_stage_delivery": "PASS"}

    evidence = json.loads(
        (out_dir / "scenarios" / "s0_six_stage_delivery" / "evidence.json").read_text(
            encoding="utf-8"
        )
    )
    assert evidence["expected_devices"] == 10
    assert evidence["completed_jobs"] == 10
    assert evidence["plan_run_status"] == "SUCCESS"
    assert evidence["active_leases_after"] == 0
    assert evidence["open_return_debts"] == 0
    assert evidence["verified_representatives"] >= 2
    assert evidence["seaweedfs_verified_objects"] >= 2
    assert evidence["delivery_projection"]["execution_state"] == "SETTLED"
    assert evidence["delivery_projection"]["log_convergence_state"] == "CONVERGED"
    assert evidence["freeze_package"]["status"] == "PENDING_EXPORT"
    assert evidence["freeze_package"]["artifacts_valid"] is True
    assert evidence["freeze_package"]["detail_verified"] is True
    assert evidence["virtual_adb"]["gaps"] == 0
    assert evidence["virtual_adb"]["orphan_processes"] == 0
    assert evidence["pg"]["deadlocks"] == 0

    # Confirm private secrets never leaked into any archived file.
    private_secrets = json.loads((run_dir / "private" / "secrets.json").read_text(encoding="utf-8"))
    secret_values = [
        str(v)
        for k, v in private_secrets.items()
        if any(tok in k for tok in ("password", "secret", "token", "key")) and len(str(v)) >= 6
    ]
    for archived_file in out_dir.rglob("*"):
        if archived_file.is_file():
            content = archived_file.read_text(encoding="utf-8", errors="replace")
            for sv in secret_values:
                assert sv not in content, f"secret leaked into {archived_file}"

    # Offline CLI replay twice after full teardown: byte-for-byte identical report.json SHA-256.
    initial_sha = sha256_file(out_dir / "report.json")
    assert initial_sha == result["report_sha256"]

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)
    r1 = subprocess.run(
        [sys.executable, "-m", "tools.stp_selftest.v2", "replay", str(out_dir)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert r1.returncode == 0, r1.stderr
    replay1_sha = sha256_file(out_dir / "report.json")

    r2 = subprocess.run(
        [sys.executable, "-m", "tools.stp_selftest.v2", "replay", str(out_dir)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert r2.returncode == 0, r2.stderr
    replay2_sha = sha256_file(out_dir / "report.json")

    assert initial_sha == replay1_sha == replay2_sha
