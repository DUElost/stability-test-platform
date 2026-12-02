"""B12 U10 / #4206 C14–C15：跨单元契约修补（真实引擎 + 隔离 PG16，禁 mock 假绿）。"""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from backend.agent.contracts.capabilities import (
    ATOMIC_COMMIT,
    FINISHING_GUARD_V2,
    FORCE_ABORT,
)
from backend.agent.critical_section import CriticalSectionGate
from backend.agent.pipeline_engine import (
    ENV_CRITICAL_SECTION_STEP_KEY,
    PipelineEngine,
    StepResult,
)
from backend.agent.tests.test_b12_u5_critical_section_4206 import _FakeHttp, _engine
from backend.core.database import AsyncSessionLocal, SessionLocal, async_engine
from backend.models.audit import AuditLog
from backend.models.device_lease import DeviceLease
from backend.models.device_return_debt import DeviceReturnDebt
from backend.models.enums import JobStatus, LeaseStatus, LeaseType
from backend.models.finishing_guard_admission import FinishingGuardAdmission
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.agent_completion import (
    _RunCompleteIn,
    _atomic_group_evidence_verified,
    complete_agent_job,
)
from backend.services.finishing_guard import (
    FinishingGuardError,
    PreRegisterIn,
    pre_register_atomic_commit_sync,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
IS_PG = TEST_DATABASE_URL.startswith("postgresql")
requires_pg = pytest.mark.skipif(not IS_PG, reason="U10 C15 requires PostgreSQL")


def _fresh_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_admission_row(db) -> None:
    row = db.get(FinishingGuardAdmission, 1)
    if row is None:
        db.add(FinishingGuardAdmission(id=1, admission_open=True))
    else:
        row.admission_open = True
    db.flush()


def _seed_running_atomic_job(db) -> tuple[JobInstance, PlanRun, Host, Device]:
    _ensure_admission_row(db)
    now = _fresh_now()
    suffix = uuid4().hex[:8]
    host = Host(
        id=f"u10-{suffix}",
        hostname=f"u10-{suffix}",
        status="ONLINE",
        last_heartbeat=now,
        created_at=now,
        boot_id=f"boot-{suffix}",
        last_agent_instance_id=f"u10-{suffix}",
        agent_capabilities=[FINISHING_GUARD_V2, ATOMIC_COMMIT, FORCE_ABORT],
    )
    device = Device(
        serial=f"U10-{suffix}",
        host_id=host.id,
        status="ONLINE",
        tags=[],
        created_at=now,
        last_seen=now,
        lease_generation=1,
    )
    plan = Plan(name=f"u10-{suffix}", description="u10", created_by="test")
    db.add_all([host, device, plan])
    db.flush()
    run = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={
            "name": plan.name,
            "plan_id": plan.id,
            "steps": [
                {
                    "stage": "init",
                    "step_key": "flash",
                    "script_name": "flash_firmware",
                    "timeout_seconds": 1800,
                    "atomic_group": "flash_atomic",
                    "enabled": True,
                    "sort_order": 0,
                },
                {
                    "stage": "init",
                    "step_key": "oobe_skip",
                    "script_name": "oobe_skip",
                    "timeout_seconds": 300,
                    "atomic_group": "flash_atomic",
                    "enabled": True,
                    "sort_order": 1,
                },
            ],
        },
        run_type="MANUAL",
        triggered_by="test",
        started_at=now,
        total_job_count=1,
    )
    db.add(run)
    db.flush()
    job = JobInstance(
        plan_run_id=run.id,
        plan_id=plan.id,
        device_id=device.id,
        host_id=host.id,
        status=JobStatus.RUNNING.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        negotiated_capabilities={
            FINISHING_GUARD_V2: True,
            ATOMIC_COMMIT: True,
            FORCE_ABORT: True,
        },
        started_at=now,
    )
    db.add(job)
    db.flush()
    lease = DeviceLease(
        device_id=device.id,
        job_id=job.id,
        host_id=host.id,
        lease_type=LeaseType.JOB.value,
        status=LeaseStatus.ACTIVE.value,
        fencing_token=f"{device.id}:1",
        lease_generation=1,
        agent_instance_id=host.id,
        acquired_at=now,
        renewed_at=now,
        expires_at=now + timedelta(hours=1),
    )
    db.add(lease)
    db.commit()
    for row in (host, device, job, run, lease):
        db.refresh(row)
    return job, run, host, device


