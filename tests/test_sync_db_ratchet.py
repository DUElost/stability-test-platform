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


def test_v2_async_auth_guard_blocks_five_sync_forms_and_accepts_real_routes():
    """#4624 §3.1 有限红 / 绿清单：5 种同步鉴权引用必红，真实 V2 路由与存量基线必绿。"""
    mod = _load(TOOL, "check_sync_db_ratchet_v2_auth")
    red_cases = [
        (
            "backend/api/routes/foo_v2.py",
            "from backend.api.routes.auth import get_current_active_user\n",
        ),
        (
            "backend/api/routes/foo_v2.py",
            "from backend.api.routes.auth import require_admin as _ra\n",
        ),
        (
            "backend/api/routes/bar.py",
            "from fastapi import APIRouter\n"
            "from backend.api.routes.auth import get_current_user\n"
            "router = APIRouter(prefix=\"/api/v2\")\n",
        ),
        (
            "backend/api/routes/baz.py",
            "from fastapi import APIRouter\n"
            "from backend.api.routes.auth import get_current_active_user\n"
            "router = APIRouter()\n"
            "@router.post(\"/api/v2/items\")\n"
            "async def create_item(user=Depends(get_current_active_user)):\n"
            "    return user\n",
        ),
        (
            "backend/api/routes/foo_v2.py",
            "from backend.api.routes import auth\n"
            "def endpoint(user=auth.get_current_active_user):\n"
            "    return user\n",
        ),
    ]
    for rel, source in red_cases:
        assert mod.v2_sync_auth_hits(source, rel), f"漏检 {rel}: {source!r}"

    # 真实仓内全部 V2 路由零命中（绿 1/2/4 + 存量 V1 绿 3）
    assert mod.scan_v2_sync_auth(ROOT) == {}
    for rel in (
        "backend/api/routes/delivery_v2.py",
        "backend/api/routes/monitoring_v2.py",
        "backend/api/routes/abort_v2.py",
        "backend/api/routes/ws_v2.py",
        "backend/api/routes/artifacts_v2.py",
        "backend/api/routes/telemetry_v2.py",
    ):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert mod.v2_sync_auth_hits(source, rel) == [], rel

    legacy_rel = "backend/api/routes/plan_run_devices_v2.py"
    assert legacy_rel in mod.LEGACY_SYNC_DB_FILES
    legacy_source = (ROOT / legacy_rel).read_text(encoding="utf-8")
    assert mod.v2_sync_auth_hits(legacy_source, legacy_rel) == []

    # 不支持形态 fail-closed：动态前缀 + 同步鉴权引用 → manual_classify 命中
    indeterminate = (
        "from fastapi import APIRouter, Depends\n"
        "from backend.api.routes.auth import get_current_active_user\n"
        "API_PREFIX = \"/api/v2\"\n"
        "router = APIRouter(prefix=API_PREFIX)\n"
        "@router.get(\"/items\")\n"
        "def items(user=Depends(get_current_active_user)):\n"
        "    return user\n"
    )
    hits = mod.v2_sync_auth_hits(indeterminate, "backend/api/routes/ambiguous.py")
    assert hits and all(kind.startswith("manual_classify:") for _, kind in hits)


def test_v2_async_auth_guard_is_wired_into_main_cli(tmp_path, monkeypatch, capsys):
    """main() 必须把 V2 同步鉴权命中当作阻断（退出 1），干净 V2 路由退出 0。"""
    mod = _load(TOOL, "check_sync_db_ratchet_v2_auth_main")
    routes = tmp_path / "backend" / "api" / "routes"
    routes.mkdir(parents=True)
    for i in range(52):
        (routes / f"clean_{i}.py").write_text(
            "from backend.core.database import AsyncSessionLocal\n", encoding="utf-8"
        )
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "LEGACY_SYNC_DB_FILES", frozenset())
    monkeypatch.setattr(mod, "LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST", frozenset())
    monkeypatch.setattr(mod, "LEGACY_ASYNC_SCHEDULER_SYNC_DB_ALLOWLIST", frozenset())

    assert mod.main([]) == 0
    capsys.readouterr()

    (routes / "bad_v2.py").write_text(
        "from backend.api.routes.auth import get_current_active_user\n", encoding="utf-8"
    )
    assert mod.main([]) == 1
    assert "引用了同步鉴权依赖" in capsys.readouterr().err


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


