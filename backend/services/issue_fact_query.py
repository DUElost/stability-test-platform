"""终态问题台账只读查询服务（B20 W3-U3 / #4447）。

严格只读查询 ``issue_signature`` 与 ``issue_occurrence``（ADR-0056 D1 / ADR-0062 I1）：
- 绝不回填、改写或写入任何事实行；
- 发生次数（``occurrence_count``）与波及设备数（``device_count``）全部实时聚合计算；
- 按签名维度汇总（1 行 = 1 个 ``IssueSignature``），风险等级取作用域内最高风险
  （``S > A > B > UNKNOWN``），使风险分桶计数与分页列表构成精确划分；
- 全链路 O(1) SQL 查询次数（无 N+1），并保留 ``plan_run`` 被清理后的兜底追溯语义。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import String, case, cast, distinct, func, or_
from sqlalchemy.orm import Session

from backend.services.errors import BadRequest, NotFound
from backend.models.issue_fact import IssueOccurrence, IssueSignature
from backend.models.plan_run import PlanRun
from backend.models.project import TestProject
from backend.services.plan_run_tree import topological_plan_run_ids

_RISK_RANK_TO_LABEL = {
    3: "S",
    2: "A",
    1: "B",
    0: "UNKNOWN",
}

_RISK_LABEL_TO_RANK = {
    "S": 3,
    "A": 2,
    "B": 1,
    "UNKNOWN": 0,
}


def list_issue_ledger(
    db: Session,
    *,
    project_key: Optional[str] = None,
    specialty_key: Optional[str] = None,
    build_version: Optional[str] = None,
    platform: Optional[str] = None,
    risk_level: Optional[str] = None,
    root_plan_run_id: Optional[int] = None,
    q: Optional[str] = None,
    skip: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """按作用域聚合查询问题签名台账（严格只读，零写副作用）。"""
    clean_project = (project_key or "").strip() or None
    if clean_project is not None:
        exists = (
            db.query(TestProject.id)
            .filter(TestProject.project_key == clean_project)
            .first()
        )
        if exists is None:
            raise NotFound("project not found")

    target_risk_rank: Optional[int] = None
    if risk_level is not None and risk_level.strip():
        normalized_risk = risk_level.strip().upper()
        if normalized_risk not in _RISK_LABEL_TO_RANK:
            raise BadRequest(
                f"invalid risk_level {risk_level!r}; expected one of S, A, B, UNKNOWN",
            )
        target_risk_rank = _RISK_LABEL_TO_RANK[normalized_risk]

    tree_plan_run_ids: Optional[list[int]] = None
    if root_plan_run_id is not None:
        resolved = topological_plan_run_ids(db, root_plan_run_id)
        tree_plan_run_ids = list(resolved.get("plan_run_ids") or [])

    base_filters: list[Any] = []
    if clean_project is not None:
        base_filters.append(IssueOccurrence.project_key == clean_project)
    if specialty_key is not None and specialty_key.strip():
        base_filters.append(IssueOccurrence.specialty_key == specialty_key.strip())
    if build_version is not None and build_version.strip():
        base_filters.append(IssueOccurrence.build_version == build_version.strip())
    if platform is not None and platform.strip():
        base_filters.append(func.lower(IssueSignature.platform) == platform.strip().lower())
    if tree_plan_run_ids is not None:
        if not tree_plan_run_ids:
            return {
                "items": [],
                "total": 0,
                "skip": skip,
                "limit": limit,
                "total_occurrences": 0,
                "risk_counts": {"s": 0, "a": 0, "b": 0, "unknown": 0},
            }
        base_filters.append(IssueOccurrence.first_seen_plan_run_id.in_(tree_plan_run_ids))
    if q is not None and q.strip():
        pattern = f"%{q.strip()}%"
        base_filters.append(
            or_(
                IssueSignature.signature_raw.ilike(pattern),
                IssueSignature.normalized_key.ilike(pattern),
                IssueSignature.event_type.ilike(pattern),
                IssueOccurrence.build_version.ilike(pattern),
                IssueOccurrence.serial.ilike(pattern),
                cast(IssueSignature.issue_keys, String).ilike(pattern),
            )
        )

    risk_rank_expr = case(
        (func.upper(IssueOccurrence.risk_level) == "S", 3),
        (func.upper(IssueOccurrence.risk_level) == "A", 2),
        (func.upper(IssueOccurrence.risk_level) == "B", 1),
        else_=0,
    )

    grouped_subq = (
        db.query(
            IssueSignature.id.label("signature_id"),
            func.max(risk_rank_expr).label("max_risk_rank"),
            func.count(IssueOccurrence.id).label("occurrence_count"),
            func.count(distinct(IssueOccurrence.serial)).label("device_count"),
            func.min(IssueOccurrence.observed_at).label("first_seen_at"),
            func.max(IssueOccurrence.observed_at).label("last_seen_at"),
        )
        .join(IssueOccurrence, IssueOccurrence.signature_id == IssueSignature.id)
        .filter(*base_filters)
        .group_by(IssueSignature.id)
        .subquery()
    )

    # 1) 风险分桶统计（不含 risk_level 筛选，保证各风险快筛计数完整且互为划分）
    risk_counts = {"s": 0, "a": 0, "b": 0, "unknown": 0}
    rank_rows = (
        db.query(grouped_subq.c.max_risk_rank, func.count(grouped_subq.c.signature_id))
        .group_by(grouped_subq.c.max_risk_rank)
        .all()
    )
    for rank_val, cnt in rank_rows:
        bucket = _RISK_RANK_TO_LABEL.get(int(rank_val or 0), "UNKNOWN").lower()
        risk_counts[bucket] += int(cnt or 0)

    risk_filters: list[Any] = []
    if target_risk_rank is not None:
        risk_filters.append(grouped_subq.c.max_risk_rank == target_risk_rank)

    # 2) 当前筛选下的签名总数与总发生数
    total_sigs, total_occs = (
        db.query(
            func.count(grouped_subq.c.signature_id),
            func.coalesce(func.sum(grouped_subq.c.occurrence_count), 0),
        )
        .filter(*risk_filters)
        .one()
    )
    total = int(total_sigs or 0)
    total_occurrences = int(total_occs or 0)

    if total == 0:
        return {
            "items": [],
            "total": 0,
            "skip": skip,
            "limit": limit,
            "total_occurrences": 0,
            "risk_counts": risk_counts,
        }

    # 3) 当前页签名（按风险严重度 → 发生数 → 最近出现时间 → ID 稳定排序）
    page_rows = (
        db.query(
            grouped_subq.c.signature_id,
            grouped_subq.c.max_risk_rank,
            grouped_subq.c.occurrence_count,
            grouped_subq.c.device_count,
            grouped_subq.c.first_seen_at,
            grouped_subq.c.last_seen_at,
            IssueSignature,
        )
        .join(IssueSignature, IssueSignature.id == grouped_subq.c.signature_id)
        .filter(*risk_filters)
        .order_by(
            grouped_subq.c.max_risk_rank.desc(),
            grouped_subq.c.occurrence_count.desc(),
            grouped_subq.c.last_seen_at.desc(),
            grouped_subq.c.signature_id.desc(),
        )
        .offset(skip)
        .limit(limit)
        .all()
    )

    page_sig_ids = [int(row.signature_id) for row in page_rows]

    # 4) 一次性拉取当前页签名的作用域内发生维度（project / specialty / build / 首见 PlanRun）
    occ_meta_rows = (
        db.query(
            IssueOccurrence.signature_id,
            IssueOccurrence.id,
            IssueOccurrence.project_key,
            IssueOccurrence.specialty_key,
            IssueOccurrence.build_version,
            IssueOccurrence.first_seen_plan_run_id,
            IssueOccurrence.observed_at,
        )
        .join(IssueSignature, IssueOccurrence.signature_id == IssueSignature.id)
        .filter(*base_filters, IssueOccurrence.signature_id.in_(page_sig_ids))
        .all()
    )

    projects_by_sig: dict[int, set[str]] = {sid: set() for sid in page_sig_ids}
    specialties_by_sig: dict[int, set[str]] = {sid: set() for sid in page_sig_ids}
    builds_by_sig: dict[int, set[str]] = {sid: set() for sid in page_sig_ids}
    earliest_run_by_sig: dict[int, tuple[datetime, int, int]] = {}

    for sig_id, occ_id, p_key, s_key, b_ver, run_id, obs_at in occ_meta_rows:
        sid = int(sig_id)
        if p_key:
            projects_by_sig[sid].add(str(p_key))
        if s_key:
            specialties_by_sig[sid].add(str(s_key))
        if b_ver:
            builds_by_sig[sid].add(str(b_ver))
        if run_id is not None and obs_at is not None:
            candidate = (obs_at, int(occ_id), int(run_id))
            prev = earliest_run_by_sig.get(sid)
            if prev is None or (candidate[0], candidate[1]) < (prev[0], prev[1]):
                earliest_run_by_sig[sid] = candidate

    # 5) 批量映射首见 PlanRun → 根任务 ID（运行行已被清理时兜底回显原 first_seen_plan_run_id）
    distinct_run_ids = {triple[2] for triple in earliest_run_by_sig.values()}
    root_by_run_id: dict[int, int] = {}
    if distinct_run_ids:
        for rid, root_rid in (
            db.query(PlanRun.id, PlanRun.root_plan_run_id)
            .filter(PlanRun.id.in_(distinct_run_ids))
            .all()
        ):
            root_by_run_id[int(rid)] = int(root_rid) if root_rid is not None else int(rid)

    items: list[dict[str, Any]] = []
    for row in page_rows:
        sig: IssueSignature = row.IssueSignature
        sid = int(row.signature_id)
        first_run_tuple = earliest_run_by_sig.get(sid)
        first_run_id = first_run_tuple[2] if first_run_tuple is not None else None
        first_root_id = (
            root_by_run_id.get(first_run_id, first_run_id)
            if first_run_id is not None
            else None
        )
        raw_issue_keys = sig.issue_keys if isinstance(sig.issue_keys, list) else []
        items.append(
            {
                "signature_id": sid,
                "platform": str(sig.platform or ""),
                "event_type": str(sig.event_type or ""),
                "normalized_key": str(sig.normalized_key or ""),
                "signature_raw": str(sig.signature_raw or ""),
                "risk_level": _RISK_RANK_TO_LABEL.get(int(row.max_risk_rank or 0), "UNKNOWN"),
                "occurrence_count": int(row.occurrence_count or 0),
                "device_count": int(row.device_count or 0),
                "project_keys": sorted(projects_by_sig[sid]),
                "specialty_keys": sorted(specialties_by_sig[sid]),
                "build_versions": sorted(builds_by_sig[sid]),
                "issue_keys": [str(k) for k in raw_issue_keys if k],
                "first_seen_plan_run_id": first_run_id,
                "first_seen_root_plan_run_id": first_root_id,
                "first_seen_at": row.first_seen_at or sig.first_seen_at,
                "last_seen_at": row.last_seen_at or sig.last_seen_at,
            }
        )

    return {
        "items": items,
        "total": total,
        "skip": skip,
        "limit": limit,
        "total_occurrences": total_occurrences,
        "risk_counts": risk_counts,
    }
