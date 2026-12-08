"""项目型号/产品映射写路径（#1520 垂直切片第二刀：projects.py 去 0-service）。

覆盖 `map/preview`、`map/apply`、`rules/{value}` 删除三条写路径及归一助手。
路由退化为「解析 → 调服务 → 序列化」；异常抛领域类型（``backend.services.errors``），由 api 层统一 handler 翻译为 HTTP（#3296）。

边界（与 #1805 的「历史集合 vs 可发命令目标」切分呼应）：本模块只写**成员行**
（v2.7 D10 派生归属的唯一真源），不写设备列、不删快照、不碰派发面。
ADR-0029 v2.7：成员行按 `match_type` 分 MODEL / PRODUCT 两类，同一批调用只
处理一类；归一规则按类型不同（MODEL 统一大写对齐 getprop 事实，PRODUCT
保留设备原值大小写——adb product 是混合大小写串）。
"""

from __future__ import annotations

from typing import Any, Optional

from backend.services.errors import Conflict, NotFound, UnprocessableEntity
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.schemas.project import ProjectMapConflictOut, ProjectMapPreviewOut
from backend.services.audit_writer import record_audit
from backend.models.host import Device
from backend.models.project import TestProject
from backend.models.project_model import ProjectModel
from backend.realtime.socketio_server import emit_project_changed
from backend.services.project_attribution import MATCH_MODEL, MATCH_PRODUCT
from backend.services.project_registry import (
    USER_SOURCE,
    get_project_or_404,
    require_active_project,
    require_user_project,
)


