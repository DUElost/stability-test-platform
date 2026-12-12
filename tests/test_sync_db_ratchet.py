"""Tests for tools/dev/check_sync_db_ratchet.py（ADR-0074 D2 同步 DB 静态棘轮门禁）。"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "dev" / "check_sync_db_ratchet.py"
RUN_GATES = ROOT / "scripts" / "run_gates.py"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_sync_db_ratchet_self_test_and_repo_pass_in_clean_env():
    """纯标准库裸环境可执行：--self-test 与全仓扫描均必须 0 退出。"""
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for args in (["--self-test"], []):
        proc = subprocess.run(
            [sys.executable, str(TOOL), *args],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=clean_env,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


def test_sync_db_ratchet_blocks_new_sync_route_and_flags_stale_baseline(tmp_path):
    """独立临时目录变异：新增同步路由必须红、已迁移但未删基线条目必须红。"""
    mod = _load(TOOL, "check_sync_db_ratchet_test")
    # 构造 >=50 个干净异步文件以避免扫描面塌陷保护
    backend = tmp_path / "backend"
    (backend / "api" / "routes").mkdir(parents=True)
    for i in range(52):
        (backend / "api" / "routes" / f"clean_{i}.py").write_text(
            "from backend.core.database import AsyncSessionLocal\n",
            encoding="utf-8",
        )
    (backend / "api" / "routes" / "legacy.py").write_text(
        "from backend.core.database import get_db\nx = get_db\n",
        encoding="utf-8",
    )
    (backend / "api" / "routes" / "regression.py").write_text(
        "from backend.core.database import SessionLocal\ndb = SessionLocal()\n",
        encoding="utf-8",
    )

    scanned, found = mod.scan_repo(tmp_path)
    assert scanned == 54
    new_reg, stale = mod.evaluate_ratchet(
        found,
        baseline={"backend/api/routes/legacy.py", "backend/api/routes/already_migrated.py"},
    )
    assert new_reg == ["backend/api/routes/regression.py"]
    assert stale == ["backend/api/routes/already_migrated.py"]


def test_sync_db_ratchet_does_not_skip_test_prefixed_production_routes_and_catches_r2_idioms(tmp_path):
    """R1/R2 回归：test_*.py 生产文件与 sqlalchemy.engine / 相对导入 / backend.core 重导出必须拦截。"""
    mod = _load(TOOL, "check_sync_db_ratchet_r1_r2")
    backend = tmp_path / "backend"
    (backend / "api" / "routes").mkdir(parents=True)
    (backend / "services").mkdir(parents=True)
    (backend / "tests").mkdir(parents=True)

    # 合法测试目录必须排除
    (backend / "tests" / "test_ignore_me.py").write_text(
        "from backend.core.database import SessionLocal\n", encoding="utf-8"
    )
    # R1：生产路由以 test_ 命名（如 test_plans_v2.py）不得跳过
    (backend / "api" / "routes" / "test_plans_v2.py").write_text(
        "from backend.core.database import get_db\nx = get_db\n", encoding="utf-8"
    )
    # R2：三类非常规写法
    (backend / "services" / "probe_sa_sub.py").write_text(
        "from sqlalchemy.engine import create_engine\ne = create_engine('postgresql+psycopg://u:p@h/db')\n",
        encoding="utf-8",
    )
    (backend / "services" / "probe_rel_engine.py").write_text(
        "from ..core.database import engine\nc = engine\n",
        encoding="utf-8",
    )
    (backend / "services" / "probe_core_reexport.py").write_text(
        "import backend.core as c\nx = c.engine\n",
        encoding="utf-8",
    )

    scanned, found = mod.scan_repo(tmp_path)
    assert scanned == 4
    assert sorted(found.keys()) == [
        "backend/api/routes/test_plans_v2.py",
        "backend/services/probe_core_reexport.py",
        "backend/services/probe_rel_engine.py",
        "backend/services/probe_sa_sub.py",
    ]


def test_sync_db_ratchet_wired_into_run_gates_and_ci():
    """门禁接线对齐：run_gates check:quick / check:pr / check:full 与 ci.yml lint 同步启用。"""
    gates_mod = _load(RUN_GATES, "run_gates_sync_db_check")
    assert "sync-db-ratchet" in gates_mod.GATES
    cmd, cwd, _ = gates_mod.GATES["sync-db-ratchet"]
    assert "tools/dev/check_sync_db_ratchet.py" in cmd
    assert cwd == gates_mod.ROOT
    for profile in ("check:quick", "check:pr"):
        assert "sync-db-ratchet" in gates_mod.PROFILES[profile]
    assert "sync-db-ratchet" in gates_mod.resolve_gate_names("check:full")

    ci_text = CI_YML.read_text(encoding="utf-8")
    assert "python tools/dev/check_sync_db_ratchet.py --self-test" in ci_text
    assert "python tools/dev/check_sync_db_ratchet.py" in ci_text
