"""B15 U1：空库至 head 与存量父子 PlanRun 的 chain_role 回填（#4296 §4.2）。

docker 可用 → postgres:16 真跑 alembic；不可用 → SKIP（不假绿）。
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
PGDB = "stp_b15_u1_chain"
BACKEND_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
PY = sys.executable

THIS_REV = "b15u1a2b3c4d5"
PARENT_REV = "b14u1e2f3a4b"

docker_ready = pytest.mark.skipif(
    subprocess.run(["docker", "info"], capture_output=True).returncode != 0,
    reason="docker 不可用，无法真跑迁移往返",
)


def _start_pg() -> tuple[str, str]:
    container = subprocess.run(
        [
            "docker", "run", "-d", "--rm", "-P",
            "-e", f"POSTGRES_PASSWORD={PGPASSWORD}",
            "-e", "POSTGRES_DB=" + PGDB,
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


def test_single_head_includes_b15_u1_offline():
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
def test_empty_db_upgrade_head_and_stock_backfill():
    container, url = _start_pg()
    try:
        up_parent = _alembic(url, "upgrade", PARENT_REV)
        assert up_parent.returncode == 0, up_parent.stderr or up_parent.stdout

        import psycopg

        dsn = url.replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO plan (name, created_at, updated_at) "
                "VALUES ('b15-stock', now(), now()) RETURNING id"
            )
            plan_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO plan_run (
                    plan_id, status, plan_snapshot, run_type, started_at,
                    chain_index, next_plan_triggered
                ) VALUES (
                    %s, 'RUNNING', '{}'::jsonb, 'MANUAL', now(), 0, false
                ) RETURNING id
                """,
                (plan_id,),
            )
            root_id = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO plan_run (
                    plan_id, status, plan_snapshot, run_type, started_at,
                    parent_plan_run_id, root_plan_run_id, chain_index,
                    next_plan_triggered
                ) VALUES (
                    %s, 'RUNNING', '{}'::jsonb, 'CHAIN', now(),
                    %s, %s, 1, false
                ) RETURNING id
                """,
                (plan_id, root_id, root_id),
            )
            child_id = cur.fetchone()[0]
            conn.commit()

        up_head = _alembic(url, "upgrade", "head")
        assert up_head.returncode == 0, up_head.stderr or up_head.stdout

        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, chain_role, parent_plan_run_id FROM plan_run "
                "ORDER BY id"
            )
            rows = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
            assert rows[root_id][0] == "root"
            assert rows[root_id][1] is None
            assert rows[child_id][0] == "sequence"
            assert rows[child_id][1] == root_id

            cur.execute(
                """
                SELECT indexdef FROM pg_indexes
                WHERE tablename = 'plan_run' AND indexname = 'uniq_plan_run_chain_child'
                """
            )
            indexdef = cur.fetchone()[0]
            assert "chain_role" in indexdef
            assert "sequence" in indexdef
            assert "fallback" in indexdef

            cur.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'plan'
                  AND column_name IN (
                    'on_fail_plan_id', 'fallback_device_scope', 'auto_merge_on_fail'
                  )
                ORDER BY column_name
                """
            )
            assert [r[0] for r in cur.fetchall()] == [
                "auto_merge_on_fail",
                "fallback_device_scope",
                "on_fail_plan_id",
            ]
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
