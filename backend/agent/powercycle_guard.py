"""Live authorization for the host ADB finish child. Never pass a lease token to it."""

import os
import socket
import threading
from contextlib import contextmanager

import requests

_ENV = "STP_POWER_CYCLE_ABORT_FD"


def _renew(engine) -> bool:
    # Teardown's general disarm probe tolerates outages. This optional readback
    # requires positive evidence from the token-gated endpoint.
    try:
        response = requests.post(
            f"{engine._api_url}/api/v1/agent/jobs/{engine._run_id}/extend_lock",
            json={"fencing_token": engine._fencing_token},
            headers={"X-Agent-Secret": engine._agent_secret},
            timeout=3,
            allow_redirects=False,
        )
        if response.status_code == 409:
            engine.mark_lease_lost_for_disarm()
        return response.status_code == 200 and response.json()["data"]["job_id"] == engine._run_id
    except (requests.RequestException, KeyError, TypeError, ValueError):
        return False


def _serve(channel, engine):
    def owned():
        return not (
            engine._is_lock_lost() or engine._lease_lost_for_disarm or engine._teardown_blocked
        )

    try:
        while request := channel.recv(1):
            # R before a readback round and before committing. L between ADB
            # calls rechecks the worker token without sending more HTTP traffic.
            if request not in (b"R", b"L") or not owned():
                break
            if request == b"R" and (not _renew(engine) or not owned()):
                break
            channel.sendall(b"1")
    except OSError:
        pass
    finally:
        channel.close()


@contextmanager
def finish_guard(engine, ctx, env):
    """Only a live, attached ordinary abort can request device access."""
    env[_ENV] = "denied"
    reason = (engine._teardown_checkpoint_meta or (None,))[0]
    if not (engine._is_lock_lost() or engine._lease_lost_for_disarm or engine._teardown_blocked):
        if reason != "abort" and not engine._canceled:
            env[_ENV] = "normal"
        elif (
            reason == "abort"
            and engine._canceled
            and engine._control_abort
            and engine._teardown_resume is None
            and engine._is_aborted is not None
            and ctx.job_id == engine._run_id
            and ctx.serial == engine._serial
            and engine._api_url
            and engine._fencing_token
            and os.name == "posix"
        ):
            parent, child = socket.socketpair()
            with child:
                env[_ENV] = str(child.fileno())
                worker = threading.Thread(target=_serve, args=(parent, engine), daemon=True)
                worker.start()
                try:
                    yield {"pass_fds": (child.fileno(),)}
                finally:
                    # Unblock recv even if the child left a descendant behind.
                    try:
                        child.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                return
    yield {}
