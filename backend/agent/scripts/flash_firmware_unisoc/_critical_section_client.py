"""UDS critical-section client for flash scripts (ADR-0065 / B12 U6 / #4206).

Dual-mode contract (D5.6):
- ``STP_CRITICAL_SECTION_REQUIRED=1`` → blocking ``enter`` / best-effort ``exit``
  over ``STP_CRITICAL_SECTION_SOCK`` (line-delimited JSON).
- otherwise → no-op (legacy Agent or non-atomic dispatch).

Fail-closed when REQUIRED: missing sock, connect failure, deny, EOF half-frame,
non-JSON, or grant ``request_id`` mismatch ⇒ raise before any hardware write.
Exit after a successful flash is best-effort: socket errors are logged and must
not flip an already-successful burn to failure.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import uuid
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

ENV_SOCK = "STP_CRITICAL_SECTION_SOCK"
ENV_REQUIRED = "STP_CRITICAL_SECTION_REQUIRED"

# Bound the script-side wait; Agent-side ENTER_HANDSHAKE_TIMEOUT is ~30s.
DEFAULT_ENTER_TIMEOUT_SECONDS = 45.0


class CriticalSectionDenied(RuntimeError):
    """Raised when a required critical-section enter fails closed."""

    def __init__(self, reason: str, *, request_id: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.request_id = request_id


def is_required() -> bool:
    return os.environ.get(ENV_REQUIRED) == "1"


def _sock_path() -> str:
    return (os.environ.get(ENV_SOCK) or "").strip()


def _send_line(conn: socket.socket, payload: Mapping[str, Any]) -> None:
    data = (json.dumps(dict(payload), ensure_ascii=False) + "\n").encode("utf-8")
    conn.sendall(data)


def _recv_line(conn: socket.socket) -> tuple[bytes, bool]:
    """Return ``(frame_without_newline, complete)``.

    ``complete`` is True only when a ``\\n`` delimiter was observed. EOF before
    ``\\n`` is always incomplete — even if the bytes look like full JSON.
    """
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return buf, False
        buf += chunk
    return buf.split(b"\n", 1)[0], True


def _parse_response(raw: bytes, *, expect_request_id: str, complete: bool) -> dict[str, Any]:
    if not complete:
        raise CriticalSectionDenied("incomplete_frame", request_id=expect_request_id)
    if not raw.strip():
        raise CriticalSectionDenied("incomplete_frame", request_id=expect_request_id)
    try:
        msg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CriticalSectionDenied(f"bad_json:{exc}", request_id=expect_request_id) from exc
    if not isinstance(msg, dict):
        raise CriticalSectionDenied("bad_json_type", request_id=expect_request_id)
    op = msg.get("op")
    if op == "grant" and str(msg.get("request_id") or "") != expect_request_id:
        raise CriticalSectionDenied("request_id_mismatch", request_id=expect_request_id)
    if op == "deny":
        raise CriticalSectionDenied(
            str(msg.get("reason") or "deny"),
            request_id=str(msg.get("request_id") or expect_request_id),
        )
    if op != "grant" and op != "ack":
        raise CriticalSectionDenied(f"unexpected_op:{op}", request_id=expect_request_id)
    return msg


def request_enter(
    *,
    min_critical_section_seconds: int,
    step_key: str = "",
    step_timeout_seconds: Optional[int] = None,
    request_id: Optional[str] = None,
    timeout_seconds: float = DEFAULT_ENTER_TIMEOUT_SECONDS,
) -> Optional[str]:
    """Blocking enter when REQUIRED; return request_id (or None when not required)."""
    if not is_required():
        return None
    path = _sock_path()
    rid = (request_id or "").strip() or str(uuid.uuid4())
    if not path:
        raise CriticalSectionDenied("missing_sock", request_id=rid)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(float(timeout_seconds))
    try:
        try:
            conn.connect(path)
        except OSError as exc:
            raise CriticalSectionDenied(f"connect_failed:{exc}", request_id=rid) from exc
        payload: dict[str, Any] = {
            "op": "enter",
            "request_id": rid,
            "min_critical_section_seconds": int(min_critical_section_seconds),
            "step_key": step_key or "",
        }
        if step_timeout_seconds is not None:
            payload["step_timeout_seconds"] = int(step_timeout_seconds)
        try:
            _send_line(conn, payload)
            raw, complete = _recv_line(conn)
        except OSError as exc:
            raise CriticalSectionDenied(f"socket_error:{exc}", request_id=rid) from exc
        msg = _parse_response(raw, expect_request_id=rid, complete=complete)
        if msg.get("op") != "grant":
            raise CriticalSectionDenied(
                str(msg.get("reason") or "not_granted"), request_id=rid,
            )
        return rid
    finally:
        try:
            conn.close()
        except OSError:
            pass


def request_exit(
    request_id: Optional[str],
    *,
    timeout_seconds: float = 10.0,
) -> None:
    """Best-effort exit after hardware phase; never raises to invert success."""
    if not request_id or not is_required():
        return
    path = _sock_path()
    if not path:
        logger.warning("critical_section_exit_skipped missing_sock rid=%s", request_id)
        return
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(float(timeout_seconds))
    try:
        try:
            conn.connect(path)
            _send_line(conn, {"op": "exit", "request_id": request_id})
            raw, complete = _recv_line(conn)
            if complete and raw.strip():
                try:
                    json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    logger.warning(
                        "critical_section_exit_bad_ack rid=%s raw=%r",
                        request_id, raw[:80],
                    )
        except OSError as exc:
            logger.warning(
                "critical_section_exit_best_effort_failed rid=%s: %s",
                request_id, exc,
            )
    finally:
        try:
            conn.close()
        except OSError:
            pass
