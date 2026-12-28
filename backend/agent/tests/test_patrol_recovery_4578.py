"""#4578: drive the actual worker, patrol loop, recovery HTTP and terminal CAS."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.agent import api_client, job_runner, patrol_recovery, pipeline_runner
from backend.agent.active_job_bindings import (
    ActiveJobOccupancy,
    build_deregister_active_job,
    build_register_active_job,
)
from backend.agent.lease_renewer import LeaseRenewer
from backend.agent.pipeline_engine import PipelineEngine, StepResult


def response(status, body):
    return SimpleNamespace(status_code=status, json=lambda: body, raise_for_status=lambda: None)


NOT_RUNNING = response(409, {"detail": {"code": "JOB_NOT_RUNNING"}})


@pytest.fixture
def case(tmp_path, monkeypatch):
    occ = ActiveJobOccupancy(threading.Lock(), set(), set(), {}, {})
    db = MagicMock()
    active = dict(job_id=7, device_id=11, device_serial="dev", fencing_token="fence")
    db.get_active_jobs.return_value = [active]
    db.get_pending_outbox.return_value = []
    db.has_terminal_fact.return_value = False
    action = dict(active, action="NOOP", reason="same_instance_worker_already_owned")
    result = dict(actions=[action], outbox_actions=[])
    lease = LeaseRenewer("http://test", occ.lock, occ.job_ids, threading.Event(), "i", host_id="h")
    binding = dict(occupancy=occ, lease_renewer=lease, local_db=db)
    recover = patrol_recovery.build_patrol_job_not_running_handler(
        api_url="http://test",
        host_id="h",
        agent_instance_id="i",
        boot_id="b",
        local_db=db,
        lease_renewer=lease,
    )
    state = job_runner.JobRunnerState(
        active_jobs_lock=occ.lock,
        active_job_ids=occ.job_ids,
        active_device_ids=occ.device_ids,
        active_job_tokens=occ.job_tokens,
        active_device_owner=occ.device_owner,
        running_worker_tokens={},
        watcher_globally_enabled=False,
        watcher_plan_default=False,
        lock_register=MagicMock(wraps=build_register_active_job(**binding)),
        lock_deregister=MagicMock(wraps=build_deregister_active_job(**binding)),
        device_id_register=MagicMock(),
        device_id_deregister=MagicMock(),
        on_job_not_running_recovery=recover,
    )
    step = dict(step_id="setup", action="script:check_device", version="1.0.0", params={})
    lifecycle = dict(
        init=[step],
        patrol=dict(interval_seconds=1, steps=[dict(step, step_id="check")]),
        teardown=[],
        timeout_seconds=60,
    )
    job = dict(id=7, local_worker_token="original", **active, pipeline_def={"lifecycle": lifecycle})
    complete = MagicMock(
        side_effect=lambda *args, **kw: setattr(db.has_terminal_fact, "return_value", True)
    )
    monkeypatch.setattr(job_runner, "update_job", MagicMock())
    monkeypatch.setattr(job_runner, "complete_job", complete)
    monkeypatch.setattr(pipeline_runner, "get_run_log_dir", lambda _: str(tmp_path))
    monkeypatch.setattr(PipelineEngine, "_verify_device_lease", lambda self: None)
    monkeypatch.setattr(
        PipelineEngine, "_execute_step", MagicMock(return_value=StepResult(success=True))
    )
    teardown = MagicMock(return_value=StepResult(success=True))
    monkeypatch.setattr(PipelineEngine, "_execute_teardown_best_effort", teardown)
    checkpoint = MagicMock()
    checkpoint.get_for_recovery.return_value = None
    c = SimpleNamespace(
        checkpoint=checkpoint,
        first_failure=False,
        coordinator=MagicMock(),
        state=state,
        db=db,
        lease=lease,
        action=action,
        result=result,
        active=active,
        complete=complete,
        teardown=teardown,
        cycles=[],
        beats=[],
        syncs=[],
        accepted=[],
        on_sync=lambda: None,
        on_retry=lambda: None,
        retry=None,
        first=NOT_RUNNING,
        reject_next=False,
    )

    def cycle(engine, steps):
        c.cycles.append((engine, engine._patrol_cycle_index))
        engine._patrol_early_complete = len(c.cycles) >= 2
        if c.first_failure and not engine._patrol_early_complete:
            return 0, 1, "check"
        return 1, 0, None

    def post(url, *, json, **kwargs):
        if url.endswith("/recovery/sync"):
            c.syncs.append(json)
            c.on_sync()
            return response(200, {"data": result})
        assert url.endswith("/7/patrol-heartbeat")
        c.beats.append(dict(json))
        if len(c.beats) == 1:
            return c.first
        if c.reject_next and len(c.beats) == 3:
            return NOT_RUNNING
        if len(c.beats) == 2:
            c.on_retry()
            if c.retry is not None:
                return c.retry
        c.accepted.append(json)
        return response(200, {"data": dict(job_id=7, patrol_cycle_count=json["cycle_index"])})

    monkeypatch.setattr(PipelineEngine, "_run_patrol_cycle_steps", cycle)
    monkeypatch.setattr(api_client.requests, "post", post)
    c.run = lambda: job_runner.run_task_wrapper(
        job,
        MagicMock(),
        "http://test",
        "h",
        state,
        local_db=db,
        patrol_cycle_checkpoint_store=checkpoint,
        coordinator=c.coordinator,
    )
    return c


def test_same_owner_retries_rejected_heartbeat_without_replaying_device(case):
    case.run()
    assert case.beats, case.complete.call_args
    assert len(case.syncs) == 1
    assert case.syncs[0] == dict(
        host_id="h",
        agent_instance_id="i",
        boot_id="b",
        active_jobs=[case.active],
        pending_outbox=[],
    )
    assert [cycle for _, cycle in case.cycles] == [1, 2]
    assert case.cycles[0][0] is case.cycles[1][0]
    assert case.beats[0] == case.beats[1]
    assert [b["cycle_index"] for b in case.accepted] == [1, 2]
    assert sum(b["success_delta"] for b in case.accepted) == 2
    case.teardown.assert_called_once()
    case.complete.assert_called_once()
    assert case.complete.call_args.args[2]["status"] == "FINISHED"
    case.state.lock_register.assert_called_once()
    case.state.lock_deregister.assert_called_once()
    case.coordinator.deregister_job.assert_called_once_with(7)
    assert not case.state.active_device_ids and not case.state.running_worker_tokens
    assert case.lease.get_fencing_token(7) is None
    case.checkpoint.drop.assert_called_once_with("7")


@pytest.mark.parametrize(
    "change",
    [
        {"job_id": 8},
        {"device_id": 12},
        {"device_serial": "other"},
        {"fencing_token": "rotated"},
        {"reason": "unspecified"},
        {"action": "RESUME", "job_payload": {}},
        {"action": "CLEANUP"},
        {"action": "ABORT_LOCAL", "reason": "terminal_job_active_lease"},
        {"action": "ABORT_LOCAL", "reason": "recovery_ownership_mismatch"},
    ],
)
def test_unrelated_or_negative_action_never_releases_or_resumes(case, change):
    case.action.update(change)
    case.run()
    assert len(case.syncs) == len(case.cycles) == len(case.beats) == 1
    case.teardown.assert_not_called()
    case.complete.assert_not_called()
    case.state.lock_register.assert_called_once()
    case.state.lock_deregister.assert_called_once()
    assert not case.state.active_job_ids


@pytest.mark.parametrize("kind", ["outbox", "duplicate", "empty", "offline", "missing_fields"])
def test_sync_success_or_outbox_noop_is_not_a_worker_decision(case, kind):
    if kind == "outbox":
        case.result.update(actions=[], outbox_actions=[case.action])
    elif kind == "duplicate":
        case.result["actions"].append(dict(case.action))
    elif kind == "empty":
        case.result["actions"].clear()
    elif kind == "offline":
        case.on_sync = lambda: (_ for _ in ()).throw(api_client.requests.ConnectionError())
    else:
        del case.action["device_serial"]
    case.run()
    assert len(case.cycles) == len(case.beats) == len(case.syncs) == 1
    case.teardown.assert_not_called()
    case.complete.assert_not_called()


@pytest.mark.parametrize("when", ["on_sync", "on_retry"])
@pytest.mark.parametrize("what", ["lost", "token", "owner", "terminal", "cas", "worker"])
def test_owner_or_terminal_changes_while_awaiting_http(case, when, what):
    def supersede():
        if what == "lost":
            case.lease.clear_fencing_token(7)
        elif what == "token":
            case.active.update(fencing_token="new")
        elif what == "owner":
            case.state.active_device_owner[11] = 8
        elif what == "terminal":
            case.db.has_terminal_fact.return_value = True
        elif what == "cas":
            case.state.terminal_cas.try_claim(7, "other")
        else:
            case.state.lock_register(7, "new", 11, "dev", "replacement")
            case.state.running_worker_tokens[7] = "replacement"

    setattr(case, when, supersede)
    case.run()
    assert len(case.cycles) == len(case.syncs) == 1
    assert len(case.beats) == (1 if when == "on_sync" else 2)
    case.complete.assert_not_called()
    case.teardown.assert_not_called()
    case.state.lock_deregister.assert_called_once()
    case.checkpoint.drop.assert_not_called()
    case.checkpoint.save.assert_not_called()
    if what == "worker":
        case.coordinator.deregister_job.assert_not_called()
        assert case.lease.get_fencing_token(7) == "new"
        assert (
            case.state.active_job_tokens == case.state.running_worker_tokens == {7: "replacement"}
        )
        assert case.state.active_device_ids == {11}
        assert case.state.active_device_owner == {11: 7}
        case.db.delete_active_job.assert_not_called()
    if what == "owner":
        assert case.state.active_device_owner == {11: 8}
        assert case.state.active_device_ids == {11}


@pytest.mark.parametrize("when", ["on_sync", "on_retry", "server"])
@pytest.mark.parametrize("force", [False, True])
def test_abort_beats_recovery_and_settles_once(case, when, force):
    if when == "server":
        case.action.update(
            action="ABORT_LOCAL", reason="abort_requested", job_payload={"force": force}
        )
    else:

        def abort_from_control_thread():
            t = threading.Thread(
                target=case.state.request_abort, args=(7,), kwargs={"force": force}
            )
            t.start()
            t.join(timeout=2)
            assert not t.is_alive()

        setattr(case, when, abort_from_control_thread)
    case.run()
    assert len(case.cycles) == len(case.syncs) == 1
    assert len(case.beats) == (2 if when == "on_retry" else 1)
    assert case.teardown.call_count == (0 if force else 1)
    case.complete.assert_called_once()
    assert case.complete.call_args.args[2]["status"] == "CANCELED"
    case.state.lock_deregister.assert_called_once()
    assert not case.state.active_job_ids and not case.state.active_device_ids


@pytest.mark.parametrize(
    "reply",
    [
        NOT_RUNNING,
        response(409, {"detail": "invalid lease"}),
        response(503, {}),
        response(200, {"data": {"job_id": 8, "patrol_cycle_count": 1}}),
        response(200, {"data": {"job_id": 7, "patrol_cycle_count": 2}}),
    ],
)
def test_retry_rejected_never_syncs_or_sends_a_third_time(case, reply):
    case.retry = reply
    case.run()
    assert len(case.beats) == 2 and case.beats[0] == case.beats[1]
    assert len(case.cycles) == len(case.syncs) == 1
    case.complete.assert_not_called()
    case.teardown.assert_not_called()


def test_fail_streak_and_manual_ack_survive_a_rejected_heartbeat(case):
    case.first_failure = True
    case.checkpoint.get_for_recovery.return_value = SimpleNamespace(
        checkpoint={
            "cycle": 4,
            "failure_streak": 1,
            "cruise_elapsed_seconds": 12,
            "pending_manual_action_ack": "RETRY_NOW",
        }
    )
    case.retry = response(
        200, {"data": dict(job_id=7, patrol_cycle_count=5, manual_action="RETRY_NOW")}
    )
    case.run()
    first, retried, following = case.beats
    assert first == retried
    assert first["cycle_index"] == 5 and first["failed_delta"] == 1 and first["success_delta"] == 0
    assert first["current_failure_streak"] == 2 and first["next_retry_at"]
    assert first["manual_action_observed"] == following["manual_action_observed"] == "RETRY_NOW"
    assert following["cycle_index"] == 6 and following["current_failure_streak"] == 0
    saved = case.checkpoint.save.call_args_list[0].args[1]
    assert saved["cycle"] == 5 and saved["failure_streak"] == 2
    assert saved["cruise_elapsed_seconds"] >= 12
    case.teardown.assert_called_once()
    case.complete.assert_called_once()


def test_reply_lost_after_commit_does_not_replay_delta(case):
    def lose_ack():
        case.accepted.append(case.beats[-1])
        raise api_client.requests.Timeout()

    case.on_retry = lose_ack
    case.run()
    assert len(case.cycles) == len(case.syncs) == len(case.accepted) == 1
    assert len(case.beats) == 2
    case.teardown.assert_not_called()
    case.complete.assert_not_called()


@pytest.mark.parametrize("what", ["terminal", "lease", "wrong_device", "duplicate", "absent"])
def test_local_evidence_required_before_sync(case, what):
    if what == "terminal":
        case.db.has_terminal_fact.return_value = True
    elif what == "lease":
        case.lease.get_fencing_token = lambda _: "rotated"
    elif what == "wrong_device":
        case.active.update(device_id=12)
    elif what == "duplicate":
        case.db.get_active_jobs.return_value.append(dict(case.active))
    else:
        case.db.get_active_jobs.return_value = []
    case.run()
    assert not case.syncs and len(case.cycles) == len(case.beats) == 1
    case.teardown.assert_not_called()
    case.complete.assert_not_called()


def test_initial_invalid_lease_never_enters_recovery_or_teardown(case):
    case.first = response(409, {"detail": "invalid or expired fencing_token"})
    case.run()
    assert not case.syncs and len(case.beats) == len(case.cycles) == 1
    case.teardown.assert_not_called()
    case.complete.assert_not_called()
    case.checkpoint.drop.assert_not_called()


def test_later_409_cannot_resurrect_same_worker_again(case):
    case.reject_next = True
    case.run()
    assert len(case.syncs) == 1
    assert [b["cycle_index"] for b in case.beats] == [1, 1, 2]
    assert [b["cycle_index"] for b in case.accepted] == [1]
    assert [i for _, i in case.cycles] == [1, 2]
    case.teardown.assert_not_called()
    case.complete.assert_not_called()
    case.state.lock_deregister.assert_called_once()
