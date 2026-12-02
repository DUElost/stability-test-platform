"""B12-U11 / #4206 C16 — 派发闸覆盖收口与 HTTP 接线钉子。

覆盖：
1. 绕过 HTTP 直调 ``prepare_plan_run`` / ``dispatch_plan_sync`` 派发无组刷机
   Plan 至 capable 主机 → 同闸拒绝 ``atomic_protection_lost``；
2. ``plans.py`` preview/run 两处必须显式调用共享
   ``assert_atomic_protection_gate``（删除调用 → 本文件 AST 钉子变红）；
3. 无能力主机滚动降级与 C13.3 一致，不误拒；
4. 闸函数单一实现：HTTP 与 dispatcher 共用 sync 模块导出，禁止复制判定。
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from backend.agent.contracts.capabilities import ATOMIC_COMMIT
from backend.api.routes import plans as plans_routes
from backend.models.enums import DeviceStatus, HostStatus
from backend.models.host import Device, Host
from backend.models.plan import Plan, PlanStep
from backend.models.script import Script
from backend.services import plan_dispatcher_sync as sync_mod
from backend.services.plan_dispatcher_core import PlanDispatchError
from backend.services.plan_dispatcher_sync import (
    assert_atomic_protection_gate,
    dispatch_plan_sync,
    prepare_plan_run,
)

CAPABLE = [ATOMIC_COMMIT]
OLD_HOST: list[str] = []

_PLANS_PY = (
    Path(__file__).resolve().parents[2] / "api" / "routes" / "plans.py"
)
_SYNC_PY = (
    Path(__file__).resolve().parents[2] / "services" / "plan_dispatcher_sync.py"
)
_GATE_NAME = "assert_atomic_protection_gate"


def _func_def(tree: ast.AST, name: str) -> ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def _calls_named(fn: ast.FunctionDef, name: str) -> list[ast.Call]:
    out: list[ast.Call] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == name:
            out.append(node)
        elif isinstance(func, ast.Attribute) and func.attr == name:
            out.append(node)
    return out


@pytest.fixture
def flash_plan_fixture(db_session):
    """无 atomic_group 的刷机 Plan + ONLINE 设备，能力由调用方设置。"""
    host = Host(
        id="u11-h1",
        hostname="u11-h1",
        status=HostStatus.ONLINE.value,
        agent_capabilities=None,
    )
    device = Device(
        serial="U11-D1",
        host_id="u11-h1",
        status=DeviceStatus.ONLINE.value,
        model="U11",
    )
    script = Script(
        name="flash_firmware",
        script_type="python",
        version="1.4.7",
        nfs_path="/s/flash_firmware.py",
        content_sha256="u11flash",
        default_params={},
        capabilities=["progress_stamps"],
    )
    plan = Plan(name="u11-groupless-flash")
    db_session.add_all([host, device, script, plan])
    db_session.flush()
    db_session.add(
        PlanStep(
            plan_id=plan.id,
            step_key="flash",
            script_name="flash_firmware",
            script_version="1.4.7",
            stage="init",
            sort_order=0,
            timeout_seconds=1800,
            retry=0,
            enabled=True,
            atomic_group=None,
        )
    )
    db_session.commit()
    return {"plan": plan, "device": device, "host": host}


def _set_host_caps(db, host: Host, caps) -> None:
    host.agent_capabilities = caps
    db.commit()


# ── C16.1：非 HTTP 入口挂闸 ─────────────────────────────────────────────────


@pytest.mark.parametrize("entry", ["prepare", "dispatch"])
def test_groupless_flash_rejected_via_dispatcher_entries_c16_1(
    db_session, flash_plan_fixture, entry,
):
    f = flash_plan_fixture
    _set_host_caps(db_session, f["host"], CAPABLE)

    with pytest.raises(PlanDispatchError) as ei:
        if entry == "prepare":
            prepare_plan_run(
                plan_id=f["plan"].id,
                device_ids=[f["device"].id],
                triggered_by="u11-pytest",
                db=db_session,
                run_type="MANUAL",
            )
        else:
            dispatch_plan_sync(
                plan_id=f["plan"].id,
                device_ids=[f["device"].id],
                triggered_by="u11-pytest",
                db=db_session,
                run_type="SCHEDULE",
            )

    detail = ei.value.detail()
    assert isinstance(detail, dict)
    assert detail["code"] == "atomic_protection_lost"
    assert detail["violations"]
    assert detail["violations"][0]["host_id"] == "u11-h1"
    assert detail["violations"][0]["script_name"] == "flash_firmware"


def test_groupless_flash_passes_on_old_host_c13_3(db_session, flash_plan_fixture):
    """C13.3 / U11：无能力主机经 prepare 滚动降级，不得误拒。"""
    f = flash_plan_fixture
    _set_host_caps(db_session, f["host"], OLD_HOST)

    pr = prepare_plan_run(
        plan_id=f["plan"].id,
        device_ids=[f["device"].id],
        triggered_by="u11-pytest",
        db=db_session,
        run_type="CHAIN",
    )
    assert pr.id is not None
    assert pr.status == "QUEUED"


def test_dispatch_plan_sync_inherits_gate_on_old_host(db_session, flash_plan_fixture):
    f = flash_plan_fixture
    _set_host_caps(db_session, f["host"], None)

    pr = dispatch_plan_sync(
        plan_id=f["plan"].id,
        device_ids=[f["device"].id],
        triggered_by="u11-pytest",
        db=db_session,
        run_type="SCHEDULE",
    )
    assert pr.status == "QUEUED"


# ── C16.2：HTTP preview/run 接线钉子（删调用必须变红）──────────────────────


def test_http_preview_and_run_call_shared_gate_ast_nail():
    """删除 plans.py 两处 assert_atomic_protection_gate 调用必须使本测试变红。"""
    tree = ast.parse(_PLANS_PY.read_text(encoding="utf-8"), filename=str(_PLANS_PY))
    for fn_name in ("preview_plan_run", "run_plan"):
        calls = _calls_named(_func_def(tree, fn_name), _GATE_NAME)
        assert len(calls) >= 1, (
            f"plans.py::{fn_name} 未调用 {_GATE_NAME}——"
            "HTTP 接线钉子回归（U9 needs-fix / C16.2）"
        )


def test_prepare_plan_run_calls_shared_gate_ast_nail():
    tree = ast.parse(_SYNC_PY.read_text(encoding="utf-8"), filename=str(_SYNC_PY))
    calls = _calls_named(_func_def(tree, "prepare_plan_run"), _GATE_NAME)
    assert len(calls) >= 1, (
        f"prepare_plan_run 未调用 {_GATE_NAME}——"
        "SCHEDULE/CHAIN/AI 旁路会漏闸（C16.1）"
    )


def test_shared_gate_is_single_implementation():
    """禁止在 plans.py 再复制一份判定；必须 import sync 导出。"""
    assert plans_routes.assert_atomic_protection_gate is assert_atomic_protection_gate
    assert plans_routes.assert_atomic_protection_gate is sync_mod.assert_atomic_protection_gate
    # 定义只在 sync 模块；plans 不得再 def 同名或私有副本。
    plans_src = _PLANS_PY.read_text(encoding="utf-8")
    tree = ast.parse(plans_src)
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name in {_GATE_NAME, f"_{_GATE_NAME}"}
    }
    assert not defined, (
        f"plans.py 不得本地定义闸函数 {defined}；须 import sync 单一实现"
    )
    assert "def assert_atomic_protection_gate" in inspect.getsource(sync_mod)


def test_http_preview_invokes_gate_before_preview_dispatch(monkeypatch, db_session):
    """行为钉子：preview 路径不经 prepare，必须先打闸。"""
    calls: list[tuple[int, list[int]]] = []

    def _spy(db, plan_id, device_ids):
        calls.append((plan_id, list(device_ids)))
        raise PlanDispatchError(
            "atomic_protection_lost: spy",
            atomic_protection_violations=[{
                "code": "atomic_protection_lost",
                "step_key": "flash",
                "host_id": "spy",
                "device_ids": list(device_ids),
                "script_name": "flash_firmware",
                "script_version": "1.4.7",
                "message": "spy",
            }],
        )

    monkeypatch.setattr(plans_routes, "assert_atomic_protection_gate", _spy)
    monkeypatch.setattr(
        plans_routes,
        "preview_plan_dispatch_sync",
        lambda **kw: (_ for _ in ()).throw(AssertionError("preview 不得在闸前执行")),
    )

    class _Payload:
        device_ids = [42]
        network_pool_id = None
        wifi_pool_id = None

    monkeypatch.setattr(
        plans_routes,
        "resolve_requested_network_pool_id",
        lambda *a, **k: (None, None),
    )
    monkeypatch.setattr(
        plans_routes,
        "require_network_pool_matches_plan",
        lambda *a, **k: None,
    )

    with pytest.raises(Exception) as ei:  # HTTPException
        plans_routes.preview_plan_run(
            plan_id=7,
            payload=_Payload(),  # type: ignore[arg-type]
            db=db_session,
            _current_user=object(),  # type: ignore[arg-type]
        )

    assert calls == [(7, [42])]
    exc = ei.value
    assert getattr(exc, "status_code", None) == 400
    assert exc.detail["code"] == "atomic_protection_lost"


def test_http_run_invokes_gate(monkeypatch, db_session):
    calls: list[tuple[int, list[int]]] = []

    def _spy(db, plan_id, device_ids):
        calls.append((plan_id, list(device_ids)))
        raise PlanDispatchError(
            "atomic_protection_lost: spy",
            atomic_protection_violations=[{
                "code": "atomic_protection_lost",
                "step_key": "flash",
                "host_id": "spy",
                "device_ids": list(device_ids),
                "script_name": "flash_firmware",
                "script_version": "1.4.7",
                "message": "spy",
            }],
        )

    monkeypatch.setattr(plans_routes, "assert_atomic_protection_gate", _spy)
    monkeypatch.setattr(
        plans_routes,
        "prepare_plan_run",
        lambda **kw: (_ for _ in ()).throw(AssertionError("prepare 不得在闸前执行")),
    )
    monkeypatch.setattr(
        plans_routes,
        "resolve_requested_network_pool_id",
        lambda *a, **k: (None, None),
    )
    monkeypatch.setattr(
        plans_routes,
        "require_network_pool_matches_plan",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(plans_routes, "_dispatch_warnings", lambda *a, **k: [])

    class _Payload:
        device_ids = [99]
        network_pool_id = None
        wifi_pool_id = None
        note = None
        confirmation_fingerprint = None

    class _User:
        username = "u11"

    with pytest.raises(Exception) as ei:
        plans_routes.run_plan(
            plan_id=8,
            payload=_Payload(),  # type: ignore[arg-type]
            db=db_session,
            current_user=_User(),  # type: ignore[arg-type]
        )

    assert calls == [(8, [99])]
    assert ei.value.status_code == 400
    assert ei.value.detail["code"] == "atomic_protection_lost"
