"""ADR-0072 D1.2 / §5.2：空库执行 alembic upgrade head 后 specialty 8 键与注册表等价验证（#4388 W1-U2）。

docker 可用 → postgres:16 真跑空库 alembic upgrade head；不可用 → SKIP（不假绿）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.agent.contracts.specialty_registry import SPECIALTY_REGISTRY

IMAGE = "postgres:16"
PGUSER = "postgres"
PGPASSWORD = "postgres"
PGDB = "stp_adr0072_specialty_seed"
BACKEND_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
PY = sys.executable

THIS_REV = "d20261207a1b2"
PARENT_REV = "c20261204a1b2"

docker_ready = pytest.mark.skipif(
    subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="docker 不可用，无法真跑空库迁移",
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
        pytest.fail("postgres 60s 内未就绪")
    return container, url


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, DATABASE_URL=url)
    return subprocess.run(
        [PY, "-m", "alembic", *args],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True,
    )


def test_single_head_includes_adr0072_specialty_seed_offline():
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
def test_empty_db_upgrade_head_seeds_exact_8_specialties_and_preserves_existing_plans():
    import psycopg

    container, url = _start_pg()
    dsn = url.replace("postgresql+psycopg://", "postgresql://")
    try:
        # 1) Upgrade to parent rev and insert an existing ops Plan (must NOT be silently rewritten)
        res_parent = _alembic(url, "upgrade", PARENT_REV)
        assert res_parent.returncode == 0, res_parent.stderr + res_parent.stdout

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM specialty WHERE key = 'ops'")
                ops_id = cur.fetchone()[0]
                cur.execute(
                    "INSERT INTO plan (name, specialty_id, created_at, updated_at) "
                    "VALUES ('legacy_aging_ops_plan', %s, NOW(), NOW()) RETURNING id",
                    (ops_id,),
                )
                legacy_plan_id = cur.fetchone()[0]
            conn.commit()

        # 2) Upgrade to head -> adds aging-ddr & flash idempotently without mutating legacy plans
        res_head = _alembic(url, "upgrade", "head")
        assert res_head.returncode == 0, res_head.stderr + res_head.stdout

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT key, display_name, sort_order FROM specialty ORDER BY sort_order, id"
                )
                rows = cur.fetchall()
                cur.execute("SELECT specialty_id FROM plan WHERE id = %s", (legacy_plan_id,))
                after_sp_id = cur.fetchone()[0]

        db_keys = {r[0] for r in rows}
        assert db_keys == set(SPECIALTY_REGISTRY.keys()), (
            f"DB specialty keys {db_keys} != SPECIALTY_REGISTRY {set(SPECIALTY_REGISTRY.keys())}"
        )
        assert len(rows) == 8
        by_key = {r[0]: (r[1], r[2]) for r in rows}
        for key, spec in SPECIALTY_REGISTRY.items():
            assert by_key[key] == (spec.display_name, spec.sort_order), (
                f"mismatch for {key}: DB={by_key[key]} vs registry={(spec.display_name, spec.sort_order)}"
            )
        # ADR-0072 D5.4: existing plan.specialty_id untouched
        assert after_sp_id == ops_id

        # 3) Downgrade -> re-upgrade idempotency (ON CONFLICT DO NOTHING)
        res_down = _alembic(url, "downgrade", PARENT_REV)
        assert res_down.returncode == 0, res_down.stderr + res_down.stdout
        res_reup = _alembic(url, "upgrade", "head")
        assert res_reup.returncode == 0, res_reup.stderr + res_reup.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
