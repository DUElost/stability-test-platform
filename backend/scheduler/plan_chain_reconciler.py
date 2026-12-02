"""Durable compensation for interrupted PlanRun chain triggers."""

from __future__ import annotations

import logging

from sqlalchemy import or_, select
from sqlalchemy.orm import aliased

from backend.core.database import SessionLocal
from backend.models.enums import PlanRunChainRole
from backend.models.plan_run import PlanRun
from backend.services.plan_chain_trigger import (
    TRIGGERABLE_TERMINAL_STATUSES,
    reconcile_chain_trigger_sync,
)


from backend.core.settings.scheduler import get_scheduler_settings

logger = logging.getLogger(__name__)


def reconcile_plan_chains() -> int:
    """Repair eligible terminal parents whose child trigger was interrupted.

    ADR-0070 D2：线性子查询收窄至 ``chain_role=sequence``；同时覆盖
    ``on_fail_plan_id`` / ``fallback_plan_triggered`` 中断态。
    """
    repaired = 0
    with SessionLocal() as db:
        sequence_child = aliased(PlanRun)
        sequence_child_exists = (
            select(sequence_child.id)
            .where(sequence_child.parent_plan_run_id == PlanRun.id)
            .where(sequence_child.chain_role == PlanRunChainRole.SEQUENCE.value)
            .exists()
        )
        fallback_child = aliased(PlanRun)
        fallback_child_exists = (
            select(fallback_child.id)
            .where(fallback_child.parent_plan_run_id == PlanRun.id)
            .where(fallback_child.chain_role == PlanRunChainRole.FALLBACK.value)
            .exists()
        )
        parent_ids = list(
            db.execute(
                select(PlanRun.id)
                .where(PlanRun.status.in_(TRIGGERABLE_TERMINAL_STATUSES))
                .where(
                    or_(
                        (
                            PlanRun.plan_snapshot["plan"]["next_plan_id"]
                            .as_integer()
                            .is_not(None)
                        )
                        & or_(
                            PlanRun.next_plan_triggered.is_(False),
                            ~sequence_child_exists,
                        ),
                        (
                            PlanRun.plan_snapshot["plan"]["on_fail_plan_id"]
                            .as_integer()
                            .is_not(None)
                        )
                        & or_(
                            PlanRun.fallback_plan_triggered.is_(False),
                            ~fallback_child_exists,
                        ),
                    )
                )
                .order_by(PlanRun.id)
                .limit(get_scheduler_settings().chain_reconcile_batch_size)
            ).scalars()
        )
        for parent_id in parent_ids:
            try:
                child = reconcile_chain_trigger_sync(parent_id, db)
                if child is not None:
                    repaired += 1
            except Exception:
                db.rollback()
                logger.exception(
                    "plan_chain_reconcile_failed parent_plan_run=%d",
                    parent_id,
                )
    if repaired:
        logger.info("plan_chain_reconciled count=%d", repaired)
    return repaired