def _run_complete_job(job_id: int, payload: _RunCompleteIn) -> dict:
    async def _run():
        await async_engine.dispose()
        with patch(
            "backend.services.agent_completion.broadcast_run_job_update",
            new=AsyncMock(),
        ), patch(
            "backend.core.task_queue.get_queue",
        ) as get_queue:
            get_queue.return_value.enqueue = AsyncMock()
            async with AsyncSessionLocal() as db:
                await db.execute(text("SET LOCAL deadlock_timeout = '200ms'"))
                await db.execute(text("SET LOCAL lock_timeout = '5s'"))
                return await complete_agent_job(db, job_id, payload)

    return asyncio.run(_run())


# ── C14：atomic_drain 组内豁免 ───────────────────────────────────────────────


class TestC14AtomicDrainInGroupExemption:
    def test_mixed_plan_ordinary_abort_runs_oobe_skip_and_sets_atomic_completed(self):
        """Non-mock engine: ordinary abort mid-flash must still run oobe_skip."""
        from backend.agent.operation_scheduler import OperationScheduler

        engine = _engine()
        engine._scheduler = OperationScheduler()
        gate = engine._critical_section
        gate.granted = True
        gate.request_id = "r-u10-c14"
        calls: list[tuple[str, str]] = []

        def _fake_run_script_action(ctx, step):
            action = str(step.get("action") or "")
            script_name = action.split(":", 1)[-1] if action.startswith("script:") else action
            step_key = str(step.get("step_id") or step.get("step_key") or script_name)
            phase = "teardown" if script_name == "powercycle_disarm" else "init"
            calls.append((phase, step_key))
            if step_key == "flash":
                engine.cancel(force=False)
                gate.abort_requested = True
                gate.hardware_exited = True
            return StepResult(success=True, metadata={})

        engine._run_script_action = _fake_run_script_action
        engine._check_init_returns = lambda: StepResult(success=True)
        engine._arrive_phase_barrier = lambda *a, **k: None
        engine._footprint_families.add("power-cycle")

        pipeline = {
            "lifecycle": {
                "timeout_seconds": 30,
                "init": [
                    {
                        "step_id": "flash",
                        "action": "script:flash_firmware_unisoc_bsl",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "version": "1.0.11",
                    },
                    {
                        "step_id": "oobe_skip",
                        "action": "script:oobe_skip",
                        "atomic_group": "flash_delivery",
                        "timeout_seconds": 5,
                        "version": "1.1.4",
                    },
                ],
                "patrol": {
                    "interval_seconds": 1,
                    "steps": [
                        {"step_id": "patrol", "action": "script:noop_probe", "timeout_seconds": 1},
                    ],
                },
                "teardown": [
                    {
                        "step_id": "disarm",
                        "action": "script:powercycle_disarm",
                        "timeout_seconds": 5,
                        "params": {"role": "teardown_disarm"},
                    },
                ],
            }
        }

        result = engine.execute(pipeline)
        assert calls == [("init", "flash"), ("init", "oobe_skip"), ("teardown", "disarm")]
        assert gate.atomic_group_completed is True
        assert gate.completed_during_abort_drain is True
        assert result.success is False
        assert gate.terminal_fields().get("atomic_group_completed") is True

    def _engine_with_granted_gate(self, **engine_kwargs):
        """Granted critical-section gate ready for direct ``_execute_step`` probes."""
        from backend.agent.operation_scheduler import OperationScheduler

        engine = _engine(**engine_kwargs)
        engine._scheduler = OperationScheduler()
        gate = engine._critical_section
        gate.granted = True
        gate.request_id = "r-u10-c14-neg"
        return engine, gate

    @staticmethod
    def _oobe_step(*, atomic_group: str | None = "flash_delivery") -> dict:
        step = {
            "step_id": "oobe_skip",
            "action": "script:oobe_skip",
            "timeout_seconds": 5,
            "version": "1.1.4",
        }
        if atomic_group is not None:
            step["atomic_group"] = atomic_group
        return step

    def test_force_abort_does_not_exempt_in_group_oobe_skip(self):
        """C14 nail: force abort coverage must not use ordinary_abort_drain exemption."""
        engine, _gate = self._engine_with_granted_gate()
        engine.cancel(force=True)
        ran = {"oobe": False}

        def _fake_run_script_action(_ctx, step):
            ran["oobe"] = True
            return StepResult(success=True, metadata={})

        engine._run_script_action = _fake_run_script_action
        result = engine._execute_step("init", self._oobe_step())
        assert result.error_message == "not_executed:lease_lost"
        assert ran["oobe"] is False

    def test_non_group_step_does_not_exempt_under_ordinary_abort(self):
        """C14 nail: ordinary abort drain must not exempt steps outside atomic_group."""
        engine, gate = self._engine_with_granted_gate()
        engine.cancel(force=False)
        gate.abort_requested = True
        gate.hardware_exited = True
        ran = {"oobe": False}

        def _fake_run_script_action(_ctx, step):
            ran["oobe"] = True
            return StepResult(success=True, metadata={})

        engine._run_script_action = _fake_run_script_action
        result = engine._execute_step("init", self._oobe_step(atomic_group=None))
        assert result.error_message == "not_executed:lease_lost"
        assert ran["oobe"] is False

    def test_no_abort_coverage_lease_lost_does_not_exempt(self):
        """C14 nail: real lease-loss without ordinary abort must not exempt in-group oobe."""
        engine, _gate = self._engine_with_granted_gate(is_aborted=lambda: True)
        assert engine._canceled is False
        assert engine._is_lock_lost() is True
        ran = {"oobe": False}

        def _fake_run_script_action(_ctx, step):
            ran["oobe"] = True
            return StepResult(success=True, metadata={})

        engine._run_script_action = _fake_run_script_action
        result = engine._execute_step("init", self._oobe_step())
        assert result.error_message == "not_executed:lease_lost"
        assert ran["oobe"] is False


