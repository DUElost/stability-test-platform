"""项目/Fleet 读侧聚合（#1520 垂直切片第三刀：projects.py 去 0-service）。

覆盖：项目汇总聚合（设备数/在途 run/平台派生/成员型号）、inventory 型号级聚合与
摘要。路由退化为「解析 → 调服务 → 序列化」；本模块**只读**，不写任何状态。

口径（ADR-0029 v2.7 D10 派生）：设备归属 = 先按 `device.product` 命中活跃
PRODUCT 成员行，miss 再按 `device.model` 命中活跃 MODEL 成员行；设备数与平台
按该归属表达式派生（同一台设备只计一个项目）；SEED 成员不算映射（与设备页
`?unassigned=true` 同口径）。
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import exists, func, literal, or_, select
from sqlalchemy.orm import Session

from backend.api.schemas.project import InventoryModelOut, InventorySummaryOut
from backend.models.host import Device
from backend.models.plan_run import PlanRun
from backend.models.project import TestProject
from backend.models.project_model import ProjectModel
from backend.services.project_attribution import MATCH_MODEL, MATCH_PRODUCT, attribution_join_on, device_project_id_expr
from backend.services.project_mapping import blank_to_none
from backend.services.project_registry import USER_SOURCE

#: 在途 run（与调度容量口径一致）：计入「运行中 run 数」的状态集
_ACTIVE_RUN_STATUSES = ("RUNNING", "QUEUED", "PRECHECK")


def platforms_map(db: Session, project_ids: list[int]) -> dict[int, list[str]]:
    """ADR-0029 P1-B：项目平台从设备派生（distinct(device.platform)）。

    事实层在 device；UNKNOWN（探测失败哨兵）不展示。列表场景一次聚合，
    避免逐项目 N+1。
    """
    if not project_ids:
        return {}
    # v2.7 D10：平台按归属表达式派生（PRODUCT 优先、MODEL 回退）
    rows = db.execute(
        select(ProjectModel.project_id, Device.platform)
        .join(Device, attribution_join_on(Device.model, Device.product))
        .where(
            ProjectModel.project_id.in_(project_ids),
            Device.platform.is_not(None),
        )
        .distinct()
    ).all()
    buckets: dict[int, set[str]] = {}
    for pid, platform in rows:
        if platform and platform != "UNKNOWN":
            buckets.setdefault(pid, set()).add(platform)
    return {pid: sorted(values) for pid, values in buckets.items()}


def summary_rows_for(db: Session, pids: list[int]) -> dict[int, tuple[int, int]]:
    """项目设备数 + 在途 run 数聚合（#644 P2：单项目路径不再跑全表）。"""
    if not pids:
        return {}
    # v2.7 D10：设备数按归属表达式派生（PRODUCT 优先、MODEL 回退；
    # attribution_join_on 保证一台设备只命中一行，计数无双算）
    device_counts = dict(
        db.query(ProjectModel.project_id, func.count(Device.id))
        .join(Device, attribution_join_on(Device.model, Device.product))
        .filter(
            ProjectModel.project_id.in_(pids),
        )
        .group_by(ProjectModel.project_id)
        .all()
    )
    run_counts = dict(
        db.query(PlanRun.project_id, func.count(PlanRun.id))
        .filter(PlanRun.project_id.in_(pids), PlanRun.status.in_(_ACTIVE_RUN_STATUSES))
        .group_by(PlanRun.project_id)
        .all()
    )
    return {
        pid: (device_counts.get(pid, 0), run_counts.get(pid, 0))
        for pid in pids
    }


def summary_rows(db: Session) -> dict[int, tuple[int, int]]:
    """全量项目聚合（列表页用）；单项目详情走 summary_rows_for 的过滤版。"""
    pids = [pid for (pid,) in db.query(TestProject.id).all()]
    return summary_rows_for(db, pids)


def rule_values_for_project(db: Session, project_id: int,
                            match_type: str = MATCH_MODEL) -> list[str]:
    """项目活跃成员行（按类型）→ match_models / match_products 列表。

    唯一读侧派生来源（ProjectModel 活跃行）。ADR-0029 v2.7：默认 MODEL，
    传 PRODUCT 取运营商变体规则。
    """
    rows = db.execute(
        select(ProjectModel.match_value)
        .where(
            ProjectModel.project_id == project_id,
            ProjectModel.match_type == match_type,
            ProjectModel.is_active.is_(True),
        )
        .order_by(ProjectModel.match_value)
    ).scalars().all()
    return list(rows)


