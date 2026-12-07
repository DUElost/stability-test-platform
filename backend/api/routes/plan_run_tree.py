"""B15 U2：PlanRun 子计划派生 / 归并 / 根树读路由（ADR-0070 D3/D6）。

从 ``plan_runs.py`` 独立挂载，避免突破该文件行数 ceiling（当前 505/507）。
业务逻辑在 ``backend.services.plan_run_tree``。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.api.response import ApiResponse, ok
from backend.api.routes.auth import User, get_current_active_user, require_admin
from backend.api.schemas.plan_run import (
    PlanRunAttachCandidateOut,
    PlanRunAttachChildIn,
    PlanRunDeriveChildIn,
    PlanRunDetailOut,
    PlanRunTreeOut,
    PlanRunTreeResolveOut,
)
from backend.core.database import get_db
from backend.models.plan_run import PlanRun
from backend.services.plan_run_catalog import build_plan_run_detail
from backend.services.plan_run_tree import (
    attach_child_plan_run,
    create_child_plan_run,
    detach_child_plan_run,
    build_plan_run_tree,
    list_attach_candidates,
    topological_plan_run_ids,
)

router = APIRouter(prefix="/api/v1", tags=["plan-runs"])


def _detail_with_tree_fields(db: Session, run: PlanRun) -> PlanRunDetailOut:
    """详情装配暂未透出 U1 树字段（见 U1 Agent Note）；写侧响应在此补丁真值。"""
    detail = build_plan_run_detail(db, run.id)
    return detail.model_copy(
        update={
            "chain_role": run.chain_role or "root",
            "target_device_scope": run.target_device_scope,
            "fallback_plan_triggered": bool(run.fallback_plan_triggered),
            "parent_plan_run_id": run.parent_plan_run_id,
            "root_plan_run_id": run.root_plan_run_id,
            "run_type": run.run_type,
        }
    )


@router.post(
    "/plan-runs/{run_id}/children",
    response_model=ApiResponse[PlanRunDetailOut],
)
def post_plan_run_child(
    run_id: int,
    payload: PlanRunDeriveChildIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """派生 ``catchup`` / ``append`` 子 PlanRun（``run_type=MANUAL``）。"""
    child = create_child_plan_run(
        db,
        run_id,
        chain_role=payload.chain_role,
        device_ids=list(payload.device_ids),
        plan_id=payload.plan_id,
        target_device_scope=payload.target_device_scope,
        timeout_seconds=payload.timeout_seconds,
        use_root_remaining_timeout=payload.use_root_remaining_timeout,
        triggered_by=current_user.username or "manual",
        actor_id=current_user.id,
        actor_username=current_user.username,
    )
    return ok(_detail_with_tree_fields(db, child))


@router.post(
    "/plan-runs/{run_id}/attach-child",
    response_model=ApiResponse[PlanRunDetailOut],
)
def post_plan_run_attach_child(
    run_id: int,
    payload: PlanRunAttachChildIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """将终态孤立 PlanRun 事后挂载为 ``manual_attach``（保留原 ``run_type``）。"""
    child = attach_child_plan_run(
        db,
        run_id,
        child_plan_run_id=payload.child_plan_run_id,
        actor_id=current_user.id,
        actor_username=current_user.username,
    )
    return ok(_detail_with_tree_fields(db, child))


@router.post(
    "/plan-runs/{run_id}/detach",
    response_model=ApiResponse[PlanRunDetailOut],
)
def post_plan_run_detach(
    run_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """将 ``manual_attach`` 子 Run 恢复为独立根（可逆，零物理搬迁）。"""
    child = detach_child_plan_run(
        db,
        run_id,
        actor_id=current_user.id,
        actor_username=current_user.username,
    )
    return ok(_detail_with_tree_fields(db, child))


@router.get(
    "/plan-runs/{run_id}/tree",
    response_model=ApiResponse[PlanRunTreeOut],
)
def get_plan_run_tree(
    run_id: int,
    target_plan_id: int | None = None,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """根级树聚合：节点 / chain_role / 扫描·merge 提示 / 设备最新态。"""
    tree = build_plan_run_tree(db, run_id, target_plan_id=target_plan_id)
    return ok(PlanRunTreeOut.model_validate(tree))


@router.get(
    "/plan-runs/{run_id}/tree/plan-run-ids",
    response_model=ApiResponse[PlanRunTreeResolveOut],
)
def get_plan_run_tree_plan_run_ids(
    run_id: int,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """拓扑序 ``plan_run_ids`` + 物理锚点（供 #4299 消费）。"""
    return ok(PlanRunTreeResolveOut.model_validate(topological_plan_run_ids(db, run_id)))


@router.get(
    "/plan-runs/{run_id}/attach-candidates",
    response_model=ApiResponse[list[PlanRunAttachCandidateOut]],
)
def get_plan_run_attach_candidates(
    run_id: int,
    db: Session = Depends(get_db),
    _current_user: User = Depends(get_current_active_user),
):
    """推荐可事后归并的独立终态 Run，按与根树的设备重合数、结束时间排序。"""
    return ok(list_attach_candidates(db, run_id))
