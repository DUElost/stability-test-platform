"""项目归属派生查询（ADR-0029 v2.7 D10）——成员行匹配的唯一事实源。

归属 = 先按 `device.product` 精确命中活跃 PRODUCT 成员行，miss 再按
`device.model` 命中活跃 MODEL 成员行（product 优先、model 回退）。
无副本列、无 pinned 例外——例外走未来的 device_project_override（当前无真实需求）。

本模块是全部归属读路径的共享内核：Python 侧用 `resolve_project_id`，
SQL 侧用 `device_project_id_expr`（COALESCE 双标量子查询，天然表达优先级），
join/EXISTS 场景用 `attribution_join_on`。各视图不得再自行复制 join 条件——
v2.5 的教训是「缓存副本各自演化」，多套等值条件就是它的变体。
"""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.orm import Session

from backend.models.project_model import ProjectModel

logger = logging.getLogger(__name__)

MATCH_MODEL = "MODEL"
MATCH_PRODUCT = "PRODUCT"


def _active_rule(match_type: str, device_value_col):
    """活跃成员行 → project_id 的相关标量子查询（同类型内唯一）。

    用 aliased 副本做子查询 FROM：外层查询常已含 project_model（join 形态），
    直接引用会被 auto-correlate 剥掉 FROM。
    """
    pm = aliased(ProjectModel)
    dev_table = device_value_col.table
    return (
        select(pm.project_id)
        .where(
            pm.is_active.is_(True),
            pm.match_type == match_type,
            func.lower(pm.match_value) == func.lower(device_value_col),
        )
        .correlate(dev_table)
        .limit(1)
        .scalar_subquery()
    )


def device_project_id_expr(model_col, product_col):
    """SQL 表达式：设备归属 project_id（PRODUCT 规则优先，MODEL 回退）。

    product_col 可为 NULL——此时 PRODUCT 子查询无行，COALESCE 自然落到 MODEL。
    """
    prod_pid = _active_rule(MATCH_PRODUCT, product_col)
    model_pid = _active_rule(MATCH_MODEL, model_col)
    return func.coalesce(prod_pid, model_pid)


def attribution_join_on(device_model_col, device_product_col):
    """ProjectModel 表 join 条件（product 优先、model 回退，含 is_active）。

    与 device_project_id_expr 等价，但保持 join 形态；ON 条件里用 NOT EXISTS
    （独立 alias，避免外层 FROM 自关联）把「存在活跃 PRODUCT 行」的设备从
    MODEL 匹配中排除，保证一台设备恰好命中一行、计数不双算。
    """
    pm_any = aliased(ProjectModel)
    dev_table = device_product_col.table
    product_any = (
        select(pm_any.id)
        .where(
            pm_any.is_active.is_(True),
            pm_any.match_type == MATCH_PRODUCT,
            func.lower(pm_any.match_value) == func.lower(device_product_col),
        )
        .correlate(dev_table)
        .limit(1)
        .exists()
    )
    lower_value = func.lower(ProjectModel.match_value)
    return and_(
        ProjectModel.is_active.is_(True),
        or_(
            and_(ProjectModel.match_type == MATCH_PRODUCT,
                 lower_value == func.lower(device_product_col)),
            and_(
                ProjectModel.match_type == MATCH_MODEL,
                lower_value == func.lower(device_model_col),
                ~product_any,
            ),
        ),
    )


def rule_value_maps(rules) -> tuple[dict, dict]:
    """活跃成员行集合 → (model_map, product_map)，键均为小写。"""
    model_map: dict = {}
    product_map: dict = {}
    for rule in rules:
        key = (rule.match_value or "").lower()
        if rule.match_type == MATCH_PRODUCT:
            product_map[key] = rule.project_id
        else:
            model_map[key] = rule.project_id
    return model_map, product_map


def project_id_from_maps(model_map: dict, product_map: dict,
                         model: Optional[str], product: Optional[str]) -> Optional[int]:
    """dict 版归属解析（批量序列化路径用，避免逐台相关子查询）。"""
    if product:
        pid = product_map.get(product.lower())
        if pid is not None:
            return pid
    if model:
        return model_map.get(model.lower())
    return None


def resolve_project_id(db: Session, model: Optional[str],
                       product: Optional[str] = None) -> Optional[int]:
    """活跃成员行精确匹配 → project_id（派生前置查询）。

    PRODUCT 行命中 product 时优先于 MODEL 行；无命中 → None（未映射）。
    """
    # lower 双侧归一（uq_project_model_active 索引口径）——大小写变体在
    # Python 路径与 SQL 表达式路径行为必须一致
    if product:
        pid = db.execute(
            select(ProjectModel.project_id)
            .where(
                func.lower(ProjectModel.match_value) == func.lower(product),
                ProjectModel.is_active.is_(True),
                ProjectModel.match_type == MATCH_PRODUCT,
            )
        ).scalar_one_or_none()
        if pid is not None:
            return pid
    if not model:
        return None
    return db.execute(
        select(ProjectModel.project_id)
        .where(
            func.lower(ProjectModel.match_value) == func.lower(model),
            ProjectModel.is_active.is_(True),
            ProjectModel.match_type == MATCH_MODEL,
        )
    ).scalar_one_or_none()


def resolve_rules_for_model(db: Session, model: Optional[str]) -> list[ProjectModel]:
    """查询某型号的全部活跃 MODEL 成员行（map/preview、重算用）。"""
    if not model:
        return []
    rows = db.execute(
        select(ProjectModel)
        .where(
            ProjectModel.match_value == model,
            ProjectModel.is_active.is_(True),
            ProjectModel.match_type == MATCH_MODEL,
        )
        .order_by(ProjectModel.id)
    ).scalars().all()
    return list(rows)


def resolve_rules(db: Session, model: Optional[str],
                  product: Optional[str] = None) -> list[ProjectModel]:
    """查询某设备（model+product）命中的全部活跃成员行，product 命中排前。"""
    conds = []
    if model:
        conds.append(and_(ProjectModel.match_type == MATCH_MODEL,
                          ProjectModel.match_value == model))
    if product:
        conds.append(and_(ProjectModel.match_type == MATCH_PRODUCT,
                          ProjectModel.match_value == product))
    if not conds:
        return []
    rows = db.execute(
        select(ProjectModel)
        .where(ProjectModel.is_active.is_(True), or_(*conds))
        .order_by(case((ProjectModel.match_type == MATCH_PRODUCT, 0), else_=1),
                  ProjectModel.id)
    ).scalars().all()
    return list(rows)