# ── C15.1：step_key 精确匹配 + 冻结预算 ──────────────────────────────────────


class TestC15EngineStepKeyBind:
    def test_engine_bind_overrides_enter_family_name_and_strips_timeout(self):
        """Engine gate bind: enter pre_register sees plan step_key, not family name."""
        http = _FakeHttp()
        captured: dict[str, object] = {}

        def _capture_pre(job_id, payload):
            captured["payload"] = dict(payload)
            return {
                "status": "ok",
                "finishing_guard": {
                    "permit_id": payload.get("request_id"),
                    "request_id": payload.get("request_id"),
                    "D_atomic": 1_700_000_000.0,
                    "permit_expires_at": 1_700_000_000.0,
                },
            }

        http.pre_register = _capture_pre  # type: ignore[method-assign]
        # Keep FakeHttp activate margins; only override pre_register capture.

        gate = CriticalSectionGate(job_id=42, http=http, safety_margin_seconds=1)
        gate.set_frozen_members([
            {"step_key": "flash", "timeout_seconds": 1800, "source": "snapshot"},
        ])
        PipelineEngine._bind_critical_section_step_key(gate, "flash")
        decision = gate.handle_enter(
            request_id="r-bind",
            min_critical_section_seconds=1,
            step_key="flash_firmware",  # script family hardcode
            step_timeout_seconds=9999,
        )
        assert decision.granted is True
        assert captured["payload"]["current_step_key"] == "flash"
        assert captured["payload"]["step_timeout_seconds"] is None
        assert ENV_CRITICAL_SECTION_STEP_KEY == "STP_CRITICAL_SECTION_STEP_KEY"