def test_event_loop_sync_db_guard_six_red_and_four_green():
    """#4745 §3 Part C 有限验收：6 项必红、4 项必绿（含全仓真实扫描返回 0）。"""
    mod = _load(TOOL, 'check_sync_db_ratchet_event_loop')
    allow = mod.LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST
    assert len(allow) == 19
    assert ('backend/api/routes/metrics.py', 'metrics') not in allow
    assert mod.LEGACY_ASYNC_SCHEDULER_SYNC_DB_ALLOWLIST == frozenset()

    def _eval_routes(snippets, route_allowlist=None, sched_allowlist=frozenset()):
        r_found, s_found = {}, {}
        for rel, src in snippets:
            if rel.startswith('backend/api/routes/'):
                for fn, ln, kind in mod.async_route_sync_db_hits(src, rel):
                    r_found.setdefault((rel, fn), []).append((ln, kind))
            else:
                for fn, ln, kind in mod.async_scheduler_sync_db_hits(src, rel):
                    s_found.setdefault((rel, fn), []).append((ln, kind))
        return mod.evaluate_event_loop_ratchet(
            r_found, s_found,
            route_allowlist=(allow if route_allowlist is None else route_allowlist),
            scheduler_allowlist=sched_allowlist,
        )

    # 红 1：metrics.py 中 async def metrics(db=Depends(get_db))
    m_rel = 'backend/api/routes/metrics.py'
    m_src = (
        'from fastapi import Depends\n'
        'from backend.core.database import get_db\n'
        'async def metrics(db=Depends(get_db)):\n'
        '    return db\n'
    )
    v1 = _eval_routes([(m_rel, m_src)])
    assert (m_rel, 'metrics') in v1['new_route_regressions']
    # 即使有人把 metrics 偷加进 allowlist 也仍然必红（永久封禁）
    v1_ban = _eval_routes(
        [(m_rel, m_src)], route_allowlist=set(allow) | {(m_rel, 'metrics')}
    )
    assert v1_ban['forbidden_route_allowlist'] and v1_ban['new_route_regressions']

    # 红 2：任意新路由 async def foo(db: Session = Depends(get_db))
    v2 = _eval_routes([(
        'backend/api/routes/new_foo.py',
        'from fastapi import Depends\n'
        'from sqlalchemy.orm import Session\n'
        'from backend.core.database import get_db\n'
        'async def foo(db: Session = Depends(get_db)):\n'
        '    return db\n',
    )])
    assert ('backend/api/routes/new_foo.py', 'foo') in v2['new_route_regressions']

    # 红 3：别名导入 Depends as D / get_db as _g + async def bar(db=D(_g))
    v3 = _eval_routes([(
        'backend/api/routes/alias_bar.py',
        'from fastapi import Depends as D\n'
        'from backend.core.database import get_db as _g\n'
        'async def bar(db=D(_g)):\n'
        '    return db\n',
    )])
    assert ('backend/api/routes/alias_bar.py', 'bar') in v3['new_route_regressions']

    # 红 4：Annotated[Session, Depends(get_db)] 写在 async def 注解中
    v4 = _eval_routes([(
        'backend/api/routes/annotated_ep.py',
        'from typing import Annotated\n'
        'from fastapi import Depends\n'
        'from sqlalchemy.orm import Session\n'
        'from backend.core.database import get_db\n'
        'async def annotated_ep(*, db: Annotated[Session, Depends(get_db)]):\n'
        '    return db\n',
    )])
    assert ('backend/api/routes/annotated_ep.py', 'annotated_ep') in v4['new_route_regressions']

    # 红 5：backend/scheduler/foo.py 中 async def tick() 调用 hold_scheduler_leadership 或 SessionLocal
    for s_src in (
        'async def tick():\n    with hold_scheduler_leadership("x") as ok:\n        return ok\n',
        'async def tick():\n    s = SessionLocal()\n    return s\n',
    ):
        assert mod.async_scheduler_sync_db_hits(s_src, 'backend/scheduler/foo.py')
        v5 = _eval_routes([('backend/scheduler/foo.py', s_src)])
        assert ('backend/scheduler/foo.py', 'tick') in v5['new_scheduler_regressions']

    # 红 6：LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST 残留陈旧条目
    stale_v = _eval_routes(
        [], route_allowlist=set(allow) | {('backend/api/routes/gone.py', 'migrated_fn')}
    )
    assert ('backend/api/routes/gone.py', 'migrated_fn') in stale_v['stale_route_allowlist']

    # 红补充：已登记的 19 个文件中新增未登记的 async 路由同样必红（不按文件豁免）
    same_file = _eval_routes([(
        'backend/api/routes/dedup.py',
        'async def extra_new(db=Depends(get_db)):\n    return db\n',
    )])
    assert ('backend/api/routes/dedup.py', 'extra_new') in same_file['new_route_regressions']

    # 红补充（fail-closed）：非 Name/Attribute 动态 Depends 参数或裸 get_db 引用
    for fname, bad_src in (
        ('dyn', 'async def dyn(db=Depends(factory())):\n    return db\n'),
        ('bare', 'async def bare(db=get_db):\n    return db\n'),
    ):
        hits = mod.async_route_sync_db_hits(bad_src, 'backend/api/routes/fc.py')
        assert hits and all('manual_classify:' in kind or 'get_db' in kind for _, _, kind in hits)
        vfc = _eval_routes([('backend/api/routes/fc.py', bad_src)])
        assert ('backend/api/routes/fc.py', fname) in vfc['new_route_regressions']

    # 绿 1：同步路由 def metrics(db: Session = Depends(get_db))
    g1_src = 'def metrics(db: Session = Depends(get_db)):\n    return db\n'
    assert mod.async_route_sync_db_hits(g1_src, m_rel) == []
    assert not any(_eval_routes([(m_rel, g1_src)], route_allowlist=frozenset()).values())

    # 绿 2：异步路由 async def foo(db: AsyncSession = Depends(get_async_db))
    g2_src = (
        'async def foo(db: AsyncSession = Depends(get_async_db)):\n    return db\n'
    )
    assert mod.async_route_sync_db_hits(g2_src, 'backend/api/routes/g2.py') == []
    assert not any(_eval_routes([(
        'backend/api/routes/g2.py', g2_src,
    )], route_allowlist=frozenset()).values())

    # 绿 3：调度器 async def tick() 使用 hold_scheduler_leadership_async 与 AsyncSessionLocal()
    g3_src = (
        'async def tick():\n'
        '    async with hold_scheduler_leadership_async("x") as ok:\n'
        '        async with AsyncSessionLocal() as s:\n'
        '            return ok, s\n'
    )
    assert mod.async_scheduler_sync_db_hits(g3_src, 'backend/scheduler/tick.py') == []
    g3_engine = (
        'async def tick():\n'
        '    async with db_mod.async_engine.connect() as c:\n'
        '        return await c.execute(q)\n'
    )
    assert mod.async_scheduler_sync_db_hits(g3_engine, 'backend/scheduler/tick.py') == []

    # 绿 4：全仓真实扫描（落地 Part A/B 后）返回 0
    r_hits, s_hits = mod.scan_event_loop_sync_db(ROOT)
    real = mod.evaluate_event_loop_ratchet(
        r_hits, s_hits, route_allowlist=allow,
        scheduler_allowlist=mod.LEGACY_ASYNC_SCHEDULER_SYNC_DB_ALLOWLIST,
    )
    assert not any(real.values()), real
    assert len(r_hits) == 19
    assert s_hits == {}
    assert (ROOT / 'backend/api/routes/metrics.py').is_file()


