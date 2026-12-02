"""B15 U3（#4296 §4.2）：线性链隔离、失败兜底并行触发与子计划终态日志收齐反例。"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import select

from backend.models.enums import JobStatus, PlanRunChainRole, PlanRunStatus
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun
from backend.services.dedup_scan import (
    resolve_auto_merge_allow_failed,
    should_trigger_dedup,
)
from backend.scheduler.plan_chain_reconciler import reconcile_plan_chains
from backend.services.plan_chain_trigger import (
    reconcile_chain_trigger_sync,
    trigger_fallback_plan_sync,
    trigger_next_plan_sync,
)


def _settle_off(monkeypatch):
    monkeypatch.setattr(
        "backend.services.plan_chain_trigger.get_scheduler_settings",
        lambda: SimpleNamespace(
            chain_trigger_settle_seconds=0,
            chain_trigger_settle_ready_gate_enabled=True,
            chain_reconcile_batch_size=50,
        ),
    )


def _add_step(db, plan_id: int, sample_script) -> None:
    db.add(
        PlanStep(
            plan_id=plan_id,
            stage="init",
            sort_order=0,
            step_key=f"step-{plan_id}",
            script_name=sample_script[0].name,
            script_version=sample_script[0].version,
            timeout_seconds=300,
            enabled=True,
        )
    )


def _extra_online_device(db, sample_host, serial: str = "b15-u3-dev-b") -> Device:
    from backend.models.enums import DeviceStatus

    device = Device(
        serial=serial,
        host_id=sample_host.id,
        status=DeviceStatus.ONLINE.value,
        last_seen=datetime.now(timezone.utc),
        adb_connected=True,
        adb_state="device",
    )
    db.add(device)
    db.flush()
    return device


_SEED_COUNTER = 0


def _seed_partial_parent(
    db,
    sample_device,
    sample_host,
    sample_script,
    *,
    with_next: bool = True,
    with_on_fail: bool = True,
    failed_only_scope: bool = True,
):
    """PARTIAL_SUCCESS 父 Run：一台 COMPLETED + 一台 FAILED。"""
    global _SEED_COUNTER
    _SEED_COUNTER += 1
    suffix = f"{_SEED_COUNTER}"
    next_plan = Plan(name=f"b15-u3-next-{suffix}") if with_next else None
    fail_plan = Plan(name=f"b15-u3-on-fail-{suffix}") if with_on_fail else None
    parent_plan = Plan(
        name=f"b15-u3-parent-{suffix}",
        next_plan_id=None,
        on_fail_plan_id=None,
        fallback_device_scope="failed_only" if failed_only_scope else "all",
        auto_merge_on_fail=False,
    )
    plans = [parent_plan]
    if next_plan is not None:
        plans.append(next_plan)
    if fail_plan is not None:
        plans.append(fail_plan)
    db.add_all(plans)
    db.flush()
    if next_plan is not None:
        parent_plan.next_plan_id = next_plan.id
        _add_step(db, next_plan.id, sample_script)
    if fail_plan is not None:
        parent_plan.on_fail_plan_id = fail_plan.id
        _add_step(db, fail_plan.id, sample_script)

    device_b = _extra_online_device(db, sample_host, serial=f"b15-u3-dev-b-{suffix}")
    snapshot_plan = {
        "id": parent_plan.id,
        "next_plan_id": parent_plan.next_plan_id,
        "on_fail_plan_id": parent_plan.on_fail_plan_id,
        "fallback_device_scope": parent_plan.fallback_device_scope,
        "auto_merge_on_fail": False,
    }
    parent = PlanRun(
        plan_id=parent_plan.id,
        status=PlanRunStatus.PARTIAL_SUCCESS.value,
        plan_snapshot={"plan": snapshot_plan, "steps": []},
        run_type="MANUAL",
        chain_role=PlanRunChainRole.ROOT.value,
        triggered_by="test",
        started_at=datetime.now(timezone.utc),
        ended_at=datetime.now(timezone.utc),
        failed_job_count=1,
        completed_job_count=1,
        total_job_count=2,
        terminal_job_count=2,
        aborted_job_count=0,
    )
    db.add(parent)
    db.flush()
    db.add_all([
        JobInstance(
            plan_run_id=parent.id,
            plan_id=parent_plan.id,
            device_id=sample_device.id,
            host_id=sample_host.id,
            status=JobStatus.COMPLETED.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        ),
        JobInstance(
            plan_run_id=parent.id,
            plan_id=parent_plan.id,
            device_id=device_b.id,
            host_id=sample_host.id,
            status=JobStatus.FAILED.value,
            pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        ),
    ])
    db.commit()
    db.refresh(parent)
    return parent, next_plan, fail_plan, device_b


class TestB15U3ManualAbortDoesNotChain:
    def test_abort_requested_skips_sequence_and_fallback(
        self, db_session, sample_device, sample_host, sample_script, monkeypatch,
    ):
        _settle_off(monkeypatch)
        parent, _, _, _ = _seed_partial_parent(
            db_session, sample_device, sample_host, sample_script,
        )
        parent.status = PlanRunStatus.FAILED.value
        parent.aborted_job_count = 1
        parent.failed_job_count = 0
        parent.run_context = {"abort_requested": {"at": "2026-12-02T00:00:00Z"}}
        db_session.commit()
        db_session.refresh(parent)

        assert trigger_next_plan_sync(parent, db_session) is None
        assert trigger_fallback_plan_sync(parent, db_session) is None
        db_session.expire_all()
        refreshed = db_session.get(PlanRun, parent.id)
        assert refreshed.next_plan_triggered is False
        assert refreshed.fallback_plan_triggered is False
        children = db_session.execute(
            select(PlanRun).where(PlanRun.parent_plan_run_id == parent.id)
        ).scalars().all()
        assert children == []


class TestB15U3PartialSuccessParallelTrigger:
    def test_next_and_on_fail_trigger_independently_and_idempotent(
        self, db_session, sample_device, sample_host, sample_script, monkeypatch,
    ):
        _settle_off(monkeypatch)
        parent, next_plan, fail_plan, device_b = _seed_partial_parent(
            db_session, sample_device, sample_host, sample_script,
        )

        seq = trigger_next_plan_sync(parent, db_session)
        fb = trigger_fallback_plan_sync(parent, db_session)

        assert seq is not None and fail_plan is not None and next_plan is not None
        assert fb is not None
        assert seq.chain_role == PlanRunChainRole.SEQUENCE.value
        assert seq.plan_id == next_plan.id
        assert seq.run_type == "CHAIN"
        assert fb.chain_role == PlanRunChainRole.FALLBACK.value
        assert fb.plan_id == fail_plan.id
        assert fb.target_device_scope == "failed_only"
        assert fb.run_type == "CHAIN"

        # fallback 只带 FAILED 设备
        from backend.models.plan_run import PlanRunTargetDevice

        fb_targets = {
            row.device_id
            for row in db_session.execute(
                select(PlanRunTargetDevice).where(
                    PlanRunTargetDevice.plan_run_id == fb.id
                )
            ).scalars()
        }
        assert fb_targets == {device_b.id}

        db_session.expire_all()
        refreshed = db_session.get(PlanRun, parent.id)
        assert refreshed.next_plan_triggered is True
        assert refreshed.fallback_plan_triggered is True

        # 幂等防重：再次触发返回既有子 Run，不新建
        seq2 = trigger_next_plan_sync(refreshed, db_session)
        fb2 = trigger_fallback_plan_sync(refreshed, db_session)
        assert seq2 is not None and seq2.id == seq.id
        assert fb2 is not None and fb2.id == fb.id
        assert (
            db_session.execute(
                select(PlanRun).where(PlanRun.parent_plan_run_id == parent.id)
            ).scalars().all().__len__()
            == 2
        )

    def test_empty_failed_only_targets_skips_without_empty_run(
        self, db_session, sample_device, sample_host, sample_script, monkeypatch,
    ):
        _settle_off(monkeypatch)
        # 只有 COMPLETED job → failed_only 过滤后为空
        fail_plan = Plan(name="b15-u3-empty-fail")
        parent_plan = Plan(
            name="b15-u3-empty-parent",
            fallback_device_scope="failed_only",
        )
        db_session.add_all([parent_plan, fail_plan])
        db_session.flush()
        parent_plan.on_fail_plan_id = fail_plan.id
        _add_step(db_session, fail_plan.id, sample_script)
        parent = PlanRun(
            plan_id=parent_plan.id,
            status=PlanRunStatus.PARTIAL_SUCCESS.value,
            plan_snapshot={
                "plan": {
                    "id": parent_plan.id,
                    "on_fail_plan_id": fail_plan.id,
                    "fallback_device_scope": "failed_only",
                    "auto_merge_on_fail": False,
                },
                "steps": [],
            },
            run_type="MANUAL",
            chain_role=PlanRunChainRole.ROOT.value,
            triggered_by="test",
            started_at=datetime.now(timezone.utc),
            ended_at=datetime.now(timezone.utc),
            # 计数上宣称有失败，但 job 行全部 COMPLETED → 过滤空集
            failed_job_count=1,
            completed_job_count=1,
            total_job_count=1,
            terminal_job_count=1,
        )
        db_session.add(parent)
        db_session.flush()
        db_session.add(
            JobInstance(
                plan_run_id=parent.id,
                plan_id=parent_plan.id,
                device_id=sample_device.id,
                host_id=sample_host.id,
                status=JobStatus.COMPLETED.value,
                pipeline_def={"lifecycle": {"init": [], "teardown": []}},
            )
        )
        db_session.commit()
        db_session.refresh(parent)

        assert trigger_fallback_plan_sync(parent, db_session) is None
        db_session.expire_all()
        refreshed = db_session.get(PlanRun, parent.id)
        assert refreshed.fallback_plan_triggered is True
        assert refreshed.result_summary["fallback_skipped"]["reason"] == (
            "empty_target_devices"
        )
        assert (
            db_session.execute(
                select(PlanRun).where(PlanRun.parent_plan_run_id == parent.id)
            ).scalars().all()
            == []
        )


class TestB15U3SequenceIsolationFromCatchup:
    def test_catchup_and_manual_attach_do_not_swallow_sequence_reconcile(
        self, db_session, sample_device, sample_host, sample_script, monkeypatch,
    ):
        _settle_off(monkeypatch)
        parent, next_plan, _, _ = _seed_partial_parent(
            db_session,
            sample_device,
            sample_host,
            sample_script,
            with_on_fail=False,
        )
        assert next_plan is not None
        # 同父下已有 catchup / manual_attach（甚至同 plan_id）不得吞 sequence
        now = datetime.now(timezone.utc)
        db_session.add_all([
            PlanRun(
                plan_id=next_plan.id,
                status=PlanRunStatus.SUCCESS.value,
                plan_snapshot={"plan": {"id": next_plan.id}},
                run_type="MANUAL",
                chain_role=PlanRunChainRole.CATCHUP.value,
                parent_plan_run_id=parent.id,
                root_plan_run_id=parent.id,
                chain_index=1,
                triggered_by="test",
                started_at=now,
            ),
            PlanRun(
                plan_id=next_plan.id,
                status=PlanRunStatus.SUCCESS.value,
                plan_snapshot={"plan": {"id": next_plan.id}},
                run_type="SCHEDULE",
                chain_role=PlanRunChainRole.MANUAL_ATTACH.value,
                parent_plan_run_id=parent.id,
                root_plan_run_id=parent.id,
                chain_index=1,
                triggered_by="test",
                started_at=now,
            ),
        ])
        parent.next_plan_triggered = False
        db_session.commit()
        db_session.refresh(parent)

        # L647-L654 口径：existing 只认 sequence
        existing_probe = trigger_next_plan_sync(parent, db_session)
        assert existing_probe is not None
        assert existing_probe.chain_role == PlanRunChainRole.SEQUENCE.value
        assert existing_probe.plan_id == next_plan.id

        # 再建一个仅有 catchup 的父，验证 reconcile 不会误置 flag 后直接返回 catchup
        parent2, next2, _, _ = _seed_partial_parent(
            db_session,
            sample_device,
            sample_host,
            sample_script,
            with_on_fail=False,
        )
        assert next2 is not None
        db_session.add(
            PlanRun(
                plan_id=next2.id,
                status=PlanRunStatus.QUEUED.value,
                plan_snapshot={"plan": {"id": next2.id}},
                run_type="MANUAL",
                chain_role=PlanRunChainRole.CATCHUP.value,
                parent_plan_run_id=parent2.id,
                root_plan_run_id=parent2.id,
                chain_index=1,
                triggered_by="test",
                started_at=datetime.now(timezone.utc),
            )
        )
        parent2.next_plan_triggered = True  # 中断态：flag 真但无 sequence 子
        db_session.commit()

        with patch(
            "backend.services.plan_chain_trigger.trigger_fallback_plan_sync",
            return_value=None,
        ):
            result = reconcile_chain_trigger_sync(parent2.id, db_session)
        assert result is not None
        assert result.chain_role == PlanRunChainRole.SEQUENCE.value
        db_session.expire_all()
        assert db_session.get(PlanRun, parent2.id).next_plan_triggered is True


class TestB15U3ReconcileOnFailBatchFilter:
    def test_success_and_fallback_skipped_do_not_starve_batch(
        self, db_session, sample_device, sample_host, sample_script, monkeypatch,
    ):
        """SUCCESS / fallback_skipped 不得占满 reconcile 批次饿死待补偿链。

        反例：先写入 batch_size 条带 on_fail_plan_id 的 SUCCESS（failed==0）
        与 1 条已 skip 的 PARTIAL（flag=True、无子），再写入待补偿 sequence /
        fallback；修复后 poison 不得进入选中集，待补偿必须仍被选中。
        """
        _settle_off(monkeypatch)
        batch_size = 3
        monkeypatch.setattr(
            "backend.scheduler.plan_chain_reconciler.get_scheduler_settings",
            lambda: SimpleNamespace(chain_reconcile_batch_size=batch_size),
        )

        now = datetime.now(timezone.utc)
        poison_ids: list[int] = []
        for i in range(batch_size):
            fail_plan = Plan(name=f"b15-u3-poison-fail-{i}")
            parent_plan = Plan(name=f"b15-u3-poison-parent-{i}")
            db_session.add_all([parent_plan, fail_plan])
            db_session.flush()
            parent_plan.on_fail_plan_id = fail_plan.id
            poison = PlanRun(
                plan_id=parent_plan.id,
                status=PlanRunStatus.SUCCESS.value,
                plan_snapshot={
                    "plan": {
                        "id": parent_plan.id,
                        "on_fail_plan_id": fail_plan.id,
                        "fallback_device_scope": "failed_only",
                    },
                    "steps": [],
                },
                run_type="MANUAL",
                chain_role=PlanRunChainRole.ROOT.value,
                triggered_by="test",
                started_at=now,
                ended_at=now,
                failed_job_count=0,
                completed_job_count=1,
                total_job_count=1,
                terminal_job_count=1,
                fallback_plan_triggered=False,
            )
            db_session.add(poison)
            db_session.flush()
            poison_ids.append(poison.id)

        # PARTIAL + fallback_skipped：flag 已置、无 fallback 子 —— 旧查询会因
        # ~fallback_child_exists 永久命中。
        skipped_parent, _, _, _ = _seed_partial_parent(
            db_session,
            sample_device,
            sample_host,
            sample_script,
            with_next=False,
            with_on_fail=True,
        )
        skipped_parent.fallback_plan_triggered = True
        skipped_parent.result_summary = {
            "fallback_skipped": {
                "at": now.isoformat(),
                "reason": "empty_target_devices",
                "fallback_device_scope": "failed_only",
            },
        }
        db_session.commit()

        # 待补偿 sequence：next_plan 未触发、无 sequence 子
        seq_parent, next_plan, _, _ = _seed_partial_parent(
            db_session,
            sample_device,
            sample_host,
            sample_script,
            with_next=True,
            with_on_fail=False,
        )
        assert next_plan is not None
        seq_parent.next_plan_triggered = False
        db_session.commit()

        # 待补偿 fallback：有失败、flag 未置、无子
        fb_parent, _, fail_plan, _ = _seed_partial_parent(
            db_session,
            sample_device,
            sample_host,
            sample_script,
            with_next=False,
            with_on_fail=True,
        )
        assert fail_plan is not None
        fb_parent.fallback_plan_triggered = False
        db_session.commit()

        selected: list[int] = []

        def _record(plan_run_id, db):  # noqa: ARG001
            selected.append(plan_run_id)
            return None

        with patch(
            "backend.scheduler.plan_chain_reconciler.reconcile_chain_trigger_sync",
            side_effect=_record,
        ):
            reconcile_plan_chains()

        assert skipped_parent.id not in selected
        assert set(poison_ids).isdisjoint(selected)
        assert seq_parent.id in selected
        assert fb_parent.id in selected


class TestB15U3FailedChildLogRollup:
    def test_should_trigger_dedup_includes_failed(self):
        assert should_trigger_dedup(PlanRunStatus.FAILED.value) is True
        assert should_trigger_dedup(PlanRunStatus.SUCCESS.value) is True
        assert should_trigger_dedup(PlanRunStatus.PARTIAL_SUCCESS.value) is True

    def test_auto_merge_on_fail_allows_non_abort_failed(self):
        run = SimpleNamespace(
            status=PlanRunStatus.FAILED.value,
            aborted_job_count=0,
            run_context={},
            plan_snapshot={"plan": {"auto_merge_on_fail": True}},
        )
        assert resolve_auto_merge_allow_failed(run) is True

    def test_auto_merge_on_fail_blocked_for_manual_abort(self):
        run = SimpleNamespace(
            status=PlanRunStatus.FAILED.value,
            aborted_job_count=1,
            run_context={"abort_requested": True},
            plan_snapshot={"plan": {"auto_merge_on_fail": True}},
        )
        assert resolve_auto_merge_allow_failed(run) is False

    def test_auto_merge_on_fail_false_keeps_skip(self):
        run = SimpleNamespace(
            status=PlanRunStatus.FAILED.value,
            aborted_job_count=0,
            run_context={},
            plan_snapshot={"plan": {"auto_merge_on_fail": False}},
        )
        assert resolve_auto_merge_allow_failed(run) is False

    def test_run_merge_sync_honors_auto_merge_on_fail(self, monkeypatch):
        """saq_tasks.merge_task → run_merge_for_partitions_sync → run_merge_sync
        自动路径读取快照 auto_merge_on_fail（#4296 U3 / saq_tasks:978,996）。"""
        from backend.services import dedup_scan as ds

        run = SimpleNamespace(
            id=42,
            status=PlanRunStatus.FAILED.value,
            aborted_job_count=0,
            run_context={},
            plan_snapshot={"plan": {"auto_merge_on_fail": True}},
            ended_at=None,
        )

        class _FakeDB:
            def get(self, _model, _id):
                return run

            def close(self):
                return None

        monkeypatch.setattr(ds, "SessionLocal", lambda: _FakeDB(), raising=False)
        monkeypatch.setattr(
            "backend.core.database.SessionLocal",
            lambda: _FakeDB(),
        )
        monkeypatch.setattr(ds, "resolve_scan_tool", lambda: None)
        monkeypatch.setattr(ds.metrics, "merge_skip_failed_plan_run_total", SimpleNamespace(inc=lambda: None))
        monkeypatch.setattr(ds.metrics, "merge_skip_tool_not_configured_total", SimpleNamespace(inc=lambda: None))

        # auto_merge_on_fail=True → 不走 skipped_failed，继续到工具解析（未配置 → ""）
        assert ds.run_merge_sync(42, allow_failed=False) == ""

        run.plan_snapshot = {"plan": {"auto_merge_on_fail": False}}
        assert ds.run_merge_sync(42, allow_failed=False) == "skipped_failed"