@requires_pg
class TestC15StepKeyAndFrozenBudget:
    def test_missing_step_key_fail_closed(self, db_session):
        job, _run, _host, _dev = _seed_running_atomic_job(db_session)
        with SessionLocal() as db:
            with pytest.raises(FinishingGuardError) as exc:
                pre_register_atomic_commit_sync(
                    db,
                    job_id=job.id,
                    payload=PreRegisterIn(
                        request_id="u10-missing-key",
                        min_critical_section_seconds=1,
                    ),
                )
            assert exc.value.code == "step_key_required"

    def test_mismatched_step_key_fail_closed_no_index0_fallback(self, db_session):
        job, _run, _host, _dev = _seed_running_atomic_job(db_session)
        with SessionLocal() as db:
            with pytest.raises(FinishingGuardError) as exc:
                pre_register_atomic_commit_sync(
                    db,
                    job_id=job.id,
                    payload=PreRegisterIn(
                        request_id="u10-bad-key",
                        current_step_key="flash_firmware_unisoc_bsl",
                        min_critical_section_seconds=1,
                    ),
                )
            assert exc.value.code == "step_key_mismatch"
            assert exc.value.extra.get("step_key") == "flash_firmware_unisoc_bsl"

    def test_frozen_budget_ignores_step_timeout_override(self, db_session):
        job, _run, _host, _dev = _seed_running_atomic_job(db_session)
        with SessionLocal() as db:
            out = pre_register_atomic_commit_sync(
                db,
                job_id=job.id,
                payload=PreRegisterIn(
                    request_id="u10-budget",
                    current_step_key="oobe_skip",
                    # Would previously override frozen 300s → hard-cap 3600.
                    step_timeout_seconds=9999,
                    min_critical_section_seconds=1,
                ),
            )
            db.commit()
            guard = out["finishing_guard"]
            # E_curr_rem must reflect frozen oobe_skip=300, not 9999/3600.
            assert guard["E_curr_rem"] == pytest.approx(300.0)

    def test_concurrent_wrong_key_and_good_key_no_deadlock(self, db_session):
        job, _run, _host, _dev = _seed_running_atomic_job(db_session)
        job_id = job.id
        outcomes: dict[str, object] = {}

        def do_bad():
            with SessionLocal() as db:
                try:
                    pre_register_atomic_commit_sync(
                        db,
                        job_id=job_id,
                        payload=PreRegisterIn(
                            request_id="u10-race-bad",
                            current_step_key="not-a-member",
                            min_critical_section_seconds=1,
                        ),
                    )
                    db.commit()
                    outcomes["bad"] = "ok"
                except FinishingGuardError as exc:
                    db.rollback()
                    outcomes["bad"] = exc.code

        def do_good():
            with SessionLocal() as db:
                try:
                    pre_register_atomic_commit_sync(
                        db,
                        job_id=job_id,
                        payload=PreRegisterIn(
                            request_id="u10-race-good",
                            current_step_key="flash",
                            min_critical_section_seconds=1,
                        ),
                    )
                    db.commit()
                    outcomes["good"] = "ok"
                except FinishingGuardError as exc:
                    db.rollback()
                    outcomes["good"] = exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_bad)
            f2 = pool.submit(do_good)
            try:
                f1.result(timeout=20)
                f2.result(timeout=20)
            except FuturesTimeout as exc:
                raise AssertionError("C15.1 concurrent path hung") from exc
        assert outcomes.get("bad") == "step_key_mismatch"
        assert outcomes.get("good") in {"ok", "request_id_mismatch", "already_granted"}


# ── C15.2：空 evidence 不得清偿 flash_integrity ─────────────────────────────