def blank_to_none(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def normalize_values(values: list[str], match_type: str) -> list[str]:
    """去重 + strip（#644 P2 大小写不对称）。

    MODEL：统一大写——唯一索引按 ``lower(match_value)`` 防双归属，但历史
    join 是全等比较；生产设备 model 事实全大写（getprop 上报），写入统一
    大写即与事实对齐。
    PRODUCT：**保留原大小写**——adb product 串（如 ``MLD-LX3-Movi``）混合
    大小写，大写化会与设备事实脱节；新归因 join 已按 lower 双侧归一。
    """
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        value = blank_to_none(raw)
        if value is None:
            continue
        if match_type == MATCH_MODEL:
            value = value.upper()
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _current_attribution_map(db: Session) -> dict[tuple[str, str], tuple[int, str, str]]:
    """(match_type, lower(value)) → (project_id, project_key, source)。"""
    return {
        (match_type, (match_value or "").lower()): (pid, key, source)
        for pid, match_value, match_type, key, source in (
            db.query(
                ProjectModel.project_id, ProjectModel.match_value,
                ProjectModel.match_type, TestProject.project_key, TestProject.source,
            )
            .join(TestProject, TestProject.id == ProjectModel.project_id)
            .filter(ProjectModel.is_active.is_(True))
            .all()
        )
    }


def _device_current_entry(attribution: dict, device: Device,
                          match_type: str) -> Optional[tuple[int, str, str]]:
    """设备当前归属条目：PRODUCT 优先、MODEL 回退（与读路径同一优先级）。"""
    if device.product:
        entry = attribution.get((MATCH_PRODUCT, device.product.lower()))
        if entry is not None:
            return entry
    if device.model:
        return attribution.get((MATCH_MODEL, device.model.lower()))
    return None


def normalize_models(models: list[str]) -> list[str]:
    """MODEL 类归一薄封装（兼容既有调用与测试）。"""
    return normalize_values(models, MATCH_MODEL)


def map_preview(
    db: Session, project: TestProject, models: list[str], reassign_conflicts: bool,
    match_type: str = MATCH_MODEL,
) -> tuple[ProjectMapPreviewOut, list[Device], dict[str, str]]:
    names = normalize_values(models, match_type)
    if not names:
        raise UnprocessableEntity("models must not be empty")
    # 设备事实按归一匹配（#644 大小写归一回归：设备 model 可能是混合大小写
    # 如 Infinix_X1102D，in_(大写) 全等会 miss——UI 勾选设备事实后映射路径
    # 被锁死）；PRODUCT 按 Device.product 列匹配
    lowered = [n.lower() for n in names]
    value_col = Device.product if match_type == MATCH_PRODUCT else Device.model
    devices = (
        db.query(Device)
        .filter(func.lower(value_col).in_(lowered))
        .all()
    )
    # 归一值 → 设备事实原值（apply 写成员行用原值，join 才全等命中）
    model_facts: dict[str, str] = {}
    for d in devices:
        m = blank_to_none(getattr(d, "product" if match_type == MATCH_PRODUCT else "model"))
        if m is not None:
            model_facts.setdefault(m.lower(), m)
    present_lower = {(blank_to_none(getattr(d, "product" if match_type == MATCH_PRODUCT else "model")) or "").lower() for d in devices}
    unknown = [name for name in names if name.lower() not in present_lower]
    # 设备级归属（v2.7 D10 派生）：PRODUCT 命中优先、MODEL 回退
    attribution = _current_attribution_map(db)
    will: list[Device] = []
    already = 0
    conflicts: list[ProjectMapConflictOut] = []
    for device in devices:
        entry = _device_current_entry(attribution, device, match_type)
        if entry is not None and entry[0] == project.id:
            already += 1
            continue
        is_user = entry is not None and entry[2] == USER_SOURCE
        if is_user and not reassign_conflicts:
            conflicts.append(
                ProjectMapConflictOut(
                    device_id=device.id,
                    serial=device.serial,
                    model=blank_to_none(device.model),
                    from_project_key=entry[1],
                )
            )
            continue
        will.append(device)
    preview = ProjectMapPreviewOut(
        target_project_key=project.project_key,
        models=names,
        will_assign=len(will),
        already_in_target=already,
        conflicts=conflicts,
        unknown_models=unknown,
    )
    return preview, will, model_facts


def preview_project_mapping(
    db: Session,
    *,
    project_key: str,
    models: list[str],
    reassign_conflicts: bool,
    match_type: str = MATCH_MODEL,
) -> ProjectMapPreviewOut:
    """admin 预览：型号/产品值 → 归属变化（含冲突/未知），不写任何状态。"""
    project = get_project_or_404(db, project_key)
    require_user_project(project)
    require_active_project(project)
    preview, _devices, _facts = map_preview(
        db, project, models, reassign_conflicts, match_type,
    )
    return preview


def apply_project_mapping(
    db: Session,
    *,
    project_key: str,
    models: list[str],
    reassign_conflicts: bool,
    actor_id: Optional[int],
    actor_username: Optional[str],
    request: Optional[Any] = None,
    match_type: str = MATCH_MODEL,
) -> ProjectMapPreviewOut:
    """admin 应用映射（写 project_model 成员行 + 审计 + 广播）。"""
    project = get_project_or_404(db, project_key)
    require_user_project(project)
    require_active_project(project)
    preview, _to_assign, model_facts = map_preview(
        db, project, models, reassign_conflicts, match_type,
    )
    if preview.conflicts:
        raise Conflict(
            "models already mapped to another user project"
        )
    # ADR-0029 P1：规则写入 project_model（活跃唯一索引兜底——同类型同值
    # 双归属 INSERT 即 IntegrityError，preview 设备级冲突之外的双保险）。
    # v2.5 语义与 preview 对齐（M3 修正）：SEED 项目占用不算冲突（让位），
    # 仅 USER 项目占用需 reassign_conflicts。
    # #644 回归修复：existing 按归一匹配（lower(lower 唯一索引口径）——
    # 混合大小写旧行（如 Infinix_X1102D）必须命中，让位才生效；新行写
    # **设备事实原值**（model_facts），否则 join 全等 miss 使设备归零。
    # v2.7：查重必须限定 match_type——同值在两类下合法共存。
    for model in preview.models:
        existing = db.execute(
            select(ProjectModel)
            .where(
                func.lower(ProjectModel.match_value) == func.lower(model),
                ProjectModel.match_type == match_type,
                ProjectModel.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if existing is not None and existing.project_id != project.id:
            owner = db.get(TestProject, existing.project_id)
            if owner is not None and owner.source == USER_SOURCE and not reassign_conflicts:
                raise Conflict(
                    f"model {model} already ruled to another project"
                )
            # SEED 占用或 reassign：旧成员行让位（uq 只约束活跃行）
            existing.is_active = False
        if existing is not None and existing.project_id == project.id:
            # #752：同项目大小写变体行必须收敛到设备事实原值——否则 join 全等
            # miss → 预览报 will_assign>0 但设备静默未归属（诊断从 500 变静默 200）。
            fact = model_facts.get(model.lower(), model)
            if existing.match_value != fact:
                existing.match_value = fact
        if existing is None or existing.project_id != project.id:
            try:
                db.add(ProjectModel(
                    project_id=project.id,
                    match_value=model_facts.get(model.lower(), model),
                    match_type=match_type,
                    created_by=actor_id,
                ))
                db.flush()  # 立即触发唯一约束检查（IntegrityError 在此抛出）
            except IntegrityError:
                # 并发双写最后一道：existing 检查与 INSERT 之间被另一请求
                # 抢占同一归一值——409 而非 500（用户可重试）
                db.rollback()
                raise Conflict(
                    f"model {model} concurrently claimed by another project"
                ) from None
    # v2.5 D10 M3：归属派生——apply 只写成员行，不写设备列（无副本可写）
    record_audit(
        db,
        action="apply_project_model",
        resource_type="test_project",
        resource_id=project.id,
        details={
            "project_key": project.project_key,
            "models": preview.models,
            "match_type": match_type,
            "assigned_count": preview.will_assign,
        },
        user_id=actor_id,
        username=actor_username,
        request=request,
    )
    db.commit()
    # 归属变更必须广播——否则 B 端陈旧缓存可一路放行到派发（ADR-0029 D8）。
    emit_project_changed(project.id, "assigned")
    return preview


def remove_project_mapping_rule(
    db: Session,
    *,
    project_key: str,
    model: str,
    actor_id: Optional[int],
    actor_username: Optional[str],
    request: Optional[Any] = None,
    match_type: str = MATCH_MODEL,
) -> dict[str, Any]:
    """删除项目的一条活跃成员行（admin，记审计）。

    成员声明可撤回（map/apply 对已归属别的项目的值 409，错误映射
    如生产 A57→MLD_LX2 残留曾无法通过平台修正）：值脱离项目后，
    对应设备在派生读路径下立即回归下一优先级（PRODUCT 行删除后回退
    MODEL 规则；两者皆无 = 未映射；v2.5 D10 归属派生化——无副本可写，
    无需任何收敛机制）。v2.7：同值可在 MODEL/PRODUCT 各存一行，删除
    必须带 match_type 消歧。
    """
    project = get_project_or_404(db, project_key)
    require_user_project(project)
    require_active_project(project)
    rule = db.execute(
        select(ProjectModel)
        .where(
            ProjectModel.project_id == project.id,
            ProjectModel.match_value == model,
            ProjectModel.match_type == match_type,
            ProjectModel.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if rule is None:
        raise NotFound(
            f"no active rule for model {model}"
        )
    db.delete(rule)
    record_audit(
        db,
        action="remove_project_model",
        resource_type="test_project",
        resource_id=project.id,
        details={
            "project_key": project.project_key,
            "model": model,
            "match_type": match_type,
        },
        user_id=actor_id,
        username=actor_username,
        request=request,
    )
    db.commit()
    emit_project_changed(project.id, "rule_removed")
    return {"project_key": project.project_key, "model": model}