def rule_key_maps(db: Session) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """活跃 USER 成员行全量：(model_map, product_map)，键小写归一。

    v2.7 派生读预取；与 aggregate_inventory 的 product 优先口径配对。
    """
    model_map: dict[str, set[str]] = {}
    product_map: dict[str, set[str]] = {}
    rows = db.execute(
        select(ProjectModel.match_value, ProjectModel.match_type,
               TestProject.project_key)
        .join(TestProject, TestProject.id == ProjectModel.project_id)
        .where(
            ProjectModel.is_active.is_(True),
            TestProject.source == USER_SOURCE,
        )
    ).all()
    for raw, match_type, key in rows:
        value = blank_to_none(raw)
        if value is None:
            continue
        target = product_map if match_type == MATCH_PRODUCT else model_map
        target.setdefault(value.lower(), set()).add(key)
    return model_map, product_map


def aggregate_inventory(
    rows: list[tuple],
    *,
    model_map: Optional[dict[str, set[str]]] = None,
    product_map: Optional[dict[str, set[str]]] = None,
    model_to_projects: Optional[dict[Optional[str], set[str]]] = None,
) -> list[InventoryModelOut]:
    """型号级聚合（ADR-0029 v2.7 D10 派生）。

    归属逐设备按「PRODUCT 优先、MODEL 回退」解析后按型号桶聚合：
    同型号被 PRODUCT 规则拆分时 mapped_project_keys 为并集、
    unassigned_device_count 为真实未归属台数（不再全 0 / 全 count）。
    rows 元素支持 (model, platform) 或 (model, platform, product)。
    model_to_projects 为旧口径兼容参数（仅 MODEL 维，键为原样值）。
    """
    model_map = dict(model_map or {})
    product_map = dict(product_map or {})
    if model_to_projects:
        for value, keys in model_to_projects.items():
            if value is not None:
                model_map.setdefault(value.lower(), set()).update(keys)
    buckets: dict[Optional[str], dict] = {}
    for row in rows:
        raw_model, raw_platform = row[0], row[1]
        raw_product = row[2] if len(row) > 2 else None
        model = blank_to_none(raw_model)
        product = blank_to_none(raw_product)
        bucket = buckets.get(model)
        if bucket is None:
            bucket = {"device_count": 0, "platforms": set(), "keys": set(),
                      "unassigned": 0}
            buckets[model] = bucket
        bucket["device_count"] += 1
        platform = blank_to_none(raw_platform)
        if platform:
            bucket["platforms"].add(platform)
        keys: set[str] = set()
        if product:
            keys = product_map.get(product.lower(), set())
        if not keys and model:
            keys = model_map.get(model.lower(), set())
        if keys:
            bucket["keys"] |= keys
        else:
            bucket["unassigned"] += 1
    items = [
        InventoryModelOut(
            model=model,
            device_count=bucket["device_count"],
            platforms=sorted(bucket["platforms"]),
            mapped_project_keys=sorted(bucket["keys"]),
            unassigned_device_count=bucket["unassigned"],
        )
        for model, bucket in buckets.items()
    ]
    items.sort(key=lambda item: (-item.device_count, item.model or ""))
    return items


def load_inventory(db: Session) -> list[InventoryModelOut]:
    rows = (
        db.query(Device.model, Device.platform, Device.product).all()
    )
    model_map, product_map = rule_key_maps(db)
    return aggregate_inventory(
        list(rows), model_map=model_map, product_map=product_map,
    )


def inventory_summary(db: Session, items: list[InventoryModelOut]) -> InventorySummaryOut:
    total = sum(item.device_count for item in items)
    user_mapped = sum(item.device_count - item.unassigned_device_count for item in items)
    unmapped_models = [
        item.model for item in items if not item.mapped_project_keys
    ]
    # ADR-0029 v2.5：严格未映射口径——型号无 **USER** 成员行的设备数
    # （SEED 成员不算映射，与 model_to_projects 同口径；设备页
    # ?unassigned=true 一致；型号级归属函数，无逐设备例外）。
    user_pid = device_project_id_expr(Device.model, Device.product)
    mapped_exists = exists(
        select(literal(1))
        .select_from(TestProject)
        .where(
            TestProject.id == user_pid,
            TestProject.source == USER_SOURCE,
        )
    )
    unassigned_devices = db.query(func.count(Device.id)).filter(
        or_(Device.model.is_(None), ~mapped_exists)
    ).scalar() or 0
    return InventorySummaryOut(
        total_devices=total,
        user_mapped_devices=user_mapped,
        distinct_models=len(items),
        unmapped_models=unmapped_models,
        unassigned_devices=unassigned_devices,
    )
