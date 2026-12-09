"""B17-U1: empty DB to head migration and HostCapabilityPolicy usb_net backfill (#4392 / ADR-0071).

Requires docker postgres:16 when running live alembic tests (SKIPs cleanly otherwise).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

IMAGE = "postgres:16"
PGUSER = "postgres"
PGPASSWORD = "postgres"
PGDB = "stp_b17_u1_policy"
BACKEND_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
PY = sys.executable

THIS_REV = "b17u1a2b3c4d"
PARENT_REV = "d20261207a1b2"

docker_ready = pytest.mark.skipif(
    subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="docker unavailable; skipping live PostgreSQL alembic migration check",
)


def _start_pg() -> tuple[str, str]:
    container = subprocess.run(
        [
            "docker", "run", "-d", "--rm", "-P",
            "-e", f"POSTGRES_PASSWORD={PGPASSWORD}",
            "-e", f"POSTGRES_DB={PGDB}",
            IMAGE,
        ],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    host_port = subprocess.run(
        ["docker", "port", container, "5432"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()[0].split(":")[-1].strip()
    url = f"postgresql+psycopg://{PGUSER}:{PGPASSWORD}@127.0.0.1:{host_port}/{PGDB}"
    dsn = url.replace("postgresql+psycopg://", "postgresql://")
    for _ in range(60):
        probe = subprocess.run(
            [
                PY, "-c",
                "import psycopg, sys; psycopg.connect(sys.argv[1], connect_timeout=2).close()",
                dsn,
            ],
            capture_output=True,
        )
        if probe.returncode == 0:
            break
        time.sleep(1)
    else:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        pytest.fail("postgres did not become ready within 60s")
    return container, url


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=url)
    return subprocess.run(
        [PY, "-m", "alembic", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True,
    )


def test_single_head_includes_b17_u1_offline():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(Path(BACKEND_DIR) / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(BACKEND_DIR) / "alembic"))
    sd = ScriptDirectory.from_config(cfg)
    head = sd.get_current_head()
    chain = [s.revision for s in sd.walk_revisions(base="base", head=head)]
    assert len(sd.get_heads()) == 1, f"expected single head, got {sd.get_heads()}"
    assert PARENT_REV in chain
    assert THIS_REV in chain


@docker_ready
def test_empty_db_upgrade_backfills_usbnet_only_from_agent_capabilities_and_cascades():
    container, url = _start_pg()
    try:
        up_parent = _alembic(url, "upgrade", PARENT_REV)
        assert up_parent.returncode == 0, up_parent.stderr or up_parent.stdout

        import psycopg

        dsn = url.replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            # 1) Capable host: agent_capabilities contains "usb_net" -> MUST backfill enabled
            cur.execute(
                """
                INSERT INTO host (
                    id, hostname, status, cpu_quota, watcher_admin_active, created_at,
                    boot_id, last_agent_instance_id, agent_capabilities,
                    agent_capabilities_reported_at, agent_capabilities_instance_id,
                    usbnet_max_devices
                ) VALUES (
                    'h-cap', 'h-cap', 'ONLINE', 2, true, now(),
                    '', 'inst-cap', '["usb_net"]'::jsonb,
                    now(), 'inst-cap', 6
                )
                """
            )
            # 2) Disabled host with stale usbnet_max_devices: must NOT backfill as enabled
            cur.execute(
                """
                INSERT INTO host (
                    id, hostname, status, cpu_quota, watcher_admin_active, created_at,
                    boot_id, last_agent_instance_id, agent_capabilities,
                    usbnet_max_devices
                ) VALUES (
                    'h-stale-max', 'h-stale-max', 'ONLINE', 2, true, now(),
                    '', 'inst-stale', '[]'::jsonb, 8
                )
                """
            )
            # 3) Host with NULL capabilities & NULL usbnet_max_devices
            cur.execute(
                """
                INSERT INTO host (
                    id, hostname, status, cpu_quota, watcher_admin_active, created_at,
                    boot_id, last_agent_instance_id, agent_capabilities
                ) VALUES (
                    'h-null', 'h-null', 'OFFLINE', 2, true, now(),
                    '', '', NULL
                )
                """
            )
            conn.commit()

        up_head = _alembic(url, "upgrade", THIS_REV)
        assert up_head.returncode == 0, up_head.stderr or up_head.stdout

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT host_id, capability_id, target_state, usbnet_max_devices,
                       convergence_stage, confirmed_instance_id, updated_by
                FROM host_capability_policy
                ORDER BY host_id
                """
            )
            rows = cur.fetchall()
            assert len(rows) == 1, f"expected only agent_capabilities usb_net host backfilled, got {rows}"
            assert rows[0][0] == "h-cap"
            assert rows[0][1] == "usb_net"
            assert rows[0][2] == "enabled"
            assert rows[0][3] == 6
            assert rows[0][4] == "ready"
            assert rows[0][5] == "inst-cap"
            assert rows[0][6] == "migration:b17u1a2b3c4d"

            # Verify FK ON DELETE CASCADE on host deletion
            cur.execute("DELETE FROM host WHERE id = 'h-cap'")
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM host_capability_policy WHERE host_id = 'h-cap'")
            assert cur.fetchone()[0] == 0

        down = _alembic(url, "downgrade", PARENT_REV)
        assert down.returncode == 0, down.stderr or down.stdout
        re_up = _alembic(url, "upgrade", THIS_REV)
        assert re_up.returncode == 0, re_up.stderr or re_up.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
