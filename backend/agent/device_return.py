"""B6-U4 init checks and host debt execution; U8 remains the result authority."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import requests

from .api_client import report_init_return_check, report_return_discharge
from .adb_wrapper import AdbWrapper
from .contracts.device_return import ONBOARDED, make_disarm_result
from .operation_scheduler import OperationScheduler, PermitDenied
from .script_packages import PackageUnavailable, resolve_script_path
from .settings import get_usb_net_settings
from .usb_net_manager import UsbNetLedger, confirm_usbnet_session_settled

logger = logging.getLogger(__name__)
INIT_CHECK_CAPABILITY_KEY = "return_init_check_available"
_RETRY_SECONDS = 30 * 60
_CONTINUE_RESULTS = {"confirmed", "executed_unverified"}
_RETRY_RESULTS = {"failed", "incomplete", "not_executed", "unreported"}
_UNVERIFIED_REJECTED_RESULT = "unverified_rejected"


def registered_step(family: str, mode: str, extra_params: dict | None = None) -> dict:
    spec = ONBOARDED[family]
    step_params: dict[str, Any] = {"mode": mode}
    if isinstance(extra_params, dict):
        step_params.update(extra_params)
    return {"step_id": "return_check." + family, "action": "script:" + spec["disarm_script"],
            "version": spec["disarm_min_version"], "timeout_seconds": spec["disarm_budget_seconds"],
            "params": step_params, "_return_check": True}


def execute_registered(engine: Any, family: str, mode: str, *, with_permit: bool = True,
                       extra_params: dict | None = None) -> dict:
    """Run the frozen registration and reuse the real Engine's U8 aggregation.

    A separate accumulator prevents init facts from entering terminal results.
    The same path serves debt work after its caller has acquired the permit.
    """
    step = registered_step(family, mode, extra_params=extra_params)
    try:
        registration = engine._script_registry.resolve(step["action"].split(":", 1)[1], step["version"])
        resolve_script_path(registration)
    except Exception as exc:
        raise PackageUnavailable("package_unavailable") from exc
    engine._last_step_result = None
    if with_permit:
        engine._run_step_with_permit("init", step)
        outcome = engine._last_step_result
    else:
        outcome = engine._execute_step("init", step)
    if outcome is not None and "script package unavailable:" in (outcome.error_message or ""):
        raise PackageUnavailable("package_unavailable")
    if outcome is None:
        entry = make_disarm_result(result="not_executed", step_id=step["step_id"],
                                   reason=getattr(engine, "_last_step_error", "") or "execution_not_started")
        entry["evidence"] = {"script_name": ONBOARDED[family]["disarm_script"],
            "script_version": step["version"], "package_sha256": registration.package_sha256}
        return entry
    output = outcome.output or ""
    # Failed script steps also retain stderr (including PROGRESS) after stdout.
    # Decode the first JSON value; all interpretation stays in U8 aggregation.
    try:
        decoded, _ = json.JSONDecoder().raw_decode(output.lstrip())
        if isinstance(decoded, dict):
            output = json.dumps(decoded)
    except (ValueError, TypeError):
        pass
    terminal_results = engine._disarm_results
    try:
        engine._disarm_results = {}
        engine._record_disarm_for_step(step, started=True, success=outcome.success,
            exit_code=outcome.exit_code, output=output, error_message=outcome.error_message)
        entry = dict(engine._disarm_results[family])
    finally:
        engine._disarm_results = terminal_results
    evidence = dict(entry.get("evidence") or {})
    evidence.update(script_name=ONBOARDED[family]["disarm_script"], script_version=step["version"],
                    package_sha256=registration.package_sha256)
    entry["evidence"] = evidence
    return entry


def _is_transient_readback_failure(entry: dict) -> bool:
    """Return True when disarm failed strictly due to a transient readback glitch."""
    if entry.get("result") != "failed":
        return False
    evidence = entry.get("evidence")
    if not isinstance(evidence, dict):
        return False
    return (
        evidence.get("readback") == "readback_failed"
        and evidence.get("kind") == "transient"
    )


_USBNET_MANUAL_PRESERVE_BLOCK_SCRIPTS = frozenset({
    "flash_firmware",
    "flash_firmware_unisoc",
    "flash_preflight",
    "setup_network",
    "connect_wifi",
    "teardown_network",
})


def _step_script_name(step: Any) -> str:
    if not isinstance(step, dict):
        return ""
    action = str(step.get("action") or "").strip()
    if action.startswith("script:"):
        return action.split(":", 1)[1].strip()
    return str(step.get("script_name") or "").strip()


def _should_preserve_manual_usbnet_on_init_check(engine: Any) -> tuple[bool, Any]:
    """Return ``(True, session_id)`` when ``init`` return-check must preserve an active manual ``usb_net`` session.

    Preserves ONLY in two ADR-0066 D3.4/D4.4 scenarios:
    1. Compatible Plan explicitly reusing an ``ACTIVE`` manual ``usb_net`` session
       (control plane delivered ``network_session`` with ``resource_type='usb_net'``,
       ``source='manual'``, ``reused_manual=True``).
    2. Non-network, non-flash Plan (``network_session is None`` and lifecycle has zero
       flash/network steps) admitted on a device whose local ``UsbNetLedger`` holds
       exclusively ``ACTIVE`` ``source='manual'`` entry(ies) with ``auto_heal_enabled=True``.

    Never skips for ``source='job'`` sessions, flash plans, wifi/network plans without
    ``reused_manual=True``, or any non-ACTIVE / non-manual ledger residue.
    """
    net_sess = getattr(engine, "_network_session", None)
    if isinstance(net_sess, dict):
        if (
            net_sess.get("resource_type") == "usb_net"
            and net_sess.get("source") == "manual"
            and bool(net_sess.get("reused_manual"))
        ):
            return True, net_sess.get("session_id")
        return False, None

    lifecycle_steps = getattr(engine, "_current_lifecycle_steps", None)
    if lifecycle_steps is None:
        return False, None
    for step in lifecycle_steps:
        if isinstance(step, dict) and step.get("enabled") is False:
            continue
        name = _step_script_name(step)
        if name in _USBNET_MANUAL_PRESERVE_BLOCK_SCRIPTS or name.startswith("flash_"):
            return False, None

    serial = getattr(engine, "_serial", "") or ""
    if not serial:
        return False, None
    try:
        ledger = UsbNetLedger()
        if not ledger.path.exists():
            return False, None
        rows = ledger.get_by_serial(serial)
    except Exception:
        return False, None
    if rows and all(
        isinstance(r, dict)
        and r.get("source") == "manual"
        and r.get("status") == "ACTIVE"
        and r.get("auto_heal_enabled") is True
        for r in rows
    ):
        return True, rows[0].get("session_id")
    return False, None


def run_init_checks(engine: Any, result_type: Callable):
    for family, spec in ONBOARDED.items():
        if isinstance(spec, dict) and spec.get("init_check_enabled") is False:
            continue
        step_id = "return_check." + family
        executions = []
        entry = None
        success = False
        error_message = None
        exit_code = None
        trace_output = None
        engine._report_step_trace_mq(step_id, "init", "STARTED", "RUNNING")
        try:
            if family == "usb_net":
                preserve_manual, manual_sid = _should_preserve_manual_usbnet_on_init_check(engine)
                if preserve_manual:
                    success = True
                    exit_code = 0
                    skip_payload: dict[str, Any] = {
                        "skipped": True,
                        "reason": "preserve_manual_usb_net",
                    }
                    if manual_sid is not None:
                        skip_payload["session_id"] = manual_sid
                    trace_output = json.dumps(skip_payload)
                    continue
            try:
                entry = execute_registered(engine, family, "probe")
                executions.append({"mode": "probe", "entry": dict(entry)})
                if entry["result"] not in {"confirmed", "incomplete", "not_executed"}:
                    entry = execute_registered(engine, family, "disarm")
                    executions.append({"mode": "disarm", "entry": dict(entry)})
                    if _is_transient_readback_failure(entry):
                        logger.warning("init_return_check_transient_retry family=%s", family)
                        entry = execute_registered(engine, family, "disarm")
                        executions.append({"mode": "disarm", "entry": dict(entry)})
            except PackageUnavailable:
                if (
                    family == "usb_net"
                    and not get_usb_net_settings().stp_usb_net_enabled
                    and not UsbNetLedger().get_by_serial(getattr(engine, "_serial", ""))
                ):
                    success = True
                    trace_output = json.dumps({"skipped": True, "reason": "usb_net_disabled"})
                    continue
                error_message, exit_code = "package_unavailable", 2
                return result_type(success=False, exit_code=2, error_message="package_unavailable")
            entry["source"] = "init_check"
            local_db = getattr(engine, "_local_db", None)
            supported = local_db is not None and local_db.get_state(INIT_CHECK_CAPABILITY_KEY) == "1"
            if supported and engine._api_url:
                try:
                    try:
                        report_init_return_check(engine._api_url, engine._run_id, engine._fencing_token, {family: entry})
                    except requests.HTTPError as exc:
                        payload = exc.response.json() if exc.response is not None else {}
                        details = payload.get("detail", {}) if isinstance(payload, dict) else {}
                        violations = details.get("violations", []) if isinstance(details, dict) else []
                        rejected = exc.response is not None and exc.response.status_code == 422 and any(
                            v.get("family") == family for v in violations)
                        if entry["result"] != "confirmed" or not rejected:
                            raise
                        entry = {**entry, "result": "executed_unverified", "reason": "init_check_unverified_by_server"}
                        report_init_return_check(engine._api_url, engine._run_id, engine._fencing_token, {family: entry})
                except (requests.RequestException, ValueError) as exc:
                    if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 409:
                        engine.mark_lease_lost_for_disarm()
                    error_message, exit_code = "init_check_unreported", 1
                    return result_type(success=False, exit_code=1, error_message="init_check_unreported")
            trace_output = json.dumps(entry)
            success = entry["result"] in _CONTINUE_RESULTS
            exit_code = 0 if success else entry.get("exit_code")
            if not success:
                error_message = "init_return_check:" + entry["result"]
                return result_type(success=False, exit_code=1, error_message=error_message)
        finally:
            terminal = "COMPLETED" if success else "FAILED"
            engine._report_step_trace_mq(step_id, "init", terminal, terminal,
                output=trace_output, error_message=error_message,
                exit_code=exit_code, metadata={"executions": executions})
    return result_type(success=True)


@dataclass
class _Debt:
    device_id: int
    serial: str
    token: str
    families: list[str]
    usbnet_sessions: list[dict] = field(default_factory=list)
    attempts: dict[str, tuple[float, str]] = field(default_factory=dict)
    attempt_epochs: dict[str, int] = field(default_factory=dict)
    attempt_policies: dict[str, tuple[str, str, str, str]] = field(default_factory=dict)
    connection_epoch: int = -1


class ReturnDebtConsumer:
    """Heartbeat-owned, serialized work queue; no work without a server debt."""

    def __init__(self, *, api_url: str, adb_path: str, script_registry: Any, local_db: Any,
                 get_scheduler: Callable, is_active: Callable, engine_factory: Callable,
                 clock: Callable = time.monotonic,
                 launch: Callable | None = None):
        self.api_url, self.adb_path = api_url, adb_path
        self.registry, self.local_db = script_registry, local_db
        self.get_scheduler, self.is_active, self.clock = get_scheduler, is_active, clock
        self.engine_factory = engine_factory
        self.launch = launch or (lambda fn: threading.Thread(target=fn, name="return-debts", daemon=True).start())
        self._lock = threading.Lock()
        self._debts: dict[int, _Debt] = {}
        self._online: set[str] = set()
        self._epochs: dict[str, int] = {}
        self._rejected: set[tuple[int, str]] = set()
        self._unsupported_family_warned: set[tuple[int, str, str]] = set()
        self._pending: list[tuple[_Debt, list[str]]] = []
        self._inflight: set[int] = set()
        self._running = False

    def receive(self, response: dict | None, devices: list[dict]) -> None:
        online = {d["serial"] for d in devices if d.get("adb_connected") is True}
        with self._lock:
            for serial in online - self._online:
                self._epochs[serial] = self._epochs.get(serial, 0) + 1
            self._online = online
            if not isinstance(response, dict):
                return
            self.local_db.set_state(INIT_CHECK_CAPABILITY_KEY, "1" if response.get("return_init_check_available") is True else "0")
            rows = response.get("return_debts")
            if not isinstance(rows, list):
                self._debts.clear()
                return
            current: dict[int, _Debt] = {}
            unsupported_warnings: list[tuple[int, str, str]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                did, serial, token = row.get("device_id"), row.get("serial"), row.get("fencing_token")
                if type(did) is not int or not isinstance(serial, str) or not isinstance(token, str) or not token:
                    continue
                token_digest = self._token_digest(token)
                if (did, token_digest) in self._rejected:
                    continue
                raw_families = row.get("families")
                families: list[str] = []
                if isinstance(raw_families, list):
                    for family in raw_families:
                        if isinstance(family, str) and family in ONBOARDED:
                            families.append(family)
                        else:
                            family_key = family if isinstance(family, str) else repr(family)
                            warn_key = (did, token_digest, family_key)
                            if warn_key not in self._unsupported_family_warned:
                                self._unsupported_family_warned.add(warn_key)
                                unsupported_warnings.append((did, serial, family_key))
                raw_usbnet_sessions = row.get("usbnet_sessions")
                usbnet_sessions = (
                    [dict(s) for s in raw_usbnet_sessions if isinstance(s, dict)]
                    if isinstance(raw_usbnet_sessions, list) else []
                )
                prior = self._debts.get(did)
                debt = prior if prior and prior.token == token and prior.serial == serial else _Debt(did, serial, token, families)
                debt.families = families
                debt.usbnet_sessions = usbnet_sessions
                current[did] = debt
            self._debts = current
        for did, serial, family_key in unsupported_warnings:
            logger.warning(
                "return_debt_family_not_supported device_id=%s serial=%s family=%s",
                did,
                serial,
                family_key,
            )
        self._schedule()

    def reconnected(self, serials: list[str]) -> None:
        self._schedule(reconnected=set(serials))

    @staticmethod
    def _token_digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def _family_policy_key(self, family: str) -> tuple[str, str, str, str]:
        """Snapshot ONBOARDED version/strategy and resolved package SHA for re-evaluation."""
        spec = ONBOARDED.get(family)
        if not isinstance(spec, dict):
            return ("", "", "", "")
        script_name = str(spec.get("disarm_script") or "")
        min_version = str(spec.get("disarm_min_version") or "")
        pkg_sha = ""
        spec_sha = spec.get("package_sha256")
        if isinstance(spec_sha, str):
            pkg_sha = spec_sha
        resolve = getattr(self.registry, "resolve", None)
        if callable(resolve) and script_name and min_version:
            try:
                entry = resolve(script_name, min_version)
                entry_sha = getattr(entry, "package_sha256", None)
                if isinstance(entry_sha, str) and entry_sha:
                    pkg_sha = entry_sha
            except Exception:
                pass
        verified = spec.get("verified_device_classes")
        try:
            verified_digest = hashlib.sha256(
                json.dumps(verified or [], sort_keys=True, default=str).encode()
            ).hexdigest()
        except Exception:
            verified_digest = ""
        return (script_name, min_version, pkg_sha, verified_digest)

    def _schedule(self, *, reconnected: set[str] | None = None) -> None:
        with self._lock:
            now = self.clock()
            for debt in self._debts.values():
                if reconnected is not None and debt.serial not in reconnected:
                    continue
                if debt.serial not in self._online or debt.device_id in self._inflight:
                    continue
                # Retain a reconnect trigger while a job/permit prevents work.
                # Repeated recovery callbacks in one connection epoch coalesce.
                current_epoch = self._epochs.get(debt.serial, 0)
                reconnect = debt.connection_epoch != current_epoch
                due: list[str] = []
                for f in debt.families:
                    attempt = debt.attempts.get(f)
                    if attempt is None or reconnect or debt.attempt_epochs.get(f) != current_epoch:
                        due.append(f)
                        continue
                    prev_ts, prev_result = attempt
                    if prev_result in (_UNVERIFIED_REJECTED_RESULT, "executed_unverified"):
                        if debt.attempt_policies.get(f) != self._family_policy_key(f):
                            due.append(f)
                    elif prev_result in _RETRY_RESULTS and now - prev_ts >= _RETRY_SECONDS:
                        due.append(f)
                if due:
                    self._inflight.add(debt.device_id)
                    self._pending.append((debt, due))
            start = bool(self._pending) and not self._running
            if start:
                self._running = True
        if start:
            self.launch(self._drain)

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._running = False
                    return
                debt, families = self._pending.pop(0)
            try:
                self._execute(debt, families)
            except Exception:
                logger.exception("return_debt_execution_failed device_id=%s", debt.device_id)
            finally:
                with self._lock:
                    self._inflight.discard(debt.device_id)

    def _execute(self, debt: _Debt, families: list[str]) -> None:
        scheduler = self.get_scheduler()
        if not isinstance(scheduler, OperationScheduler) or self.is_active(debt.device_id):
            logger.debug(
                "return_debt_skipped_unavailable_or_active device_id=%s has_scheduler=%s",
                debt.device_id,
                isinstance(scheduler, OperationScheduler),
            )
            return
        try:
            permit = scheduler.acquire(debt.device_id, timeout=0)
        except PermitDenied:
            logger.info("return_debt_permit_denied device_id=%s", debt.device_id)
            return
        with permit:
            if self.is_active(debt.device_id):
                logger.info("return_debt_aborted_device_became_active device_id=%s", debt.device_id)
                return
            engine = self.engine_factory(AdbWrapper(self.adb_path), debt.serial, 0,
                script_registry=self.registry, nfs_root="", device_id=debt.device_id,
                operation_scheduler=scheduler)
            for family in families:
                if self.is_active(debt.device_id):
                    return
                with self._lock:
                    if self._debts.get(debt.device_id) is not debt:
                        return
                    debt.connection_epoch = self._epochs.get(debt.serial, 0)
                    debt.attempt_epochs[family] = debt.connection_epoch
                    debt.attempt_policies[family] = self._family_policy_key(family)
                    debt.attempts[family] = (self.clock(), "unreported")
                try:
                    extra_params: dict | None = None
                    usbnet_ledger: UsbNetLedger | None = None
                    usbnet_discharged_keys: list[tuple[int, int]] = []
                    if family == "usb_net":
                        # ADR-0066 D5.5: revoke self-heal eligibility BEFORE dual-side cleanup.
                        usbnet_ledger = UsbNetLedger()
                        tracked = usbnet_ledger.mark_releasing(serial=debt.serial)
                        sessions = list(debt.usbnet_sessions)
                        seen_ids = {s.get("session_id") for s in sessions if s.get("session_id") is not None}
                        for row in tracked:
                            if row.get("session_id") not in seen_ids:
                                sessions.append({
                                    "session_id": row.get("session_id"),
                                    "generation": row.get("generation"),
                                    "usb_devpath": row.get("usb_devpath"),
                                })
                        for s_item in sessions:
                            if s_item.get("session_id") is not None and s_item.get("generation") is not None:
                                try:
                                    usbnet_discharged_keys.append((int(s_item["session_id"]), int(s_item["generation"])))
                                except (TypeError, ValueError):
                                    pass
                        if sessions:
                            extra_params = {"usbnet_sessions": sessions}
                    entry = execute_registered(engine, family, "disarm", with_permit=False, extra_params=extra_params)
                    if _is_transient_readback_failure(entry):
                        if self.is_active(debt.device_id):
                            logger.info(
                                "return_debt_retry_aborted_active device_id=%s family=%s",
                                debt.device_id, family,
                            )
                            return
                        with self._lock:
                            if self._debts.get(debt.device_id) is not debt or family not in debt.families:
                                logger.info(
                                    "return_debt_retry_aborted_stale device_id=%s family=%s",
                                    debt.device_id, family,
                                )
                                return
                        logger.warning(
                            "return_debt_transient_retry device_id=%s family=%s",
                            debt.device_id, family,
                        )
                        entry = execute_registered(engine, family, "disarm", with_permit=False, extra_params=extra_params)
                    report_return_discharge(self.api_url, debt.device_id, debt.token, {family: entry})
                    value = entry["result"]
                    if usbnet_ledger is not None and value in _CONTINUE_RESULTS:
                        for sid_i, gen_i in usbnet_discharged_keys:
                            confirm_usbnet_session_settled(
                                usbnet_ledger,
                                session_id=sid_i,
                                generation=gen_i,
                                serial=debt.serial,
                                require_local_confirmed=False,
                            )
                    logger.info(
                        "return_debt_discharged_attempt device_id=%s family=%s result=%s",
                        debt.device_id, family, value,
                    )
                except requests.HTTPError as exc:
                    status = exc.response.status_code if exc.response is not None else None
                    if status == 409:
                        logger.info(
                            "return_debt_token_rejected device_id=%s family=%s status=409",
                            debt.device_id, family,
                        )
                        with self._lock:
                            self._rejected.add((debt.device_id, self._token_digest(debt.token)))
                            if self._debts.get(debt.device_id) is debt:
                                del self._debts[debt.device_id]
                        return
                    if status == 422:
                        value = _UNVERIFIED_REJECTED_RESULT
                        logger.error(
                            "return_debt_discharge_unverified_stalled device_id=%s family=%s status=422",
                            debt.device_id, family,
                        )
                    else:
                        value = "unreported"
                        logger.warning(
                            "return_debt_report_http_error device_id=%s family=%s status=%s mapped=%s",
                            debt.device_id, family, status, value,
                        )
                except (requests.RequestException, PackageUnavailable) as exc:
                    value = "unreported"
                    logger.warning(
                        "return_debt_report_deferred device_id=%s family=%s error=%s retry_after_s=%s",
                        debt.device_id, family, exc, _RETRY_SECONDS,
                    )
                with self._lock:
                    debt.attempts[family] = (self.clock(), value)
