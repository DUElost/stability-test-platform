#!/usr/bin/env python3
"""控制面同步 DB 调用面静态棘轮门禁（ADR-0074 D2）。

背景：ADR-0074 D2 要求控制面终态收敛为单一异步 ``asyncpg`` 连接池（``DB_POOL_ENGINES=1``），
并在过渡期严禁任何新增 API 路由、服务、调度器或后台任务引入同步 ``SessionLocal``、
``Depends(get_db)``、同步 ``database.engine`` 或私建 ``create_engine`` 连接池。

判据（纯 Python 标准库 AST，适配裸环境 CI ``lint``）：
1. 扫描 ``backend/`` 生产代码（排除 ``backend/tests/``、``backend/agent/``、
   ``backend/alembic/``、``backend/core/database.py``、``backend/core/__init__.py``）：
   - 任何导入或引用 ``SessionLocal`` / ``get_db`` / ``database.engine`` /
     ``get_sync_engine_kwargs`` 的文件必须位于 ``LEGACY_SYNC_DB_FILES`` 基线集合内；
   - 任何非 ``backend/scripts/`` 离线脚本文件不得直接调用 ``sqlalchemy.create_engine``；
2. 棘轮单调收敛：
   - 新增未登记文件命中 → 退出 1（阻断回流）；
   - ``LEGACY_SYNC_DB_FILES`` 中存在已迁清或已删除的陈旧条目 → 退出 1（强制同 PR 下调基线，
     直至清零退役同步引擎）；
   - 扫描文件数异常塌陷（< 50）→ 退出 2。
3. V2 异步路由同步鉴权守卫（#4608-8 / #4624 U1，ADR-0074 D2）：
   - 对 ``backend/api/routes/*.py`` 中非 ``LEGACY_SYNC_DB_FILES`` 的 V2 路由（文件名
     ``*_v2.py``、或顶层 ``APIRouter(prefix="/api/v2...")``、或路由装饰器首参数路径字面量
     以 ``"/api/v2"`` 开头），禁止通过 ``ast.ImportFrom``（含别名）、``ast.Name`` 或
     ``ast.Attribute`` 引用同步鉴权依赖 ``get_current_user`` / ``get_current_active_user`` /
     ``require_admin`` → 退出 1；
   - 支持形态以外的动态前缀/路径形状引用同步鉴权依赖时 fail-closed 标
     ``manual_classify:*`` → 退出 1（交人工分类，不静默放行）。

用法::

    python tools/dev/check_sync_db_ratchet.py --self-test
    python tools/dev/check_sync_db_ratchet.py
    python tools/dev/check_sync_db_ratchet.py --list
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[2]
SCAN_DIR = ROOT / "backend"

#: 定义与兼容重导出根（阶段二物理移除同步引擎前保留，不计入消费方基线）。
EXCLUDED_EXACT: frozenset[str] = frozenset(
    {
        "backend/core/database.py",
        "backend/core/__init__.py",
    }
)

#: 排除非控制面运行态目录：测试、独立 Agent 部署单元、Alembic 离线迁移 CLI（ADR-0074 D2 显式豁免）。
EXCLUDED_PREFIXES: tuple[str, ...] = (
    "backend/tests/",
    "backend/agent/",
    "backend/alembic/",
)

#: 允许使用独立同步 ``create_engine`` 的离线运维脚本目录（不经过运行期共享池）。
OFFLINE_CLI_PREFIX = "backend/scripts/"

_SYNC_DB_IMPORTS: frozenset[str] = frozenset(
    {"SessionLocal", "get_db", "engine", "get_sync_engine_kwargs"}
)
_SYNC_DB_NAMES: frozenset[str] = frozenset({"SessionLocal", "get_db"})

#: V2 异步路由禁止引用的同步鉴权依赖（#4608-8 / #4624 U1，ADR-0074 D2）。
_SYNC_AUTH_DEPENDENCIES: frozenset[str] = frozenset(
    {"get_current_user", "get_current_active_user", "require_admin"}
)
_AUTH_ROUTES_MODULE = "backend.api.routes.auth"
_ROUTES_DIR_PREFIX = "backend/api/routes/"
_V2_ROUTE_DECORATOR_METHODS: frozenset[str] = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "api_route", "websocket"}
)

#: 存量同步 DB 消费方冻结基线（2026-12-11 ADR-0074 D2 第一阶段盘点：77 个文件）。
#: 棘轮规则：只许删、不许增；某文件迁清至 AsyncSessionLocal / get_async_db 后须同 PR 删除本表条目。
LEGACY_SYNC_DB_FILES: frozenset[str] = frozenset(
    {
        "backend/api/routes/agent_api.py",
        "backend/api/routes/agent_compat_supply.py",
        "backend/api/routes/agent_device_return.py",
        "backend/api/routes/agent_evidence.py",
        "backend/api/routes/agent_finishing_guard.py",
        "backend/api/routes/agent_network_supply.py",
        "backend/api/routes/ai_assistant.py",
        "backend/api/routes/auth.py",
        "backend/api/routes/dedup.py",
        "backend/api/routes/devices.py",
        "backend/api/routes/finishing_guard_admin.py",
        "backend/api/routes/heartbeat.py",
        "backend/api/routes/hosts.py",
        "backend/api/routes/jira_handoff.py",
        "backend/api/routes/jobs.py",
        "backend/api/routes/logs.py",
        "backend/api/routes/metrics.py",
        "backend/api/routes/mtbf.py",
        "backend/api/routes/network_supply.py",
        "backend/api/routes/notifications.py",
        "backend/api/routes/plan_run_devices_v2.py",
        "backend/api/routes/plan_run_tree.py",
        "backend/api/routes/plan_runs.py",
        "backend/api/routes/plans.py",
        "backend/api/routes/projects.py",
        "backend/api/routes/results.py",
        "backend/api/routes/runs.py",
        "backend/api/routes/schedules.py",
        "backend/api/routes/script_presence.py",
        "backend/api/routes/scripts.py",
        "backend/api/routes/settings.py",
        "backend/api/routes/stats.py",
        "backend/api/routes/suites.py",
        "backend/api/routes/users.py",
        "backend/core/leader_election.py",
        "backend/scheduler/audit_log_cleanup.py",
        "backend/scheduler/counter_reconciler.py",
        "backend/scheduler/cron_scheduler.py",
        "backend/scheduler/network_session_reaper.py",
        "backend/scheduler/plan_chain_reconciler.py",
        "backend/scheduler/precheck_reaper.py",
        "backend/scheduler/recycler.py",
        "backend/scheduler/revoked_token_cleanup.py",
        "backend/scheduler/signal_link_reconciler.py",
        "backend/scripts/batch_hot_update.py",
        "backend/scripts/bootstrap_admin.py",
        "backend/scripts/check_host_duplicates.py",
        "backend/scripts/clean_terminal_execution_state.py",
        "backend/scripts/compat_rerun_retention.py",
        "backend/scripts/init_dev_db.py",
        "backend/scripts/init_device_return.py",
        "backend/scripts/migrate_host_ssh_credentials.py",
        "backend/scripts/reset_dev_admin_password.py",
        "backend/services/admission_pump.py",
        "backend/services/agent_installer.py",
        "backend/services/ai_assistant/orchestrator.py",
        "backend/services/compat_rerun.py",
        "backend/services/dashboard_summary_publisher.py",
        "backend/services/dedup_extract.py",
        "backend/services/dedup_scan.py",
        "backend/services/evidence_publication.py",
        "backend/services/flash_prereqs.py",
        "backend/services/host_capabilities.py",
        "backend/services/host_health_probe.py",
        "backend/services/host_upgrade_gate.py",
        "backend/services/notification_service.py",
        "backend/services/partition_mode_admission.py",
        "backend/services/plan_dispatcher.py",
        "backend/services/plan_run_finalization.py",
        "backend/services/post_completion.py",
        "backend/services/precheck/runner.py",
        "backend/services/realtime_ports.py",
        "backend/services/script_presence.py",
        "backend/services/shadow_delivery.py",
        "backend/services/shadow_merge.py",
        "backend/services/shadow_scan_rounds.py",
        "backend/tasks/saq_tasks.py",
    }
)


def is_excluded(rel: str, name: str = "") -> bool:
    """按路径边界排除非运行态/定义根，绝不以 ``test_`` 文件名前缀跳过生产代码（如 ``test_plans_v2.py``）。"""
    _ = name
    if rel in EXCLUDED_EXACT:
        return True
    if "/tests/" in f"/{rel}":
        return True
    return rel.startswith(EXCLUDED_PREFIXES)


def _attr_parts(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _resolve_import_from(rel: str, module: str | None, level: int) -> str:
    """按文件相对路径解析绝对/相对 ``from ... import ...`` 的规范模块名。"""
    if level <= 0:
        return module or ""
    normalized = rel.replace("\\", "/")
    if normalized.endswith(".py"):
        normalized = normalized[:-3]
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        return ""
    pkg_parts = parts[:-1]
    drop = level - 1
    if drop > len(pkg_parts):
        return ""
    base = pkg_parts[: len(pkg_parts) - drop]
    extra = [p for p in (module or "").split(".") if p]
    return ".".join(base + extra)


_SYNC_DB_QUALIFIED_TARGETS: frozenset[tuple[str, ...]] = frozenset(
    {("backend", "core", "database", sym) for sym in _SYNC_DB_IMPORTS}
    | {("backend", "core", sym) for sym in _SYNC_DB_IMPORTS}
)
_SA_CREATE_ENGINE_TARGETS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("sqlalchemy", "create_engine"),
        ("sqlalchemy", "engine", "create_engine"),
    }
)


def sync_db_hits(source: str, rel: str = "<snippet>") -> list[tuple[int, str]]:
    """纯 AST 扫描单文件中的同步 DB 入口引用，返回 ``[(lineno, kind), ...]``。"""
    tree = ast.parse(source, filename=rel)
    hits: list[tuple[int, str]] = []
    alias_to_target: dict[str, tuple[str, ...]] = {}
    wildcard_db = False
    wildcard_sa = False
    check_create_engine = not rel.startswith(OFFLINE_CLI_PREFIX)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            resolved_mod = _resolve_import_from(rel, node.module, node.level)
            mod_parts = tuple(p for p in resolved_mod.split(".") if p)
            is_db_mod = resolved_mod in ("backend.core.database", "backend.core")
            is_sa_mod = resolved_mod in ("sqlalchemy", "sqlalchemy.engine")
            for alias in node.names:
                if alias.name == "*":
                    if is_db_mod:
                        wildcard_db = True
                    if check_create_engine and is_sa_mod:
                        wildcard_sa = True
                    continue
                local_name = alias.asname or alias.name
                if mod_parts:
                    alias_to_target[local_name] = mod_parts + (alias.name,)
                if is_db_mod and alias.name in _SYNC_DB_IMPORTS:
                    hits.append((node.lineno, f"import:{alias.name}"))
                elif alias.name in _SYNC_DB_NAMES:
                    hits.append((node.lineno, f"import:{alias.name}"))
                elif check_create_engine and is_sa_mod and alias.name == "create_engine":
                    hits.append((node.lineno, "import:create_engine"))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(p for p in alias.name.split(".") if p)
                if not parts:
                    continue
                if alias.asname:
                    alias_to_target[alias.asname] = parts
                else:
                    alias_to_target[parts[0]] = (parts[0],)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr in _SYNC_DB_NAMES:
                hits.append((node.lineno, f"attr:{node.attr}"))
            parts = _attr_parts(node)
            if parts:
                head = parts[0]
                prefix = alias_to_target.get(head)
                resolved_chain = (prefix + tuple(parts[1:])) if prefix else tuple(parts)
                if resolved_chain in _SYNC_DB_QUALIFIED_TARGETS:
                    hits.append((node.lineno, f"db_attr:{node.attr}"))
                elif check_create_engine and resolved_chain in _SA_CREATE_ENGINE_TARGETS:
                    hits.append((node.lineno, "call:sqlalchemy.create_engine"))
        elif isinstance(node, ast.Name):
            if node.id in _SYNC_DB_NAMES:
                hits.append((node.lineno, f"name:{node.id}"))
            elif wildcard_db and node.id in _SYNC_DB_IMPORTS:
                hits.append((node.lineno, f"wildcard:{node.id}"))
            elif check_create_engine:
                target = alias_to_target.get(node.id)
                if target in _SA_CREATE_ENGINE_TARGETS or (wildcard_sa and node.id == "create_engine"):
                    hits.append((node.lineno, "name:create_engine"))

    return sorted(set(hits))


def _is_v2_api_literal(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("/api/v2")
    )


def _is_str_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _iter_apirouter_calls(tree: ast.AST):
    """顶层 ``router = APIRouter(...)`` 调用。"""
    if not isinstance(tree, ast.Module):
        return
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "APIRouter"
        ):
            yield value


def _is_route_decorator_call(decorator: ast.AST) -> bool:
    return (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr in _V2_ROUTE_DECORATOR_METHODS
    )


def _declares_v2_router(tree: ast.AST) -> bool:
    """顶层 ``APIRouter(prefix="/api/v2...")`` 声明。"""
    for value in _iter_apirouter_calls(tree):
        for kw in value.keywords:
            if kw.arg == "prefix" and _is_v2_api_literal(kw.value):
                return True
    return False


def _has_v2_route_decorator(tree: ast.AST) -> bool:
    """路由装饰器首参数路径字面量以 ``"/api/v2"`` 开头。"""
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not _is_route_decorator_call(decorator):
                continue
            if decorator.args and _is_v2_api_literal(decorator.args[0]):
                return True
    return False


def _has_indeterminate_route_shape(tree: ast.AST) -> bool:
    """存在无法静态判定是否 V2 的前缀/路径表达式（fail-closed 交人工分类）。"""
    for value in _iter_apirouter_calls(tree):
        for kw in value.keywords:
            if (
                kw.arg == "prefix"
                and not _is_str_literal(kw.value)
            ):
                return True
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not _is_route_decorator_call(decorator):
                continue
            if not decorator.args or not _is_str_literal(decorator.args[0]):
                return True
    return False


def _sync_auth_reference_hits(tree: ast.AST, rel: str) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if _resolve_import_from(rel, node.module, node.level) != _AUTH_ROUTES_MODULE:
                continue
            for alias in node.names:
                if alias.name in _SYNC_AUTH_DEPENDENCIES:
                    hits.append((node.lineno, f"import:{alias.name}"))
        elif isinstance(node, ast.Name):
            if node.id in _SYNC_AUTH_DEPENDENCIES:
                hits.append((node.lineno, f"name:{node.id}"))
        elif isinstance(node, ast.Attribute):
            if node.attr in _SYNC_AUTH_DEPENDENCIES:
                hits.append((node.lineno, f"attr:{node.attr}"))
    return sorted(set(hits))


def v2_sync_auth_hits(source: str, rel: str = "<snippet>") -> list[tuple[int, str]]:
    """纯 AST 扫描 V2 异步路由文件中的同步鉴权依赖引用，返回 ``[(lineno, kind), ...]``。

    输入形态（#4624 §3.1 有限清单）：``backend/api/routes/*.py`` 且不在
    ``LEGACY_SYNC_DB_FILES`` 中的模块，满足 ① 文件名 ``*_v2.py``、② 顶层
    ``APIRouter(prefix="/api/v2...")``、③ 路由装饰器首参数路径字面量以 ``"/api/v2"``
    开头 任一条件；引用形态覆盖 ``ast.ImportFrom``（含 ``as`` 别名）、``ast.Name``
    与 ``ast.Attribute``。

    支持形态以外但无法静态判定是否为 V2 的路由形状（如前缀/路径为变量表达式）且引用
    同步鉴权依赖时，fail-closed 返回 ``manual_classify:*`` 命中，交人工分类。
    """
    if rel in LEGACY_SYNC_DB_FILES:
        return []
    if not (rel.startswith(_ROUTES_DIR_PREFIX) and rel.endswith(".py")):
        return []
    tree = ast.parse(source, filename=rel)
    if Path(rel).name.endswith("_v2.py") or _declares_v2_router(tree) or _has_v2_route_decorator(tree):
        return _sync_auth_reference_hits(tree, rel)
    if _has_indeterminate_route_shape(tree):
        return [
            (lineno, f"manual_classify:{kind}")
            for lineno, kind in _sync_auth_reference_hits(tree, rel)
        ]
    return []


def scan_v2_sync_auth(root: Path = ROOT) -> dict[str, list[tuple[int, str]]]:
    """扫描 ``backend/api/routes/*.py`` 中的 V2 同步鉴权引用。"""
    routes_dir = root / "backend" / "api" / "routes"
    found: dict[str, list[tuple[int, str]]] = {}
    if not routes_dir.is_dir():
        return found
    for path in sorted(routes_dir.glob("*.py")):
        rel = path.relative_to(root).as_posix()
        if is_excluded(rel, path.name):
            continue
        hits = v2_sync_auth_hits(path.read_text(encoding="utf-8"), rel)
        if hits:
            found[rel] = hits
    return found


def scan_repo(root: Path = ROOT) -> tuple[int, dict[str, list[tuple[int, str]]]]:
    """扫描仓库 ``backend/``，返回 ``(扫描文件总数, {rel_path: hits})``。"""
    backend_dir = root / "backend"
    scanned = 0
    found: dict[str, list[tuple[int, str]]] = {}
    if not backend_dir.is_dir():
        return 0, found
    for path in sorted(backend_dir.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if is_excluded(rel, path.name):
            continue
        scanned += 1
        hits = sync_db_hits(path.read_text(encoding="utf-8"), rel)
        if hits:
            found[rel] = hits
    return scanned, found


def evaluate_ratchet(
    actual: dict[str, list[tuple[int, str]]],
    baseline: Iterable[str] = LEGACY_SYNC_DB_FILES,
) -> tuple[list[str], list[str]]:
    """对比扫描结果与基线，返回 ``(new_regressions, stale_baseline_entries)``。"""
    baseline_set = set(baseline)
    actual_set = set(actual.keys())
    return sorted(actual_set - baseline_set), sorted(baseline_set - actual_set)


def _self_test() -> None:
    """离线红绿双向自证（纯内存 AST，不依赖外部环境）。"""
    # 1) 纯异步路由/服务 + 文档提及 SessionLocal → 绿（零误报）
    clean_async = '''
"""注意：不得再使用 SessionLocal 或 get_db。"""
from fastapi import Depends
from backend.core.database import AsyncSessionLocal, get_async_db, pool_capacity

async def endpoint(db=Depends(get_async_db)):
    # 注释提及 SessionLocal() 不得误报
    async with AsyncSessionLocal() as s:
        return pool_capacity(), db, s
'''
    assert sync_db_hits(clean_async, "backend/api/routes/new_v2.py") == [], "纯异步代码误报"

    # 2) 新增路由引入 Depends(get_db) → 红
    bad_get_db = """
from fastapi import Depends
from backend.core.database import get_db

def route(db=Depends(get_db)):
    return db
"""
    assert sync_db_hits(bad_get_db, "backend/api/routes/bad.py"), "漏检 Depends(get_db)"

    # 3) 新增服务调用 SessionLocal() → 红
    bad_session = """
from backend.core.database import SessionLocal

def work():
    with SessionLocal() as db:
        return db
"""
    assert sync_db_hits(bad_session, "backend/services/bad.py"), "漏检 SessionLocal"

    # 4) 通过模块别名或全路径绕过读取同步 engine → 红
    bad_alias = """
import backend.core.database as db_mod
x = db_mod.engine
"""
    assert sync_db_hits(bad_alias, "backend/services/bad_alias.py"), "漏检 alias.engine"

    bad_dotted = """
import backend.core.database
x = backend.core.database.engine
"""
    assert sync_db_hits(bad_dotted, "backend/services/bad_dotted.py"), "漏检 dotted engine"

    # 5) 在运行期服务私建同步 create_engine → 红；离线 backend/scripts/ 允许
    bad_private_engine = """
from sqlalchemy import create_engine
eng = create_engine("postgresql+psycopg://u:p@h/db")
"""
    assert sync_db_hits(bad_private_engine, "backend/services/sneaky.py"), "漏检私建 create_engine"
    assert sync_db_hits(bad_private_engine, "backend/scripts/cli_tool.py") == [], "误报离线 CLI"

    # 5b) R1：test_*.py 生产业务模块（如 test_plans_v2.py）不得被静默豁免；仅 tests/ 目录排除
    assert is_excluded("backend/api/routes/test_plans_v2.py", "test_plans_v2.py") is False
    assert is_excluded("backend/tests/test_plans_v2.py", "test_plans_v2.py") is True

    # 5c) R2：SQLAlchemy 子模块、跨目录相对导入、backend.core 重导出与星号导入全拦截
    r2_cases = [
        ("backend/services/p1.py", "from sqlalchemy.engine import create_engine\ncreate_engine('x')\n"),
        ("backend/services/p2.py", "import sqlalchemy.engine\nsqlalchemy.engine.create_engine('x')\n"),
        ("backend/services/p3.py", "from sqlalchemy import engine as sa_eng\nsa_eng.create_engine('x')\n"),
        ("backend/services/p4.py", "from ..core.database import engine\nx = engine\n"),
        ("backend/services/p5.py", "from ..core import engine\nx = engine\n"),
        ("backend/services/p6.py", "from ..core import database\nx = database.engine\n"),
        ("backend/api/routes/p7.py", "from ...core.database import engine\nx = engine\n"),
        ("backend/services/p8.py", "import backend.core\nx = backend.core.engine\n"),
        ("backend/services/p9.py", "import backend.core as c\nx = c.engine\n"),
        ("backend/services/p10.py", "from backend import core\nx = core.database.engine\n"),
        ("backend/services/p11.py", "from backend.core.database import *\nx = engine\n"),
    ]
    for path, snippet in r2_cases:
        assert sync_db_hits(snippet, path), f"R2 漏检: {path} -> {snippet!r}"

    # 合法类型标注 / 异步用法不得误报
    assert sync_db_hits(
        "from sqlalchemy import engine as sa_eng\ndef f(x: sa_eng.Engine): return x\n",
        "backend/services/clean_typing.py",
    ) == []
    assert sync_db_hits(
        "import backend.core.database as db\nx = db.AsyncSessionLocal\n",
        "backend/services/clean_async_mod.py",
    ) == []

    # 6) 棘轮双向：新增文件红、陈旧基线红、精确匹配绿
    new_reg, stale = evaluate_ratchet(
        {"backend/services/a.py": [(1, "import:SessionLocal")], "backend/services/new.py": [(2, "name:SessionLocal")]},
        baseline={"backend/services/a.py", "backend/services/migrated.py"},
    )
    assert new_reg == ["backend/services/new.py"]
    assert stale == ["backend/services/migrated.py"]
    assert evaluate_ratchet({"backend/services/a.py": [(1, "name:SessionLocal")]}, baseline={"backend/services/a.py"}) == ([], [])

    # 7) V2 异步路由同步鉴权守卫（#4624 §3.1 有限 5 红 / 4 绿清单）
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
    for path, snippet in red_cases:
        assert v2_sync_auth_hits(snippet, path), f"V2 同步鉴权守卫漏检: {path} -> {snippet!r}"

    # 绿 1：迁移后的 delivery_v2 / monitoring_v2 / abort_v2 使用纯异步依赖
    migrated_async = (
        "from fastapi import APIRouter, Depends\n"
        "from backend.api.routes.auth import (\n"
        "    User,\n"
        "    get_current_active_user_async,\n"
        "    require_admin_async,\n"
        ")\n"
        "router = APIRouter(prefix=\"/api/v2\")\n"
        "@router.get(\"/live\")\n"
        "async def live(\n"
        "    user: User = Depends(get_current_active_user_async),\n"
        "    admin: User = Depends(require_admin_async),\n"
        "):\n"
        "    return user, admin\n"
    )
    for name in ("delivery_v2.py", "monitoring_v2.py", "abort_v2.py"):
        assert v2_sync_auth_hits(
            migrated_async, f"backend/api/routes/{name}"
        ) == [], f"迁移后异步路由误报: {name}"

    # 绿 2：ws_v2.py 使用 authenticate_token_async
    ws_async = (
        "from fastapi import APIRouter\n"
        "from backend.services.auth_session import authenticate_token_async\n"
        "router = APIRouter(tags=[\"realtime-v2\"])\n"
        "@router.get(\"/api/v2/events/stream\")\n"
        "async def stream(token: str):\n"
        "    return await authenticate_token_async(None, token, expected_type=\"access\")\n"
    )
    assert v2_sync_auth_hits(ws_async, "backend/api/routes/ws_v2.py") == []

    # 绿 3：存量 V1 文件 plan_run_devices_v2.py（LEGACY_SYNC_DB_FILES 且 prefix="/api/v1"）
    assert "backend/api/routes/plan_run_devices_v2.py" in LEGACY_SYNC_DB_FILES
    legacy_v1 = (
        "from fastapi import APIRouter, Depends\n"
        "from backend.api.routes.auth import User, get_current_active_user\n"
        "router = APIRouter(prefix=\"/api/v1\")\n"
        "@router.get(\"/plan-runs/{run_id}/devices\")\n"
        "def devices(_user: User = Depends(get_current_active_user)):\n"
        "    return []\n"
    )
    assert v2_sync_auth_hits(
        legacy_v1, "backend/api/routes/plan_run_devices_v2.py"
    ) == [], "存量 V1 文件 plan_run_devices_v2.py 误报"

    # 绿 4：artifacts_v2 / telemetry_v2 使用 verify_agent_secret
    agent_secret_routes = (
        "from fastapi import APIRouter, Depends\n"
        "from backend.api.routes.auth import verify_agent_secret\n"
        "router = APIRouter(prefix=\"/api/v2\")\n"
        "@router.post(\"/heartbeat\")\n"
        "async def heartbeat(_: bool = Depends(verify_agent_secret)):\n"
        "    return {}\n"
    )
    for name in ("artifacts_v2.py", "telemetry_v2.py"):
        assert v2_sync_auth_hits(
            agent_secret_routes, f"backend/api/routes/{name}"
        ) == [], f"verify_agent_secret 路由误报: {name}"

    # fail-closed：无法静态判定前缀字面量的路由引用同步鉴权 → 需人工分类（必红）
    indeterminate_prefix = (
        "from fastapi import APIRouter, Depends\n"
        "from backend.api.routes.auth import get_current_active_user\n"
        "API_PREFIX = \"/api/v2\"\n"
        "router = APIRouter(prefix=API_PREFIX)\n"
        "@router.get(\"/items\")\n"
        "def items(user=Depends(get_current_active_user)):\n"
        "    return user\n"
    )
    manual_hits = v2_sync_auth_hits(indeterminate_prefix, "backend/api/routes/ambiguous.py")
    assert manual_hits and all(
        kind.startswith("manual_classify:") for _, kind in manual_hits
    ), "动态前缀路由未 fail-closed 交人工分类"
    # 明确的 V1 字面量前缀不属于 V2 路由 → 绿（不迁移 V1）
    literal_v1 = (
        "from fastapi import APIRouter, Depends\n"
        "from backend.api.routes.auth import get_current_active_user\n"
        "router = APIRouter(prefix=\"/api/v1\")\n"
        "@router.get(\"/items\")\n"
        "def items(user=Depends(get_current_active_user)):\n"
        "    return user\n"
    )
    assert v2_sync_auth_hits(literal_v1, "backend/api/routes/legacy_v1.py") == []

    print(
        "[OK] check_sync_db_ratchet self-test 通过（纯异步绿 / get_db·SessionLocal·engine·"
        "create_engine·新增·陈旧基线红 / V2 同步鉴权 5 红 4 绿 + 动态前缀 fail-closed）"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="控制面同步 DB 调用面棘轮门禁（ADR-0074 D2）")
    parser.add_argument("--self-test", action="store_true", help="离线红绿双向自证")
    parser.add_argument("--list", action="store_true", help="按引用数降序列出全部存量同步 DB 文件")
    args = parser.parse_args(argv)

    if args.self_test:
        _self_test()
        return 0

    scanned, found = scan_repo(ROOT)
    if scanned < 50:
        print(f"[FAIL] 扫描面塌陷：仅扫描到 {scanned} 个 backend Python 文件", file=sys.stderr)
        return 2

    if args.list:
        for rel, hits in sorted(found.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            print(f"{len(hits):3d}  {rel}")
        print(f"总计：{len(found)} 个存量同步 DB 文件（共扫描 {scanned} 个生产文件）")
        return 0

    new_regressions, stale_entries = evaluate_ratchet(found, LEGACY_SYNC_DB_FILES)
    v2_auth_hits = scan_v2_sync_auth(ROOT)
    if new_regressions or stale_entries or v2_auth_hits:
        if new_regressions:
            print("[FAIL] 检测到新增同步 DB 消费方（违反 ADR-0074 D2，必须改用 AsyncSessionLocal / get_async_db）：", file=sys.stderr)
            for rel in new_regressions:
                sample = ", ".join(f"L{ln}:{kind}" for ln, kind in found[rel][:5])
                print(f"  + {rel} ({sample})", file=sys.stderr)
        if stale_entries:
            print("[FAIL] LEGACY_SYNC_DB_FILES 存在已迁清/已删除的陈旧条目，请同 PR 从基线移除（棘轮只降不升）：", file=sys.stderr)
            for rel in stale_entries:
                print(f"  - {rel}", file=sys.stderr)
        if v2_auth_hits:
            print(
                "[FAIL] V2 异步路由（或无法静态判定前缀、需人工分类的路由）引用了同步鉴权依赖"
                "（违反 ADR-0074 D2，必须改用 get_current_user_async / "
                "get_current_active_user_async / require_admin_async）：",
                file=sys.stderr,
            )
            for rel, hits in sorted(v2_auth_hits.items()):
                sample = ", ".join(f"L{ln}:{kind}" for ln, kind in hits[:5])
                print(f"  + {rel} ({sample})", file=sys.stderr)
        return 1

    print(
        f"[OK] sync-db-ratchet 通过：存量同步 DB 消费方 {len(found)} / 基线 {len(LEGACY_SYNC_DB_FILES)} 个文件"
        f"（共扫描 {scanned} 个控制面生产文件，零新增回流；V2 同步鉴权引用 0）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
