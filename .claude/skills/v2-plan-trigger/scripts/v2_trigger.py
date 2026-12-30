#!/usr/bin/env python3
"""Zero-dependency stdlib CLI for the portable v2-plan-trigger Skill (V2-S5 U4).

Talks to:
- POST /api/v1/auth/token (application/x-www-form-urlencoded, bare TokenOut JSON)
- GET  /api/v2/triggers/catalog  (Bearer auth, ApiResponse wrapper)
- GET  /api/v2/triggers/devices  (Bearer auth, ApiResponse wrapper, repeated query params)
- POST /api/v2/triggers/preview  (Bearer auth, ApiResponse wrapper)
- POST /api/v2/triggers/dispatch (Bearer auth, ApiResponse wrapper, single attempt only)

Exit codes:
- 0: success (note: catalog/devices with v2_enabled=false still exit 0 with stderr warning)
- 1: transport / auth / JSON / non-409/503 HTTP or API error
- 2: local input / configuration / missing confirmation_fingerprint error (0 HTTP calls)
- 3: HTTP 409 conflict (e.g. V2_TRIGGER_CONFIRMATION_DRIFT / V2_TRIGGER_IDEMPOTENCY_CONFLICT)
- 4: HTTP 503 disabled/unavailable (e.g. V2_TRIGGER_DISABLED)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3
EXIT_DISABLED = 4

REDACTED = "***REDACTED***"
_DEFAULT_TIMEOUT_SECONDS = 30.0
_MAX_ERROR_BODY_BYTES = 4096

_SENSITIVE_KEY_MARKERS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "authorization",
    "credential",
    "api_key",
    "private_key",
)
_BEARER_HEADER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_AUTH_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|access_token|refresh_token|authorization|secret|api_key|private_key)"
    r"\s*[:=]\s*(['\"]?)[^'\"\s,;}]+\2"
)


class CliError(Exception):
    """Structured error rendered to stderr without exposing credentials."""

    def __init__(
        self,
        exit_code: int,
        code: str,
        message: str,
        *,
        status: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code
        self.message = message
        self.status = status
        self.extra = dict(extra) if extra else {}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent urllib from following redirects (avoids Bearer leakage or POST->GET)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    # Intentionally omits HTTPCookieProcessor so requests never carry cookies.
    return urllib.request.build_opener(_NoRedirectHandler())


def _is_sensitive_key(key: str) -> bool:
    low = key.strip().lower()
    return any(marker in low for marker in _SENSITIVE_KEY_MARKERS)


def _scrub_text(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, REDACTED)
    cleaned = _BEARER_HEADER_RE.sub(f"Bearer {REDACTED}", cleaned)
    cleaned = _AUTH_KV_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", cleaned)
    return cleaned


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_sensitive_key(key_text):
                out[key_text] = REDACTED
            else:
                out[key_text] = _redact(item, secrets)
        return out
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    if isinstance(value, str):
        return _scrub_text(value, secrets)
    return value


def _write_json(stream: Any, payload: Any) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _emit_error(err: CliError, secrets: tuple[str, ...]) -> None:
    body: dict[str, Any] = {
        "code": _scrub_text(err.code, secrets),
        "message": _scrub_text(err.message, secrets),
    }
    if err.status is not None:
        body["status"] = err.status
    if err.extra:
        body.update(_redact(err.extra, secrets))
    _write_json(sys.stderr, {"error": body})


def _validate_base_url(raw: str) -> str:
    base = raw.strip().rstrip("/")
    if not base:
        raise CliError(
            EXIT_USAGE,
            "MISSING_BASE_URL",
            "STP_BASE_URL environment variable or --base-url is required",
        )
    if any(ch in base for ch in ("\r", "\n")):
        raise CliError(
            EXIT_USAGE,
            "INVALID_BASE_URL",
            "STP_BASE_URL must not contain control characters",
        )
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CliError(
            EXIT_USAGE,
            "INVALID_BASE_URL",
            "STP_BASE_URL must be a valid http:// or https:// origin",
        )
    if parsed.username is not None or parsed.password is not None:
        raise CliError(
            EXIT_USAGE,
            "BASE_URL_USERINFO_FORBIDDEN",
            "STP_BASE_URL must not embed username or password credentials",
        )
    if parsed.query or parsed.fragment:
        raise CliError(
            EXIT_USAGE,
            "INVALID_BASE_URL",
            "STP_BASE_URL must not contain query parameters or fragments",
        )
    return base


def _resolve_timeout(raw: float | None) -> float:
    if raw is not None:
        value = float(raw)
    else:
        env_raw = os.environ.get("STP_TIMEOUT_SECONDS", "").strip()
        if not env_raw:
            return _DEFAULT_TIMEOUT_SECONDS
        try:
            value = float(env_raw)
        except ValueError as exc:
            raise CliError(
                EXIT_USAGE,
                "INVALID_TIMEOUT",
                "STP_TIMEOUT_SECONDS must be a positive number",
            ) from exc
    if value <= 0:
        raise CliError(
            EXIT_USAGE,
            "INVALID_TIMEOUT",
            "timeout must be greater than 0",
        )
    return value


def _split_multi_values(raw_values: list[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_values or []:
        for part in str(raw).split(","):
            token = part.strip()
            if token and token not in seen:
                seen.add(token)
                result.append(token)
    return result


def _parse_device_ids(raw_values: list[str] | None) -> list[str]:
    ids: list[str] = []
    for token in _split_multi_values(raw_values):
        try:
            num = int(token)
        except ValueError as exc:
            raise CliError(
                EXIT_USAGE,
                "INVALID_DEVICE_ID",
                f"device_ids entries must be positive integers (got {token!r})",
            ) from exc
        if num <= 0:
            raise CliError(
                EXIT_USAGE,
                "INVALID_DEVICE_ID",
                f"device_ids entries must be positive integers (got {token!r})",
            )
        ids.append(str(num))
    return ids


def _read_json_object(source: str) -> dict[str, Any]:
    try:
        if source == "-":
            raw_text = sys.stdin.read()
        else:
            with open(source, encoding="utf-8") as fh:
                raw_text = fh.read()
    except OSError as exc:
        raise CliError(
            EXIT_USAGE,
            "PAYLOAD_READ_FAILED",
            f"failed to read payload source: {type(exc).__name__}",
        ) from exc
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CliError(
            EXIT_USAGE,
            "INVALID_JSON_PAYLOAD",
            f"payload must be valid JSON (line {exc.lineno}, column {exc.colno})",
        ) from exc
    if not isinstance(parsed, dict):
        raise CliError(
            EXIT_USAGE,
            "INVALID_JSON_PAYLOAD",
            "payload root must be a JSON object",
        )
    return parsed


def _parse_http_error(
    status: int,
    raw_body: bytes,
    secrets: tuple[str, ...],
    *,
    is_dispatch: bool = False,
) -> CliError:
    code = f"HTTP_{status}"
    message = f"request failed with HTTP {status}"
    extra: dict[str, Any] = {}

    text = raw_body[:_MAX_ERROR_BODY_BYTES].decode("utf-8", errors="replace").strip()
    if text:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            detail = parsed.get("detail")
            api_error = parsed.get("error")
            if isinstance(detail, dict):
                if isinstance(detail.get("code"), str) and detail["code"].strip():
                    code = detail["code"].strip()
                if isinstance(detail.get("message"), str) and detail["message"].strip():
                    message = detail["message"].strip()
                for key, val in detail.items():
                    if key in ("code", "message"):
                        continue
                    # Never echo a new confirmation_fingerprint on 409 conflict.
                    if status == 409 and key == "confirmation_fingerprint":
                        continue
                    extra[str(key)] = val
            elif isinstance(api_error, dict):
                if isinstance(api_error.get("code"), str) and api_error["code"].strip():
                    code = api_error["code"].strip()
                if (
                    isinstance(api_error.get("message"), str)
                    and api_error["message"].strip()
                ):
                    message = api_error["message"].strip()
            elif isinstance(detail, str) and detail.strip():
                message = detail.strip()
            elif detail is not None:
                extra["detail"] = detail
        else:
            message = text[:512]

    message = _scrub_text(message, secrets)
    code = _scrub_text(code, secrets)

    if status == 409:
        if code == "V2_TRIGGER_CONFIRMATION_DRIFT":
            extra.setdefault("requires_preview", True)
            extra["action"] = "abort_and_repreview"
            extra["retry_performed"] = False
            message = (
                f"{message}; aborting without retry — re-run preview and obtain "
                "fresh operator confirmation before dispatching again"
            )
        elif code == "V2_TRIGGER_IDEMPOTENCY_CONFLICT":
            extra.setdefault("requires_preview", True)
            extra["action"] = "abort_repreview_and_use_new_idempotency_key"
            extra["retry_performed"] = False
        elif is_dispatch:
            extra.setdefault("requires_preview", True)
            extra["action"] = "abort_and_repreview"
            extra["retry_performed"] = False
        return CliError(EXIT_CONFLICT, code, message, status=status, extra=extra)

    if status == 503:
        if code == "V2_TRIGGER_DISABLED":
            extra["action"] = "abort_v2_disabled"
        extra["retry_performed"] = False
        return CliError(EXIT_DISABLED, code, message, status=status, extra=extra)

    return CliError(EXIT_ERROR, code, message, status=status, extra=extra)


def _send_once(
    opener: urllib.request.OpenerDirector,
    req: urllib.request.Request,
    *,
    timeout: float,
    secrets: tuple[str, ...],
    is_dispatch: bool = False,
) -> Any:
    """Execute exactly one HTTP request with zero automatic retries."""
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_body = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read()
        except Exception:
            err_body = b""
        raise _parse_http_error(
            int(exc.code),
            err_body,
            secrets,
            is_dispatch=is_dispatch,
        ) from None
    except urllib.error.URLError as exc:
        reason = _scrub_text(str(exc.reason), secrets)
        raise CliError(
            EXIT_ERROR,
            "NETWORK_ERROR",
            f"request failed: {reason}",
            extra={"retry_performed": False},
        ) from None
    except OSError as exc:
        raise CliError(
            EXIT_ERROR,
            "NETWORK_ERROR",
            f"request failed: {_scrub_text(type(exc).__name__, secrets)}",
            extra={"retry_performed": False},
        ) from None

    try:
        return json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError(
            EXIT_ERROR,
            "INVALID_RESPONSE_JSON",
            f"server returned non-JSON response ({type(exc).__name__})",
        ) from None


def _obtain_bearer_token(
    opener: urllib.request.OpenerDirector,
    *,
    base_url: str,
    timeout: float,
) -> tuple[str, tuple[str, ...]]:
    env_token = os.environ.get("STP_BEARER_TOKEN", "").strip()
    if env_token:
        if any(ch in env_token for ch in ("\r", "\n")):
            raise CliError(
                EXIT_USAGE,
                "INVALID_BEARER_TOKEN",
                "STP_BEARER_TOKEN must not contain newline characters",
            )
        return env_token, (env_token,)

    username = os.environ.get("STP_USERNAME", "").strip()
    password = os.environ.get("STP_PASSWORD", "")
    if not username or not password:
        raise CliError(
            EXIT_USAGE,
            "MISSING_CREDENTIALS",
            "set STP_BEARER_TOKEN or both STP_USERNAME and STP_PASSWORD",
        )
    secrets = (password,)
    form_body = urllib.parse.urlencode(
        {"username": username, "password": password}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/api/v1/auth/token",
        data=form_body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    parsed = _send_once(opener, req, timeout=timeout, secrets=secrets)
    if not isinstance(parsed, dict):
        raise CliError(
            EXIT_ERROR,
            "INVALID_TOKEN_RESPONSE",
            "auth/token returned a non-object JSON payload",
        )
    access_token = parsed.get("access_token")
    refresh_token = parsed.get("refresh_token")
    extra_secrets: list[str] = [password]
    if isinstance(refresh_token, str) and refresh_token:
        extra_secrets.append(refresh_token)
    if (
        not isinstance(access_token, str)
        or not access_token.strip()
        or any(ch in access_token for ch in ("\r", "\n"))
    ):
        raise CliError(
            EXIT_ERROR,
            "INVALID_TOKEN_RESPONSE",
            "auth/token response did not contain a valid access_token",
        )
    token = access_token.strip()
    extra_secrets.append(token)
    return token, tuple(extra_secrets)


def _call_trigger_api(
    opener: urllib.request.OpenerDirector,
    *,
    base_url: str,
    method: str,
    path: str,
    token: str,
    timeout: float,
    secrets: tuple[str, ...],
    query: list[tuple[str, str]] | None = None,
    payload: dict[str, Any] | None = None,
    is_dispatch: bool = False,
) -> Any:
    url = f"{base_url}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query, doseq=True)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    envelope = _send_once(
        opener,
        req,
        timeout=timeout,
        secrets=secrets,
        is_dispatch=is_dispatch,
    )
    if not isinstance(envelope, dict) or ("data" not in envelope and "error" not in envelope):
        raise CliError(
            EXIT_ERROR,
            "INVALID_API_ENVELOPE",
            "trigger endpoint did not return an ApiResponse envelope",
        )
    api_error = envelope.get("error")
    if api_error is not None:
        if isinstance(api_error, dict):
            code = str(api_error.get("code") or "API_ERROR")
            message = str(api_error.get("message") or "trigger API returned an error")
        else:
            code = "API_ERROR"
            message = str(api_error)
        if code == "V2_TRIGGER_CONFIRMATION_DRIFT":
            raise CliError(
                EXIT_CONFLICT,
                code,
                message,
                extra={"requires_preview": True, "retry_performed": False},
            )
        if code == "V2_TRIGGER_DISABLED":
            raise CliError(
                EXIT_DISABLED,
                code,
                message,
                extra={"action": "abort_v2_disabled", "retry_performed": False},
            )
        raise CliError(EXIT_ERROR, code, message)
    return envelope.get("data")


def _warn_if_v2_disabled(data: Any) -> None:
    if isinstance(data, dict) and data.get("v2_enabled") is False:
        sys.stderr.write(
            "[v2-trigger] WARNING: v2_enabled=false; this control-plane instance "
            "has V2 disabled — abort before calling preview or dispatch.\n"
        )


def _prepare_dispatch_payload(
    payload: dict[str, Any],
    *,
    cli_fingerprint: str | None,
    cli_idempotency_key: str | None,
) -> dict[str, Any]:
    out = dict(payload)

    raw_payload_fp = out.get("confirmation_fingerprint")
    payload_fp = ""
    if raw_payload_fp is not None:
        if not isinstance(raw_payload_fp, str):
            raise CliError(
                EXIT_USAGE,
                "INVALID_CONFIRMATION_FINGERPRINT",
                "confirmation_fingerprint in payload must be a non-empty string",
            )
        payload_fp = raw_payload_fp.strip()

    flag_fp = cli_fingerprint.strip() if cli_fingerprint is not None else None
    if cli_fingerprint is not None and not flag_fp:
        raise CliError(
            EXIT_USAGE,
            "MISSING_CONFIRMATION_FINGERPRINT",
            "--fingerprint must be non-empty",
        )
    if flag_fp and payload_fp and flag_fp != payload_fp:
        raise CliError(
            EXIT_USAGE,
            "CONFIRMATION_FINGERPRINT_CONFLICT",
            "--fingerprint conflicts with confirmation_fingerprint in payload",
        )
    resolved_fp = flag_fp or payload_fp
    if not resolved_fp:
        raise CliError(
            EXIT_USAGE,
            "MISSING_CONFIRMATION_FINGERPRINT",
            "dispatch requires --fingerprint or a non-empty confirmation_fingerprint in payload",
        )
    out["confirmation_fingerprint"] = resolved_fp

    if cli_idempotency_key is not None:
        flag_key = cli_idempotency_key.strip()
        if not flag_key:
            raise CliError(
                EXIT_USAGE,
                "INVALID_IDEMPOTENCY_KEY",
                "--idempotency-key must be non-empty when provided",
            )
        raw_payload_key = out.get("idempotency_key")
        if raw_payload_key is not None:
            if not isinstance(raw_payload_key, str):
                raise CliError(
                    EXIT_USAGE,
                    "INVALID_IDEMPOTENCY_KEY",
                    "idempotency_key in payload must be a string",
                )
            if raw_payload_key.strip() and raw_payload_key.strip() != flag_key:
                raise CliError(
                    EXIT_USAGE,
                    "IDEMPOTENCY_KEY_CONFLICT",
                    "--idempotency-key conflicts with idempotency_key in payload",
                )
        out["idempotency_key"] = flag_key

    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v2_trigger.py",
        description="Zero-dependency stdlib CLI for /api/v2/triggers/*",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Control-plane base URL (defaults to STP_BASE_URL env var)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="HTTP timeout in seconds (defaults to STP_TIMEOUT_SECONDS or 30)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("catalog", help="GET /api/v2/triggers/catalog")

    p_devices = sub.add_parser("devices", help="GET /api/v2/triggers/devices")
    p_devices.add_argument(
        "--device-ids",
        action="append",
        default=None,
        help="Filter by device IDs (repeatable or comma-separated)",
    )
    p_devices.add_argument(
        "--serials",
        action="append",
        default=None,
        help="Filter by device serials (repeatable or comma-separated)",
    )
    p_devices.add_argument(
        "--platform",
        default=None,
        help="Filter by device platform",
    )
    p_devices.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum devices to return (1-200)",
    )

    p_preview = sub.add_parser("preview", help="POST /api/v2/triggers/preview")
    p_preview.add_argument(
        "--payload",
        default="-",
        help="Path to JSON payload file, or '-' for stdin (default: '-')",
    )

    p_dispatch = sub.add_parser("dispatch", help="POST /api/v2/triggers/dispatch")
    p_dispatch.add_argument(
        "--payload",
        default="-",
        help="Path to JSON payload file, or '-' for stdin (default: '-')",
    )
    p_dispatch.add_argument(
        "--fingerprint",
        default=None,
        help="Immutable confirmation_fingerprint from preview",
    )
    p_dispatch.add_argument(
        "--idempotency-key",
        default=None,
        help="Optional user-scoped idempotency key (24h window)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    secrets: tuple[str, ...] = ()
    # Capture env secrets early for error scrubbing without exposing them.
    env_pw = os.environ.get("STP_PASSWORD", "")
    env_tok = os.environ.get("STP_BEARER_TOKEN", "").strip()
    secrets = tuple(s for s in (env_pw, env_tok) if s)

    try:
        base_raw = args.base_url if args.base_url is not None else os.environ.get("STP_BASE_URL", "")
        base_url = _validate_base_url(base_raw)
        timeout = _resolve_timeout(args.timeout)

        # Validate local command inputs BEFORE requesting a token or making any HTTP call.
        query: list[tuple[str, str]] | None = None
        payload: dict[str, Any] | None = None
        if args.command == "devices":
            query = []
            for did in _parse_device_ids(args.device_ids):
                query.append(("device_ids", did))
            for serial in _split_multi_values(args.serials):
                query.append(("serials", serial))
            if args.platform is not None and args.platform.strip():
                query.append(("platform", args.platform.strip()))
            if args.limit is not None:
                if args.limit < 1 or args.limit > 200:
                    raise CliError(
                        EXIT_USAGE,
                        "INVALID_LIMIT",
                        "--limit must be between 1 and 200",
                    )
                query.append(("limit", str(args.limit)))
        elif args.command == "preview":
            payload = _read_json_object(args.payload)
        elif args.command == "dispatch":
            raw_payload = _read_json_object(args.payload)
            payload = _prepare_dispatch_payload(
                raw_payload,
                cli_fingerprint=args.fingerprint,
                cli_idempotency_key=args.idempotency_key,
            )

        opener = _build_opener()
        token, auth_secrets = _obtain_bearer_token(
            opener, base_url=base_url, timeout=timeout
        )
        secrets = tuple(dict.fromkeys((*secrets, *auth_secrets)))

        if args.command == "catalog":
            data = _call_trigger_api(
                opener,
                base_url=base_url,
                method="GET",
                path="/api/v2/triggers/catalog",
                token=token,
                timeout=timeout,
                secrets=secrets,
            )
            _warn_if_v2_disabled(data)
        elif args.command == "devices":
            data = _call_trigger_api(
                opener,
                base_url=base_url,
                method="GET",
                path="/api/v2/triggers/devices",
                token=token,
                timeout=timeout,
                secrets=secrets,
                query=query,
            )
            _warn_if_v2_disabled(data)
        elif args.command == "preview":
            data = _call_trigger_api(
                opener,
                base_url=base_url,
                method="POST",
                path="/api/v2/triggers/preview",
                token=token,
                timeout=timeout,
                secrets=secrets,
                payload=payload,
            )
        elif args.command == "dispatch":
            data = _call_trigger_api(
                opener,
                base_url=base_url,
                method="POST",
                path="/api/v2/triggers/dispatch",
                token=token,
                timeout=timeout,
                secrets=secrets,
                payload=payload,
                is_dispatch=True,
            )
        else:  # pragma: no cover - guarded by argparse choices
            raise CliError(EXIT_USAGE, "UNKNOWN_COMMAND", f"unknown command: {args.command}")

        _write_json(sys.stdout, _redact(data, secrets))
        return EXIT_OK
    except CliError as exc:
        _emit_error(exc, secrets)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
