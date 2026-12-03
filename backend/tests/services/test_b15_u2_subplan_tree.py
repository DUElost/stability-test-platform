"""B15 U2 反例：子计划派生 / attach-detach / 物理锚点（#4296 §4.2 U2）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest

from backend.agent.contracts.evidence_layout import (
    EvidenceLayoutError,
    evidence_rel_path,
    parse_evidence_rel_path,
)
from backend.models.audit import AuditLog
from backend.models.enums import PlanRunChainRole, PlanRunStatus
from backend.models.issue_fact import EvidencePublication
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services import evidence_publication as ep
from backend.services import issue_fact_store as facts
from backend.services.errors import BadRequest, Conflict
from backend.services.plan_run_tree import (
    attach_child_plan_run,
    build_plan_run_tree,
    create_child_plan_run,
    detach_child_plan_run,
    physical_anchor_for_run,
    resolve_effective_timeout,
    topological_plan_run_ids,
)


def _plan(db, name: str = "b15-u2-plan", *, timeout_seconds: int | None = 3600) -> Plan:
    plan = Plan(name=name, timeout_seconds=timeout_seconds)
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def _run(
    db,
    *,
    plan_id: int,
    run_type: str = "MANUAL",
    status: str = PlanRunStatus.RUNNING.value,
    parent_plan_run_id: int | None = None,
    root_plan_run_id: int | None = None,
    chain_role: str = PlanRunChainRole.ROOT.value,
    started_at: datetime | None = None,
    timeout_seconds: int = 3600,
) -> PlanRun:
    now = started_at or datetime.now(timezone.utc)
    pr = PlanRun(
        plan_id=plan_id,
        run_type=run_type,
        status=status,
        plan_snapshot={"plan": {"id": plan_id, "timeout_seconds": timeout_seconds}},
        parent_plan_run_id=parent_plan_run_id,
        root_plan_run_id=root_plan_run_id,
        chain_role=chain_role,
        started_at=now,
    )
    db.add(pr)
    db.commit()
    db.refresh(pr)
    return pr


class TestDeriveTimeoutAndNoInPlaceJobs:
    def test_explicit_timeout_le_zero_rejected(self, db_session):
        plan = _plan(db_session)
        root = _run(db_session, plan_id=plan.id)
        with pytest.raises(BadRequest, match="timeout_seconds must be > 0"):
            resolve_effective_timeout(
                db_session,
                root=root,
                timeout_seconds=0,
                use_root_remaining_timeout=False,
            )
        with pytest.raises(BadRequest, match="timeout_seconds must be > 0"):
            resolve_effective_timeout(
                db_session,
                root=root,
                timeout_seconds=-5,
                use_root_remaining_timeout=False,
            )

    def test_remaining_window_le_zero_rejected(self, db_session):
        plan = _plan(db_session, timeout_seconds=60)
        started = datetime.now(timezone.utc) - timedelta(hours=2)
        root = _run(
            db_session,
            plan_id=plan.id,
            started_at=started,
            timeout_seconds=60,
        )
        with pytest.raises(BadRequest, match="remaining timeout_seconds <= 0"):
            resolve_effective_timeout(
                db_session,
                root=root,
                timeout_seconds=None,
                use_root_remaining_timeout=True,
            )

    def test_derive_does_not_insert_jobs_into_parent(self, db_session, sample_device):
        plan = _plan(db_session)
        parent = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.RUNNING.value,
        )
        # 父上已有一个 Job，派生后计数不得变化
        job = JobInstance(
            plan_run_id=parent.id,
            plan_id=plan.id,
            device_id=sample_device.id,
            status="RUNNING",
            pipeline_def={"lifecycle": {}},
        )
        db_session.add(job)
        db_session.commit()
        before = db_session.query(JobInstance).filter_by(plan_run_id=parent.id).count()

        fake_child = PlanRun(
            plan_id=plan.id,
            run_type="MANUAL",
            status=PlanRunStatus.QUEUED.value,
            plan_snapshot={"plan": {"id": plan.id, "timeout_seconds": 120}},
            parent_plan_run_id=parent.id,
            root_plan_run_id=parent.id,
            chain_role=PlanRunChainRole.ROOT.value,
            started_at=datetime.now(timezone.utc),
        )
        db_session.add(fake_child)
        db_session.flush()

        def _fake_prepare(**kwargs):
            assert kwargs["run_type"] == "MANUAL"
            assert kwargs["parent_plan_run_id"] == parent.id
            return fake_child

        with patch(
            "backend.services.plan_run_tree.prepare_plan_run",
            side_effect=_fake_prepare,
        ):
            child = create_child_plan_run(
                db_session,
                parent.id,
                chain_role="catchup",
                device_ids=[99],
                timeout_seconds=120,
                triggered_by="tester",
            )

        after = db_session.query(JobInstance).filter_by(plan_run_id=parent.id).count()
        assert after == before == 1
        assert child.id != parent.id
        assert child.chain_role == "catchup"
        assert child.run_type == "MANUAL"
        assert child.parent_plan_run_id == parent.id
        assert child.root_plan_run_id == parent.id
        # 新 Job 不得挂到父 Run
        assert (
            db_session.query(JobInstance).filter_by(plan_run_id=child.id).count() == 0
        )


class TestAttachDetach:
    def test_attach_rejects_non_orphan_and_with_descendants(self, db_session):
        plan = _plan(db_session, "b15-u2-attach")
        root = _run(db_session, plan_id=plan.id, status=PlanRunStatus.SUCCESS.value)
        child = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.SUCCESS.value,
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="sequence",
            run_type="CHAIN",
        )
        orphan_with_kid = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.FAILED.value,
            run_type="SCHEDULE",
        )
        _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.SUCCESS.value,
            parent_plan_run_id=orphan_with_kid.id,
            root_plan_run_id=orphan_with_kid.id,
            chain_role="catchup",
        )

        with pytest.raises(Conflict, match="already has parent"):
            attach_child_plan_run(db_session, root.id, child_plan_run_id=child.id)

        with pytest.raises(Conflict, match="descendants"):
            attach_child_plan_run(
                db_session, root.id, child_plan_run_id=orphan_with_kid.id,
            )

    def test_attach_preserves_run_type_and_detach_is_reversible(self, db_session):
        plan = _plan(db_session, "b15-u2-attach-ok")
        root = _run(db_session, plan_id=plan.id, status=PlanRunStatus.SUCCESS.value)
        orphan = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.FAILED.value,
            run_type="SCHEDULE",
        )
        assert orphan.root_plan_run_id in (None, orphan.id)

        attached = attach_child_plan_run(
            db_session,
            root.id,
            child_plan_run_id=orphan.id,
            actor_username="admin",
        )
        assert attached.chain_role == "manual_attach"
        assert attached.parent_plan_run_id == root.id
        assert attached.root_plan_run_id == root.id
        assert attached.run_type == "SCHEDULE"

        audits = (
            db_session.query(AuditLog)
            .filter(
                AuditLog.resource_type == "plan_run",
                AuditLog.resource_id == str(orphan.id),
            )
            .all()
        )
        assert any(
            (a.details or {}).get("op") == "attach_child" for a in audits
        )

        detached = detach_child_plan_run(
            db_session, orphan.id, actor_username="admin",
        )
        assert detached.parent_plan_run_id is None
        assert detached.root_plan_run_id == detached.id
        assert detached.chain_role == "root"
        assert detached.run_type == "SCHEDULE"

        audits2 = (
            db_session.query(AuditLog)
            .filter(
                AuditLog.resource_type == "plan_run",
                AuditLog.resource_id == str(orphan.id),
            )
            .all()
        )
        assert any(
            (a.details or {}).get("op") == "detach_child" for a in audits2
        )


class TestEvidencePhysicalAnchor:
    def test_publication_anchor_survives_attach_and_parse(self, db_session):
        plan = _plan(db_session, "b15-u2-anchor")
        parent = _run(
            db_session, plan_id=plan.id, status=PlanRunStatus.SUCCESS.value,
        )
        orphan = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.FAILED.value,
            run_type="MANUAL",
        )
        # 发布期冻结物理锚点 = 孤立 Run 自身
        folder = "MLD-NX3-P535AA-HONOR-NX3-16-1031V78_1031_MonkeyAEEinfo"
        event_dir = "2026_1031_120000_123_db.74.ANR"
        rel = evidence_rel_path(
            root_plan_run_id=orphan.id,
            collection_folder=folder,
            serial="SN-U2",
            event_dir=event_dir,
        )
        pub = EvidencePublication(
            plan_run_id=orphan.id,
            platform="mtk",
            dle_id=uuid4(),
            root_plan_run_id=orphan.id,
            source_kind=facts.PUBLICATION_SOURCE_LOCAL,
            source_path="/tmp/x",
            collection_folder=folder,
            naming_rule_version="v1",
            destination_rel_path=rel,
            state=facts.PUBLICATION_STATE_VERIFIED,
        )
        db_session.add(pub)
        db_session.commit()

        attach_child_plan_run(
            db_session, parent.id, child_plan_run_id=orphan.id,
        )
        db_session.refresh(orphan)
        assert orphan.root_plan_run_id == parent.id

        db_session.refresh(pub)
        # 台账行不得被改写
        assert pub.root_plan_run_id == orphan.id
        assert physical_anchor_for_run(db_session, orphan) == orphan.id

        # 二次解析仍以冻结锚点通过
        parsed = parse_evidence_rel_path(
            pub.destination_rel_path, root_plan_run_id=pub.root_plan_run_id,
        )
        assert parsed[1].startswith(f"{orphan.id}_")

        # 若误用逻辑根（attach 后的 parent.id）则应拒
        with pytest.raises(EvidenceLayoutError):
            parse_evidence_rel_path(
                pub.destination_rel_path, root_plan_run_id=parent.id,
            )

        # ensure_partition_publications 回落锚点优先冻结值
        assert ep._root_run_id(db_session, orphan.id) == orphan.id


class TestTreeReadApis:
    def test_tree_and_topological_order(self, db_session):
        plan = _plan(db_session, "b15-u2-tree")
        root = _run(db_session, plan_id=plan.id, status=PlanRunStatus.SUCCESS.value)
        seq = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.SUCCESS.value,
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="sequence",
            run_type="CHAIN",
        )
        catchup = _run(
            db_session,
            plan_id=plan.id,
            status=PlanRunStatus.FAILED.value,
            parent_plan_run_id=root.id,
            root_plan_run_id=root.id,
            chain_role="catchup",
            run_type="MANUAL",
        )

        tree = build_plan_run_tree(db_session, catchup.id)
        assert tree["root_plan_run_id"] == root.id
        roles = {n["plan_run_id"]: n["chain_role"] for n in tree["nodes"]}
        assert roles[root.id] == "root"
        assert roles[seq.id] == "sequence"
        assert roles[catchup.id] == "catchup"

        resolved = topological_plan_run_ids(db_session, seq.id)
        assert resolved["plan_run_ids"][0] == root.id
        assert set(resolved["plan_run_ids"]) == {root.id, seq.id, catchup.id}
        assert all(
            item["physical_root_plan_run_id"] for item in resolved["items"]
        )