class TestC15FlashIntegrityEvidenceGate:
    def test_evidence_helpers_reject_empty(self):
        assert _atomic_group_evidence_verified({}) == (False, "atomic_group_evidence_empty")
        assert _atomic_group_evidence_verified(None)[0] is False
        assert _atomic_group_evidence_verified({"members": []})[0] is False
        ok, reason = _atomic_group_evidence_verified({
            "request_id": "r1",
            "members": [{"step_key": "flash", "success": True, "skipped": False}],
        })
        assert ok is True and reason == ""

    @requires_pg
    def test_empty_evidence_keeps_flash_integrity_open_with_visible_reason(self, db_session):
        job, _run, _host, device = _seed_running_atomic_job(db_session)
        with SessionLocal() as db:
            pre_register_atomic_commit_sync(
                db,
                job_id=job.id,
                payload=PreRegisterIn(
                    request_id="u10-empty-ev",
                    current_step_key="flash",
                    min_critical_section_seconds=1,
                ),
            )
            db.commit()
            open_before = db.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == device.id,
                    DeviceReturnDebt.family == "flash_integrity",
                    DeviceReturnDebt.state == "open",
                )
            ).scalars().all()
            assert len(open_before) == 1

        fencing = f"{device.id}:1"
        _run_complete_job(
            job.id,
            _RunCompleteIn(
                update={
                    "status": "ABORTED",
                    "exit_code": 1,
                    "atomic_group_completed": True,
                    "atomic_group_evidence": {},
                },
                fencing_token=fencing,
            ),
        )

        with SessionLocal() as db:
            j = db.get(JobInstance, job.id)
            assert j.status == JobStatus.ABORTED.value
            open_after = db.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == device.id,
                    DeviceReturnDebt.family == "flash_integrity",
                    DeviceReturnDebt.state == "open",
                )
            ).scalars().all()
            assert len(open_after) == 1
            audits = db.execute(
                select(AuditLog).where(
                    AuditLog.resource_type == "job_instance",
                    AuditLog.resource_id == str(job.id),
                    AuditLog.action == "job_terminalized",
                )
            ).scalars().all()
            assert audits
            details = audits[-1].details or {}
            assert details.get("flash_integrity_close_skipped") == "atomic_group_evidence_empty"

    @requires_pg
    def test_verified_evidence_closes_flash_integrity(self, db_session):
        job, _run, _host, device = _seed_running_atomic_job(db_session)
        with SessionLocal() as db:
            pre_register_atomic_commit_sync(
                db,
                job_id=job.id,
                payload=PreRegisterIn(
                    request_id="u10-good-ev",
                    current_step_key="flash",
                    min_critical_section_seconds=1,
                ),
            )
            db.commit()

        fencing = f"{device.id}:1"
        _run_complete_job(
            job.id,
            _RunCompleteIn(
                update={
                    "status": "ABORTED",
                    "exit_code": 1,
                    "atomic_group_completed": True,
                    "atomic_group_evidence": {
                        "request_id": "u10-good-ev",
                        "members": [
                            {
                                "step_key": "flash",
                                "success": True,
                                "skipped": False,
                                "script_version": "1.4.7",
                            },
                        ],
                    },
                },
                fencing_token=fencing,
            ),
        )

        with SessionLocal() as db:
            open_after = db.execute(
                select(DeviceReturnDebt).where(
                    DeviceReturnDebt.device_id == device.id,
                    DeviceReturnDebt.family == "flash_integrity",
                    DeviceReturnDebt.state == "open",
                )
            ).scalars().all()
            assert open_after == []
            audits = db.execute(
                select(AuditLog).where(
                    AuditLog.resource_type == "job_instance",
                    AuditLog.resource_id == str(job.id),
                    AuditLog.action == "job_terminalized",
                )
            ).scalars().all()
            assert audits
            details = audits[-1].details or {}
            assert "flash_integrity_close_skipped" not in details