def test_event_loop_sync_db_guard_wired_into_main_cli(tmp_path, monkeypatch, capsys):
    """main() 必须把事件循环同步 DB 守卫的增量命中、陈旧基线与永久封禁当阻断（退出 1）。"""
    mod = _load(TOOL, 'check_sync_db_ratchet_event_loop_main')
    routes = tmp_path / 'backend' / 'api' / 'routes'
    sched = tmp_path / 'backend' / 'scheduler'
    routes.mkdir(parents=True)
    sched.mkdir(parents=True)
    for i in range(52):
        (routes / f'clean_{i}.py').write_text(
            'from backend.core.database import AsyncSessionLocal\n', encoding='utf-8'
        )
    monkeypatch.setattr(mod, 'ROOT', tmp_path)
    monkeypatch.setattr(mod, 'LEGACY_SYNC_DB_FILES', frozenset())
    monkeypatch.setattr(mod, 'LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST', frozenset())
    monkeypatch.setattr(mod, 'LEGACY_ASYNC_SCHEDULER_SYNC_DB_ALLOWLIST', frozenset())

    assert mod.main([]) == 0
    capsys.readouterr()

    # 新增 async 路由 Depends(get_db) → 1
    (routes / 'bad_async.py').write_text(
        'from fastapi import Depends\n'
        'from backend.core.database import get_db\n'
        'async def foo(db=Depends(get_db)):\n    return db\n',
        encoding='utf-8',
    )
    assert mod.main([]) == 1
    assert '新增 async 路由同步 get_db' in capsys.readouterr().err
    (routes / 'bad_async.py').unlink()

    # 调度器 async def 同步 DB → 1
    (sched / 'bad_tick.py').write_text(
        'async def tick():\n    SessionLocal()\n', encoding='utf-8'
    )
    assert mod.main([]) == 1
    assert 'async 调度函数引入同步 DB' in capsys.readouterr().err
    (sched / 'bad_tick.py').unlink()

    # 陈旧基线条目 → 1
    monkeypatch.setattr(
        mod, 'LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST',
        frozenset({('backend/api/routes/ghost.py', 'gone')}),
    )
    assert mod.main([]) == 1
    assert '陈旧条目' in capsys.readouterr().err

    # metrics.py::metrics 永久封禁：即使放进 allowlist 也 → 1
    (routes / 'metrics.py').write_text(
        'from fastapi import Depends\n'
        'from backend.core.database import get_db\n'
        'async def metrics(db=Depends(get_db)):\n    return db\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(
        mod, 'LEGACY_ASYNC_ROUTE_SYNC_DB_ALLOWLIST',
        frozenset({('backend/api/routes/metrics.py', 'metrics')}),
    )
    assert mod.main([]) == 1
    assert '永久封禁' in capsys.readouterr().err
