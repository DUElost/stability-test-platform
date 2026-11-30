"""Agent 侧兼容补跑原件供给（#4080）。

沿用 G6 轮询待办 + 回执两段式与无 symlink 隔离 temp→rename，但**不**调用
``aee_extract``：发布哈希必须与源目录字节等价（``published == src_before``）。
目的地严格落在 ``compat_reruns/.../events/``，不写 ``evidence/`` 主链。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, Optional

import requests

from .event_uploader import _state_store as _agent_state_store

try:
    from .aee.paths import (
        PathOutsideRootError,
        get_aee_nfs_root,
        resolve_path_under_aee_local,
    )
    from .contracts.evidence_layout import (
        EvidenceLayoutError,
        assert_no_symlinks,
        copytree_no_symlinks,
        dir_sha256_and_size,
        safe_rmtree_no_follow,
    )
except ImportError:  # pragma: no cover
    from agent.aee.paths import (
        PathOutsideRootError,
        get_aee_nfs_root,
        resolve_path_under_aee_local,
    )
    from agent.contracts.evidence_layout import (
        EvidenceLayoutError,
        assert_no_symlinks,
        copytree_no_symlinks,
        dir_sha256_and_size,
        safe_rmtree_no_follow,
    )

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 5
_MAX_CONCURRENT = 2
_POLL_INTERVAL = 30.0
_RETRY_BACKOFF_SECONDS = (60.0, 120.0, 240.0, 480.0)
_ATTEMPTS_STATE_PREFIX = "compat_supply_attempts:"


def _enabled() -> bool:
    raw = os.getenv("STP_DEVICE_LOG_EVENT_ENABLED")
    if raw is None or raw.strip() == "":
        return True
    return raw.strip().lower() in ("1", "true", "yes")


def _monotonic() -> float:
    return time.monotonic()


def _attempts_key(supply_id: int) -> str:
    return f"{_ATTEMPTS_STATE_PREFIX}{int(supply_id)}"


def _durable_get(supply_id: int) -> Optional[int]:
    try:
        store = _agent_state_store()
        if store is None:
            return None
        raw = store.get_state(_attempts_key(supply_id), "")
    except Exception:
        logger.warning(
            "compat_supply_attempts_state_read_failed supply=%d", supply_id,
            exc_info=True,
        )
        return None
    if not raw.strip():
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def _durable_set(supply_id: int, attempts: int) -> None:
    try:
        store = _agent_state_store()
        if store is None:
            return
        store.set_state(_attempts_key(supply_id), str(int(attempts)))
    except Exception:
        logger.debug(
            "compat_supply_attempts_state_write_failed supply=%d", supply_id,
            exc_info=True,
        )


class CompatSupplyUploader:
    """进程级单例：轮询供给待办、纯字节复制、回执。"""

    _instance: Optional["CompatSupplyUploader"] = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._api_url = ""
        self._agent_secret = ""
        self._host_id = ""
        self._nfs_root = ""
        self._configured = False
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._active: set[int] = set()
        self._attempts: Dict[int, int] = {}
        self._retry_after: Dict[int, float] = {}
        self._slot = threading.Semaphore(_MAX_CONCURRENT)

    @classmethod
    def instance(cls) -> "CompatSupplyUploader":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    @classmethod
    def _reset_for_tests(cls) -> None:
        with cls._instance_lock:
            inst = cls._instance
            cls._instance = None
        if inst is not None:
            inst.stop(timeout=0.5)

    def configure(
        self,
        *,
        api_url: str,
        agent_secret: str,
        host_id: str,
        nfs_root: str = "",
        force: bool = False,
    ) -> None:
        if self._configured and not force:
            return
        self._api_url = (api_url or "").rstrip("/")
        self._agent_secret = agent_secret or ""
        self._host_id = str(host_id or "")
        if not nfs_root:
            try:
                nfs_root = str(get_aee_nfs_root())
            except RuntimeError:
                nfs_root = ""
        self._nfs_root = nfs_root or ""
        self._configured = bool(
            self._api_url and self._agent_secret and self._host_id and self._nfs_root
        )
        logger.info(
            "compat_supply_uploader_configured enabled=%s host=%s root=%s",
            _enabled(), self._host_id, self._nfs_root,
        )

    def start(self) -> None:
        if not self._configured or not _enabled():
            logger.info(
                "compat_supply_uploader_start_skipped enabled=%s configured=%s",
                _enabled(), self._configured,
            )
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._loop, name="compat-supply-uploader", daemon=True,
        )
        self._thread.start()
        logger.info("compat_supply_uploader_started")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop_evt.wait(_POLL_INTERVAL):
            try:
                self._poll_once()
            except Exception:
                logger.exception("compat_supply_uploader_poll_failed")

    def _load_attempts(self, supply_id: int, server_attempts: int) -> int:
        with self._lock:
            local = self._attempts.get(supply_id)
        durable = _durable_get(supply_id)
        candidates = [value for value in (local, durable, int(server_attempts)) if value is not None]
        return max([0, *[int(value) for value in candidates]])

    def _store_attempts(self, supply_id: int, attempts: int) -> None:
        with self._lock:
            self._attempts[supply_id] = int(attempts)
        _durable_set(supply_id, attempts)

    def _clear_attempts(self, supply_id: int) -> None:
        with self._lock:
            self._attempts.pop(supply_id, None)
        _durable_set(supply_id, 0)

    def _poll_once(self) -> None:
        if not self._configured:
            return
        response = requests.get(
            f"{self._api_url}/api/v1/agent/compat-rerun-supplies",
            params={"host_id": self._host_id, "limit": 50},
            headers={"X-Agent-Secret": self._agent_secret},
            timeout=15.0,
        )
        if response.status_code >= 400:
            logger.warning(
                "compat_supply_uploader_poll_http_failed status=%s", response.status_code,
            )
            return
        tasks = response.json().get("data", {}).get("supplies", [])
        now = _monotonic()
        for task in tasks:
            supply_id = int(task["supply_id"])
            with self._lock:
                if supply_id in self._active:
                    continue
                if now < self._retry_after.get(supply_id, 0.0):
                    continue
                self._active.add(supply_id)
            threading.Thread(
                target=self._upload_holding_slot,
                args=(task,),
                name=f"compat-supply-{supply_id}",
                daemon=True,
            ).start()

    def _upload_holding_slot(self, task: dict) -> None:
        supply_id = int(task["supply_id"])
        while not self._slot.acquire(timeout=1.0):
            if self._stop_evt.is_set():
                with self._lock:
                    self._active.discard(supply_id)
                return
        try:
            self._upload(task)
        except Exception:
            logger.exception("compat_supply_failed supply=%d", supply_id)
            self._report_failure(task, reason="agent_exception", terminal=False)
        finally:
            self._slot.release()
            with self._lock:
                self._active.discard(supply_id)

    def _copy_byte_identical(self, src: Path, dest: Path) -> tuple[str, int]:
        """纯字节等价复制：校验 published == src_before，绝不物化 .DEC。"""
        root = Path(self._nfs_root)
        temp = dest.parent / f".stp-compat-supply-tmp-{uuid.uuid4().hex}"
        try:
            src_before = dir_sha256_and_size(src)
            copytree_no_symlinks(src, temp, dest_root=root)
            if dir_sha256_and_size(temp) != src_before:
                raise EvidenceLayoutError("copy verification failed")
            assert_no_symlinks(temp)
            published = dir_sha256_and_size(temp)
            if published != src_before:
                raise EvidenceLayoutError("published hash must equal src_before")
            if dir_sha256_and_size(src) != src_before:
                raise EvidenceLayoutError("source mutated during compat supply copy")
            if os.path.lexists(dest):
                if dest.is_symlink() or not dest.is_dir():
                    raise FileExistsError(str(dest))
                dest_identity = dir_sha256_and_size(dest)
                if dest_identity != published:
                    raise FileExistsError(f"destination conflict: {dest}")
                return dest_identity
            os.rename(temp, dest)
            return published
        finally:
            safe_rmtree_no_follow(temp)

    def _upload(self, task: dict) -> None:
        supply_id = int(task["supply_id"])
        attempts = self._load_attempts(supply_id, task.get("attempts") or 0)
        if attempts >= _MAX_ATTEMPTS:
            self._report_failure(task, reason="max_attempts", terminal=True, attempts=attempts)
            return
        try:
            src = resolve_path_under_aee_local(str(task["local_path"]))
        except PathOutsideRootError:
            self._report_failure(task, reason="path_outside_root", terminal=True, attempts=attempts + 1)
            return
        if src.is_symlink() or not src.is_dir():
            self._report_failure(task, reason="source_mismatch", terminal=True, attempts=attempts + 1)
            return
        max_bytes = int(task.get("max_event_bytes") or 0)
        dest = Path(self._nfs_root) / str(task["destination_rel_path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            checksum, size = self._copy_byte_identical(src, dest)
        except EvidenceLayoutError as exc:
            reason = "symlink_rejected" if "symlink" in str(exc).lower() else "copy_failed"
            terminal = reason == "symlink_rejected"
            self._report_failure(
                task, reason=reason, terminal=terminal, attempts=attempts + 1,
            )
            return
        except FileExistsError:
            self._report_failure(
                task, reason="destination_conflict", terminal=True, attempts=attempts + 1,
            )
            return
        except OSError:
            self._report_failure(task, reason="copy_failed", terminal=False, attempts=attempts + 1)
            return
        if max_bytes > 0 and size > max_bytes:
            self._report_failure(
                task, reason="event_oversize", terminal=True, attempts=attempts + 1,
            )
            return
        attempts = attempts + 1
        self._store_attempts(supply_id, attempts)
        self._post_receipt(
            task,
            state="VERIFIED",
            checksum=checksum,
            size_bytes=size,
            attempts=attempts,
        )
        self._clear_attempts(supply_id)

    def _report_failure(
        self,
        task: dict,
        *,
        reason: str,
        terminal: bool,
        attempts: Optional[int] = None,
    ) -> None:
        supply_id = int(task["supply_id"])
        next_attempts = self._load_attempts(supply_id, task.get("attempts") or 0)
        if attempts is not None:
            next_attempts = int(attempts)
        else:
            next_attempts += 1
        self._store_attempts(supply_id, next_attempts)
        if terminal or next_attempts >= _MAX_ATTEMPTS:
            self._post_receipt(
                task, state="FAILED", attempts=next_attempts, reason=reason,
            )
            self._clear_attempts(supply_id)
            return
        index = min(max(next_attempts - 1, 0), len(_RETRY_BACKOFF_SECONDS) - 1)
        with self._lock:
            self._retry_after[supply_id] = _monotonic() + _RETRY_BACKOFF_SECONDS[index]
        self._post_receipt(
            task, state="RETRYING", attempts=next_attempts, reason=reason,
        )

    def _post_receipt(
        self,
        task: dict,
        *,
        state: str,
        attempts: int,
        checksum: Optional[str] = None,
        size_bytes: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> None:
        supply_id = int(task["supply_id"])
        payload = {
            "host_id": self._host_id,
            "dle_id": task["dle_id"],
            "destination_rel_path": task["destination_rel_path"],
            "state": state,
            "attempts": int(attempts),
            "checksum": checksum,
            "size_bytes": size_bytes,
            "reason": reason,
        }
        try:
            response = requests.post(
                f"{self._api_url}/api/v1/agent/compat-rerun-supplies/{supply_id}/receipt",
                json=payload,
                headers={"X-Agent-Secret": self._agent_secret},
                timeout=30.0,
            )
            if response.status_code >= 400:
                logger.warning(
                    "compat_supply_receipt_http_failed supply=%d status=%s body=%s",
                    supply_id, response.status_code, response.text[:300],
                )
        except requests.RequestException:
            logger.warning(
                "compat_supply_receipt_transport_failed supply=%d", supply_id,
                exc_info=True,
            )
