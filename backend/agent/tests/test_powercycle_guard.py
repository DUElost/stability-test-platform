"""Power-cycle readback is available only to the current ordinary control abort."""

import os
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from backend.agent.control_handler import ControlHandlerDeps, build_control_handler
from backend.agent.job_runner import JobRunnerState
from backend.agent.pipeline_engine import PipelineEngine
from backend.agent.powercycle_guard import finish_guard


@pytest.fixture
def worker(monkeypatch):
    state = JobRunnerState(
        active_jobs_lock=threading.Lock(),
        active_job_ids={9},
        active_device_ids={12},
        active_job_tokens={9: "worker"},
        running_worker_tokens={9: "worker"},
        watcher_globally_enabled=False,
        watcher_plan_default=False,
        lock_register=Mock(),
        lock_deregister=Mock(),
        device_id_register=Mock(),
        device_id_deregister=Mock(),
    )
    ctx = SimpleNamespace(job_id=9, serial="S1")
    engine = PipelineEngine(
        adb=SimpleNamespace(adb_path="adb"),
        serial=ctx.serial,
        run_id=ctx.job_id,
        device_id=12,
        api_url="http://invalid.test",
        is_aborted=lambda: state.is_lease_lost(9, "worker"),
        nfs_root="/unused",
        fencing_token="test",
    )
    engine._teardown_checkpoint_meta = ("abort", "")
    state.attach_runner(9, "worker", engine)
    deps = ControlHandlerDeps(
        job_runner_state=state,
        coordinator=Mock(),
        operation_scheduler=Mock(),
        heartbeat_thread=Mock(),
    )
    handler = build_control_handler(
        deps=deps,
        mq_producer=Mock(),
        host_id="h1",
        api_url="http://invalid.test",
        agent_secret="",
        adb_path="adb",
        local_db=None,
        active_jobs_lock=state.active_jobs_lock,
        active_job_ids=state.active_job_ids,
        ensure_adb_server=Mock(),
    )

    def abort(force=False):
        handler({"command": "abort", "payload": {"job_ids": [9], "force": force}})

    response = Mock(status_code=200)
    response.json.return_value = {"data": {"job_id": 9}}
    post = Mock(return_value=response)
    monkeypatch.setattr(requests, "post", post)
    return SimpleNamespace(engine=engine, ctx=ctx, state=state, abort=abort, post=post)


@pytest.mark.parametrize(
    "cause",
    [
        "internal",
        "no_control",
        "force",
        "lease_lost",
        "replaced",
        "resume",
        "wrong_job",
        "wrong_serial",
        "missing_token",
        "missing_api",
        "no_worker_check",
        "different_reason",
    ],
)
def test_no_authority_for_other_termination_or_owner(worker, cause):
    w = worker
    if cause == "internal":
        w.state.request_abort(9)
    elif cause != "no_control":
        w.abort(force=cause == "force")
    if cause == "lease_lost":
        w.engine.mark_lease_lost_for_disarm()
    if cause == "replaced":
        w.state.active_job_tokens[9] = "successor"
    if cause == "resume":
        w.engine._teardown_resume = {}
    if cause == "wrong_job":
        w.ctx.job_id += 1
    if cause == "wrong_serial":
        w.ctx.serial = "S2"
    if cause == "missing_token":
        w.engine._fencing_token = ""
    if cause == "missing_api":
        w.engine._api_url = ""
    if cause == "no_worker_check":
        w.engine._is_aborted = None
    if cause == "different_reason":
        w.engine._teardown_checkpoint_meta = ("timeout", "")
    env = {"STP_POWER_CYCLE_ABORT_FD": "45"}
    with finish_guard(w.engine, w.ctx, env) as options:
        assert options == {} and env == {"STP_POWER_CYCLE_ABORT_FD": "denied"}
    w.post.assert_not_called()


@pytest.mark.parametrize("reason", ["timeout", "patrol_complete", "patrol_fail"])
def test_normal_finish_unchanged(worker, reason):
    worker.engine._teardown_checkpoint_meta = (reason, "")
    env = {}
    with finish_guard(worker.engine, worker.ctx, env) as options:
        assert options == {} and env == {"STP_POWER_CYCLE_ABORT_FD": "normal"}
    worker.post.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor inheritance")
@pytest.mark.parametrize(
    "loss", ["409", "401", "malformed", "timeout", "different_job", "force", "worker", "race"]
)
def test_guard_rechecks_local_and_remote_ownership_and_revokes_channel(worker, loss):
    w = worker
    w.abort()
    env = {}
    with finish_guard(w.engine, w.ctx, env) as options:
        (fd,) = options["pass_fds"]
        assert env == {"STP_POWER_CYCLE_ABORT_FD": str(fd)}
        with socket.socket(fileno=os.dup(fd)) as channel:
            channel.settimeout(2)
            for request in (b"R", b"L"):
                channel.sendall(request)
                assert channel.recv(1) == b"1"
            assert w.post.call_count == 1
            assert w.post.call_args.kwargs["json"] == {"fencing_token": "test"}
            if loss == "force":
                w.abort(force=True)
            elif loss == "worker":
                w.state.active_job_tokens[9] = "successor"
            elif loss == "malformed":
                w.post.return_value.json.return_value = {}
            elif loss == "different_job":
                w.post.return_value.json.return_value = {"data": {"job_id": 19}}
            elif loss == "timeout":
                w.post.side_effect = requests.Timeout
            elif loss == "race":

                def replace(*args, **kwargs):
                    w.state.active_job_tokens[9] = "successor"
                    return w.post.return_value

                w.post.side_effect = replace
            else:
                w.post.return_value.status_code = int(loss)
            channel.sendall(b"L" if loss in ("force", "worker") else b"R")
            assert channel.recv(1) == b""
            assert w.engine._lease_lost_for_disarm == (loss == "409")
    with pytest.raises(OSError):
        os.fstat(fd)
