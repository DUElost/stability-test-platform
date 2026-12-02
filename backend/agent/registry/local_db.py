"""SQLite WAL cache for Agent-side persistence.

Tables:
  step_trace_cache      — step traces before Redis XADD; acked after confirmation
  script_cache          — local copy of the server-side script catalog
  agent_state           — key/value store for last_ack_id and other scalars
  job_terminal_outbox   — terminal-state payloads; retried until server ACKs
  log_signal_outbox     — per-job log_signal envelopes; (job_id, seq_no) idempotent key
  dle_register_outbox   — DeviceLogEvent create intents; event_id idempotent key (#1042)
  watcher_state         — per-watcher lifecycle state; supports cross-restart recovery

All writes are wrapped in transactions and protected by a threading lock.
WAL mode + FULL synchronous ensures durability without blocking readers.
"""

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class LocalDB:
    """Thread-safe SQLite WAL wrapper. Call initialize() before any other method."""

    def __init__(self) -> None:
        self._db_path: Optional[str] = None
        self._lock = threading.RLock()
        self._thread_local = threading.local()
        self._connections: Dict[int, sqlite3.Connection] = {}
        self._closed = False

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._get_conn()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def initialize(self, db_path: str) -> None:
        with self._lock:
            self._db_path = db_path
            self._closed = False
            conn = self._get_conn()
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS step_trace_cache (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id        INTEGER NOT NULL,
                step_id       TEXT    NOT NULL,
                stage         TEXT    NOT NULL,
                event_type    TEXT    NOT NULL,
                status        TEXT    NOT NULL,
                output        TEXT,
                error_message TEXT,
                original_ts   TEXT    NOT NULL,
                fencing_token TEXT    NOT NULL DEFAULT '',
                trace_event_id TEXT   NOT NULL,
                attempts      INTEGER NOT NULL DEFAULT 0,
                last_error    TEXT,
                dead_letter   INTEGER NOT NULL DEFAULT 0,
                acked         INTEGER NOT NULL DEFAULT 0,
                UNIQUE(trace_event_id)
            );
            CREATE TABLE IF NOT EXISTS script_cache (
                cache_key       TEXT    PRIMARY KEY,
                script_id       INTEGER NOT NULL,
                name            TEXT    NOT NULL,
                version         TEXT    NOT NULL,
                script_type     TEXT    NOT NULL,
                nfs_path        TEXT    NOT NULL,
                content_sha256  TEXT    NOT NULL,
                package_sha256  TEXT,
                updated_at      TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_state (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS job_terminal_outbox (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id      INTEGER NOT NULL UNIQUE,
                payload     TEXT    NOT NULL,
                created_at  TEXT    NOT NULL,
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                acked       INTEGER NOT NULL DEFAULT 0,
                dead_letter INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS log_signal_outbox (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id      INTEGER NOT NULL,
                seq_no      INTEGER NOT NULL,
                envelope    TEXT    NOT NULL,
                created_at  TEXT    NOT NULL,
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                acked       INTEGER NOT NULL DEFAULT 0,
                UNIQUE(job_id, seq_no)
            );
            CREATE INDEX IF NOT EXISTS idx_log_signal_outbox_pending
                ON log_signal_outbox(acked, id);
            CREATE TABLE IF NOT EXISTS dle_register_outbox (
                event_id    TEXT    PRIMARY KEY,
                payload     TEXT    NOT NULL,
                created_at  TEXT    NOT NULL,
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                acked       INTEGER NOT NULL DEFAULT 0,
                dead_letter INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_dle_register_outbox_pending
                ON dle_register_outbox(acked, created_at);
            CREATE TABLE IF NOT EXISTS watcher_state (
                watcher_id    TEXT    PRIMARY KEY,
                job_id        INTEGER NOT NULL,
                serial        TEXT    NOT NULL,
                host_id       TEXT    NOT NULL,
                state         TEXT    NOT NULL,
                capability    TEXT,
                started_at    TEXT    NOT NULL,
                stopped_at    TEXT,
                last_error    TEXT,
                last_seq_no   INTEGER NOT NULL DEFAULT 0,
                updated_at    TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_watcher_state_active
                ON watcher_state(state);
            CREATE TABLE IF NOT EXISTS active_job_registry (
                job_id        INTEGER PRIMARY KEY,
                device_id     INTEGER NOT NULL,
                device_serial TEXT,
                fencing_token TEXT    NOT NULL DEFAULT '',
                claimed_at    TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS job_archive (
                job_id      INTEGER PRIMARY KEY,
                nfs_uri     TEXT    NOT NULL,
                sha256      TEXT,
                size_bytes  INTEGER,
                spilled     INTEGER NOT NULL DEFAULT 0,
                archived_at TEXT    NOT NULL
            );
        """)
        self._ensure_step_trace_schema()
        self._ensure_script_cache_schema()
        self._ensure_log_signal_outbox_schema()
        self._restore_intent_signal_sequences()
        self._ensure_dle_register_outbox_schema()
        self._ensure_terminal_outbox_schema()
        self._ensure_active_job_registry_schema()
        self._ensure_segment_evidence_schema()
        self._backfill_step_trace_tokens()
        conn.commit()
        logger.info(f"LocalDB initialized: {db_path}")

    def _new_connection(self) -> sqlite3.Connection:
        if not self._db_path:
            raise RuntimeError("LocalDB is not initialized")
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _get_conn(self) -> sqlite3.Connection:
        with self._lock:
            if self._closed:
                raise RuntimeError("LocalDB is closed")
            conn = getattr(self._thread_local, "conn", None)
            if conn is None:
                conn = self._new_connection()
                self._thread_local.conn = conn
                self._connections[threading.get_ident()] = conn
            return conn

    def _ensure_script_cache_schema(self) -> None:
        """ADR-0051 Phase 2b：老库补 ``package_sha256`` 列（幂等 ALTER，与 step_trace 同套路）。"""
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(script_cache)").fetchall()
        }
        if "package_sha256" not in columns:
            self._conn.execute("ALTER TABLE script_cache ADD COLUMN package_sha256 TEXT")

    def _ensure_step_trace_schema(self) -> None:
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(step_trace_cache)").fetchall()
        }
        if "fencing_token" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache "
                "ADD COLUMN fencing_token TEXT NOT NULL DEFAULT ''"
            )
        # 审计 Agent #6: step_trace_cache 需要 attempts/last_error/dead_letter 三列以承载死信。
        # Why: 上游 step_trace_uploader 持续 5xx 时旧实现会无限重试,挤占 buffer。
        # How to apply: idempotent ALTER TABLE,与 fencing_token 同套路;get_unacked_traces 过滤 dead_letter。
        if "attempts" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache "
                "ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "last_error" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache "
                "ADD COLUMN last_error TEXT"
            )
        if "dead_letter" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache "
                "ADD COLUMN dead_letter INTEGER NOT NULL DEFAULT 0"
            )
        if "trace_event_id" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache "
                "ADD COLUMN trace_event_id TEXT NOT NULL DEFAULT ''"
            )
        # #173: 步骤退出码 + 元数据（timeout_kind 等）随 trace 上送控制面。
        if "exit_code" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache ADD COLUMN exit_code INTEGER"
            )
        if "metadata" not in columns:
            self._conn.execute(
                "ALTER TABLE step_trace_cache ADD COLUMN metadata TEXT"
            )
        self._conn.execute(
            "UPDATE step_trace_cache "
            "SET trace_event_id = 'legacy:' || id "
            "WHERE trace_event_id = ''"
        )
        self._rebuild_legacy_step_trace_unique_constraint()

    def _rebuild_legacy_step_trace_unique_constraint(self) -> None:
        """Replace the legacy per-step uniqueness with event-id uniqueness."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='step_trace_cache'"
        ).fetchone()
        table_sql = (row["sql"] if row else "") or ""
        normalized = "".join(table_sql.lower().split())
        if "unique(job_id,step_id,event_type)" not in normalized:
            return

        self._conn.executescript(
            """
            CREATE TABLE step_trace_cache_v2 (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id         INTEGER NOT NULL,
                step_id        TEXT    NOT NULL,
                stage          TEXT    NOT NULL,
                event_type     TEXT    NOT NULL,
                status         TEXT    NOT NULL,
                output         TEXT,
                error_message  TEXT,
                exit_code      INTEGER,
                metadata       TEXT,
                original_ts    TEXT    NOT NULL,
                fencing_token  TEXT    NOT NULL DEFAULT '',
                trace_event_id TEXT    NOT NULL,
                attempts       INTEGER NOT NULL DEFAULT 0,
                last_error     TEXT,
                dead_letter    INTEGER NOT NULL DEFAULT 0,
                acked          INTEGER NOT NULL DEFAULT 0,
                UNIQUE(trace_event_id)
            );
            INSERT INTO step_trace_cache_v2 (
                id, job_id, step_id, stage, event_type, status, output,
                error_message, exit_code, metadata, original_ts,
                fencing_token, trace_event_id,
                attempts, last_error, dead_letter, acked
            )
            SELECT
                id, job_id, step_id, stage, event_type, status, output,
                error_message, exit_code, metadata, original_ts,
                fencing_token, trace_event_id,
                attempts, last_error, dead_letter, acked
            FROM step_trace_cache;
            DROP TABLE step_trace_cache;
            ALTER TABLE step_trace_cache_v2 RENAME TO step_trace_cache;
            """
        )

    def _ensure_log_signal_outbox_schema(self) -> None:
        """log_signal_outbox 增列 dead_letter (#9):与 step_trace_cache 同套路。

        Why: OutboxDrainer 整批 POST 失败时只 bump_attempts,旧条目永不下台,
             长跑下 batch 名额被反复重试的死条目挤占,新 signal 推不出去。
        How to apply: idempotent ALTER + DEFAULT 0,兼容已部署 Agent;
             get_pending_log_signals 加 dead_letter=0 过滤,prune SQL 显式排除。
        """
        columns = {
            row["name"]
            for row in self._conn.execute(
                "PRAGMA table_info(log_signal_outbox)"
            ).fetchall()
        }
        if "dead_letter" not in columns:
            self._conn.execute(
                "ALTER TABLE log_signal_outbox "
                "ADD COLUMN dead_letter INTEGER NOT NULL DEFAULT 0"
            )

    def _ensure_dle_register_outbox_schema(self) -> None:
        """dle_register_outbox 增列 dead_letter（#1204）：与 log_signal_outbox 同套路。

        Why: 中心永久拒绝（403/422 等 4xx 或持续网络失败）的 create 意图只
             bump_attempts、永不下台；get_pending 按 created_at ASC LIMIT 20
             会把 batch 窗口永久占满，后续可恢复意图队首饿死。
        How to apply: idempotent ALTER + DEFAULT 0，兼容已部署 Agent；
             get_pending_dle_registers 加 dead_letter=0 过滤。
        """
        columns = {
            row["name"]
            for row in self._conn.execute(
                "PRAGMA table_info(dle_register_outbox)"
            ).fetchall()
        }
        if "dead_letter" not in columns:
            self._conn.execute(
                "ALTER TABLE dle_register_outbox "
                "ADD COLUMN dead_letter INTEGER NOT NULL DEFAULT 0"
            )

    def _ensure_terminal_outbox_schema(self) -> None:
        """job_terminal_outbox 增列 dead_letter（#762）：与 log_signal/dle 同套路。

        Why: TERMINAL_PAYLOAD_CONFLICT / unstructured 409 等「命中即永久 retain」
             的行只 bump_attempts、永不下台；get_pending_terminals 按 created_at
             升序取最旧 → 永久行占满 batch 窗口，其后新终态行队头饿死。
        How to apply: idempotent ALTER + DEFAULT 0，兼容已部署 Agent；
             get_pending_terminals 加 dead_letter=0 过滤，达到上限由 drainer 标记。
        """
        columns = {
            row["name"]
            for row in self._conn.execute(
                "PRAGMA table_info(job_terminal_outbox)"
            ).fetchall()
        }
        if "dead_letter" not in columns:
            self._conn.execute(
                "ALTER TABLE job_terminal_outbox "
                "ADD COLUMN dead_letter INTEGER NOT NULL DEFAULT 0"
            )

    def _ensure_active_job_registry_schema(self) -> None:
        """兼容旧 agent 本地库：为 active_job_registry 补齐 device_serial。"""
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(active_job_registry)").fetchall()
        }
        if "device_serial" not in columns:
            self._conn.execute(
                "ALTER TABLE active_job_registry "
                "ADD COLUMN device_serial TEXT"
            )
        if "disarm_state" not in columns:
            self._conn.execute("ALTER TABLE active_job_registry ADD COLUMN disarm_state TEXT")

    def load_disarm_state(self, job_id: int) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT disarm_state FROM active_job_registry WHERE job_id = ?", (job_id,),
            ).fetchone()
            return json.loads(row[0]) if row and row[0] else {}

    def save_disarm_state(self, job_id: int, fields: dict) -> None:
        with self._lock, self._conn:
            state = self.load_disarm_state(job_id)
            state.update(fields)
            self._conn.execute(
                "UPDATE active_job_registry SET disarm_state = ? WHERE job_id = ?",
                (json.dumps(state), job_id),
            )

    def _backfill_step_trace_tokens(self) -> None:
        self._conn.execute(
            """
            UPDATE step_trace_cache
            SET fencing_token = (
                SELECT active_job_registry.fencing_token
                FROM active_job_registry
                WHERE active_job_registry.job_id = step_trace_cache.job_id
            )
            WHERE fencing_token = ''
              AND EXISTS (
                SELECT 1
                FROM active_job_registry
                WHERE active_job_registry.job_id = step_trace_cache.job_id
                  AND active_job_registry.fencing_token <> ''
              )
            """
        )

    def close(self) -> None:
        with self._lock:
            for conn in self._connections.values():
                conn.close()
            self._connections.clear()
            self._thread_local = threading.local()
            self._closed = True

    # ------------------------------------------------------------------
    # step_trace_cache
    # ------------------------------------------------------------------

    def save_step_trace(
        self,
        job_id: int,
        step_id: str,
        stage: str,
        event_type: str,
        status: str,
        output: Optional[str] = None,
        error_message: Optional[str] = None,
        exit_code: Optional[int] = None,
        metadata: Optional[dict] = None,
        original_ts: Optional[datetime] = None,
        fencing_token: str = "",
        trace_event_id: str = "",
    ) -> int:
        """Insert (or ignore duplicate) step trace. Returns row id."""
        ts = (original_ts or datetime.now(timezone.utc)).isoformat()
        stable_event_id = trace_event_id or (
            f"legacy:{job_id}:{stage}:{step_id}:{event_type}"
        )
        metadata_json = (
            json.dumps(metadata, ensure_ascii=False, sort_keys=True)
            if metadata else None
        )
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO step_trace_cache
                    (job_id, step_id, stage, event_type, status, output,
                     error_message, exit_code, metadata, original_ts,
                     fencing_token, trace_event_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        step_id,
                        stage,
                        event_type,
                        status,
                        output,
                        error_message,
                        exit_code,
                        metadata_json,
                        ts,
                        fencing_token,
                        stable_event_id,
                    ),
                )
                if cursor.rowcount > 0:
                    return cursor.lastrowid
                row = self._conn.execute(
                    "SELECT id FROM step_trace_cache WHERE trace_event_id = ?",
                    (stable_event_id,),
                ).fetchone()
                return int(row["id"]) if row else 0

    def mark_acked(self, trace_id: int) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE step_trace_cache SET acked=1 WHERE id=?", (trace_id,)
                )

    def get_unacked_traces(self, after_id: int = 0) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM step_trace_cache "
                "WHERE id > ? AND acked = 0 AND dead_letter = 0 "
                "ORDER BY original_ts ASC",
                (after_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def bump_step_trace_attempt(self, trace_id: int, error: str) -> int:
        """+1 attempts, set last_error, return new attempts count.

        审计 Agent #6: 与 ``bump_terminal_attempt`` / ``bump_log_signal_attempt`` 同口径。
        Why: 死信判定需要看新 attempts;原子两步走避免漂移。
        """
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE step_trace_cache "
                    "SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                    (error[:500] if error else None, trace_id),
                )
                row = self._conn.execute(
                    "SELECT attempts FROM step_trace_cache WHERE id = ?",
                    (trace_id,),
                ).fetchone()
                return int(row["attempts"]) if row else 0

    def mark_step_trace_dead_letter(self, trace_id: int, error: str) -> None:
        """标记 trace 为死信(不再尝试上传)。

        审计 Agent #6: dead_letter=1 表示永久失败;保留行用于审计而不删除。
        """
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE step_trace_cache "
                    "SET dead_letter = 1, last_error = ? WHERE id = ?",
                    (error[:500] if error else None, trace_id),
                )

    def get_step_trace_dead_letters(self, limit: int = 100) -> List[Dict[str, Any]]:
        """返回死信样本,供 heartbeat / 监控查询。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, step_id, event_type, attempts, last_error "
                "FROM step_trace_cache WHERE dead_letter = 1 "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def prune_acked_step_traces(self, keep_recent: int = 2000) -> int:
        """删除旧的 acked=1 且 dead_letter=0 条目,保留最近 keep_recent 条。

        Why: 长跑 Agent 上 step_trace_cache 只增不删 → SQLite 文件膨胀 + 全表扫描劣化。
             prune_acked_terminals / prune_acked_log_signals 已覆盖另两张表,这张漏了。
        How to apply: 与上两者同套路,但死信行(dead_letter=1)即使 acked 也保留供审计。
        """
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM step_trace_cache "
                    "WHERE acked = 1 AND dead_letter = 0 "
                    "AND id NOT IN (SELECT id FROM step_trace_cache "
                    "WHERE acked = 1 AND dead_letter = 0 ORDER BY id DESC LIMIT ?)",
                    (keep_recent,),
                )
                return cur.rowcount

    # ------------------------------------------------------------------
    # script_cache
    # ------------------------------------------------------------------

    def save_script_cache(self, scripts: dict) -> None:
        """Bulk-replace script cache entries."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM script_cache")
                for cache_key, entry in scripts.items():
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO script_cache
                        (cache_key, script_id, name, version, script_type, nfs_path,
                         content_sha256, package_sha256, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cache_key,
                            entry.get("script_id", 0),
                            entry.get("name", ""),
                            entry.get("version", ""),
                            entry.get("script_type", ""),
                            entry.get("nfs_path", ""),
                            entry.get("content_sha256", ""),
                            entry.get("package_sha256") or None,
                            now,
                        ),
                    )

    def update_script_cache(self, cache_key: str, entry: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO script_cache
                    (cache_key, script_id, name, version, script_type, nfs_path,
                     content_sha256, package_sha256, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cache_key,
                        entry.get("script_id", 0),
                        entry.get("name", ""),
                        entry.get("version", ""),
                        entry.get("script_type", ""),
                        entry.get("nfs_path", ""),
                        entry.get("content_sha256", ""),
                        entry.get("package_sha256") or None,
                        now,
                    ),
                )

    def load_script_cache(self) -> dict:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM script_cache").fetchall()
        return {
            row["cache_key"]: {
                "script_id": row["script_id"],
                "name": row["name"],
                "version": row["version"],
                "script_type": row["script_type"],
                "nfs_path": row["nfs_path"],
                "content_sha256": row["content_sha256"],
                "package_sha256": row["package_sha256"] or None,
            }
            for row in rows
        }

    # ------------------------------------------------------------------
    # agent_state
    # ------------------------------------------------------------------

    def get_state(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM agent_state WHERE key=?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO agent_state (key, value) VALUES (?, ?)",
                    (key, value),
                )

    def delete_state(self, key: str) -> None:
        """删除一条 agent_state 键（#1014：协调器投影回收时清理 epoch）。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM agent_state WHERE key=?", (key,),
                )

    # ------------------------------------------------------------------
    # job_terminal_outbox
    # ------------------------------------------------------------------

    def enqueue_terminal(self, job_id: int, payload: Dict[str, Any]) -> int:
        """Persist the first terminal fact; conflicting replays are rejected."""
        now = datetime.now(timezone.utc).isoformat()
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT id, payload FROM job_terminal_outbox WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if existing is not None:
                    try:
                        same_payload = json.loads(existing["payload"]) == payload
                    except (TypeError, ValueError, json.JSONDecodeError):
                        same_payload = existing["payload"] == raw
                    if not same_payload:
                        raise ValueError(
                            f"conflicting terminal payload for job {job_id}"
                        )
                    return int(existing["id"])
                cur = self._conn.execute(
                    """
                    INSERT INTO job_terminal_outbox
                    (job_id, payload, created_at, attempts, last_error, acked)
                    VALUES (?, ?, ?, 0, NULL, 0)
                    """,
                    (job_id, raw, now),
                )
                return cur.lastrowid

    def get_pending_terminals(self, limit: int = 20) -> List[Dict[str, Any]]:
        """Return un-acked, non-dead-letter outbox entries ordered by creation time.

        #762：死信行（dead_letter=1）不再取出 → 不再占用 batch 窗口饿死新终态。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, payload, attempts FROM job_terminal_outbox "
                "WHERE acked = 0 AND dead_letter = 0 ORDER BY created_at ASC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            result.append({
                "id": row["id"],
                "job_id": row["job_id"],
                "payload": json.loads(row["payload"]),
                "attempts": row["attempts"],
            })
        return result

    def count_pending_terminals(self) -> int:
        """Count un-acked, non-dead-letter terminal outbox rows (backlog depth)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM job_terminal_outbox "
                "WHERE acked = 0 AND dead_letter = 0"
            ).fetchone()
        return int(row["c"]) if row else 0

    def list_pending_terminal_job_ids(self) -> List[int]:
        """未 ack、非死信的 outbox job_id 全量（#2036：退避表差集裁剪用）。

        与 :meth:`get_pending_terminals` 的差别是**不分页**——裁剪判据是「该行
        是否还在待办集合里」，用被 ``limit`` 截断的一页做差集会把仍在退避的
        行误判为已消失。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT job_id FROM job_terminal_outbox "
                "WHERE acked = 0 AND dead_letter = 0"
            ).fetchall()
        return [int(row["job_id"]) for row in rows]

    def has_terminal_fact(self, job_id: int) -> bool:
        """True when a terminal fact for *job_id* reached a durable sink.

        #1005: 远端确认（ack）或 outbox 持久化都会留下 job_terminal_outbox
        行；complete_job 双故障（HTTP 失败 + enqueue 失败）时无行——此时
        active_job_registry 记录是唯一的恢复依据，不得删除。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM job_terminal_outbox WHERE job_id = ? LIMIT 1",
                (job_id,),
            ).fetchone()
        return row is not None

    def ack_terminal(self, job_id: int) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE job_terminal_outbox SET acked = 1 WHERE job_id = ?",
                    (job_id,),
                )

    def bump_terminal_attempt(self, job_id: int, error: str) -> int:
        """+1 attempts, set last_error, 返回新 attempts（#762：死信判定需看新值）。

        与 ``bump_step_trace_attempt`` / ``bump_log_signal_attempt`` 同口径。
        """
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE job_terminal_outbox SET attempts = attempts + 1, "
                    "last_error = ? WHERE job_id = ?",
                    (error[:500] if error else None, job_id),
                )
                row = self._conn.execute(
                    "SELECT attempts FROM job_terminal_outbox WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                return int(row["attempts"]) if row else 0

    def mark_terminal_dead_letter(self, job_id: int, error: str) -> None:
        """标记终态行为死信（不再被 get_pending_terminals 取出；保留行供审计）。

        #762：为「命中即永久 retain」的 409 分支提供退出路径（对齐 #742 口径）。
        """
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE job_terminal_outbox "
                    "SET dead_letter = 1, last_error = ? WHERE job_id = ?",
                    (error[:500] if error else None, job_id),
                )

    def get_terminal_dead_letters(self, limit: int = 100) -> List[Dict[str, Any]]:
        """返回终态 outbox 死信样本（审计/运维查询用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, payload, attempts, last_error, created_at "
                "FROM job_terminal_outbox WHERE dead_letter = 1 "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = row["payload"]
            result.append({
                "id": row["id"],
                "job_id": row["job_id"],
                "payload": payload,
                "attempts": row["attempts"],
                "last_error": row["last_error"],
                "created_at": row["created_at"],
            })
        return result

    def count_terminal_dead_letters(self) -> int:
        """终态 outbox 死信行数（distinct 卡死行口径；#762）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM job_terminal_outbox WHERE dead_letter = 1"
            ).fetchone()
        return int(row["c"]) if row else 0

    def prune_acked_terminals(self, keep_recent: int = 100) -> int:
        """Delete old acked non-dead-letter entries; keep dead letters for audit."""
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM job_terminal_outbox WHERE acked = 1 "
                    "AND dead_letter = 0 "
                    "AND id NOT IN (SELECT id FROM job_terminal_outbox "
                    "WHERE acked = 1 AND dead_letter = 0 "
                    "ORDER BY id DESC LIMIT ?)",
                    (keep_recent,),
                )
                return cur.rowcount

    # ------------------------------------------------------------------
    # log_signal_outbox — Watcher 采集的异常信号，批量推送到后端
    # 幂等键: (job_id, seq_no)，与后端 job_log_signal 表约束一致
    # ------------------------------------------------------------------

    def next_log_signal_seq_no(self, job_id: int) -> int:
        """只读预览下一序号；实际分配必须调用 reserve_log_signal_seq_no。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq_no), 0) AS high_water FROM ("
                "SELECT seq_no FROM log_signal_outbox WHERE job_id = ? UNION ALL "
                "SELECT CAST(value AS INTEGER) FROM agent_state WHERE key = ?)",
                (job_id, f"log_signal_seq:{job_id}"),
            ).fetchone()
        return int(row["high_water"]) + 1

    def reserve_log_signal_seq_no(self, job_id: int) -> int:
        """原子持久化预留序号；覆盖重启、多个 emitter 与独立 SQLite 连接。"""
        key = f"log_signal_seq:{job_id}"
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO agent_state (key, value) "
                    "SELECT ?, CAST(COALESCE(MAX(seq_no), 0) + 1 AS TEXT) "
                    "FROM log_signal_outbox WHERE job_id = ? "
                    "ON CONFLICT(key) DO UPDATE SET value = CAST(MAX("
                    "CAST(agent_state.value AS INTEGER) + 1, CAST(excluded.value AS INTEGER)) AS TEXT)",
                    (key, job_id),
                )
                row = self._conn.execute("SELECT value FROM agent_state WHERE key = ?", (key,)).fetchone()
                return int(row["value"])

    def _advance_log_signal_sequence(self, job_id: int, seq_no: int) -> None:
        self._conn.execute(
            "INSERT INTO agent_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(MAX("
            "CAST(agent_state.value AS INTEGER), CAST(excluded.value AS INTEGER)) AS TEXT)",
            (f"log_signal_seq:{job_id}", str(seq_no)),
        )

    def _restore_intent_signal_sequences(self) -> None:
        """升级兼容：旧意图已预分配但尚未入 outbox 的序号也必须保留。"""
        rows = self._conn.execute(
            "SELECT value FROM agent_state WHERE key LIKE '%:emit_intents'",
        ).fetchall()
        with self._conn:
            for row in rows:
                try:
                    intents = json.loads(row["value"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(intents, dict):
                    continue
                for record in intents.values():
                    if not isinstance(record, dict):
                        continue
                    envelope = record.get("signal_envelope")
                    if not isinstance(envelope, dict):
                        continue
                    try:
                        job_id = int(envelope["job_id"])
                        seq_no = int(record["seq_no"])
                    except (KeyError, ValueError, TypeError):
                        continue
                    if job_id > 0 and seq_no > 0:
                        self._advance_log_signal_sequence(job_id, seq_no)

    def enqueue_log_signal(
        self,
        job_id: int,
        seq_no: int,
        envelope: Dict[str, Any],
    ) -> Optional[int]:
        """持久化一条 log_signal envelope。

        幂等：INSERT OR IGNORE，重复的 (job_id, seq_no) 返回 None。
        envelope 以 JSON 文本存储，取出后反序列化。
        """
        now = datetime.now(timezone.utc).isoformat()
        raw = json.dumps(envelope, ensure_ascii=False)
        with self._lock:
            with self._conn:
                self._advance_log_signal_sequence(job_id, seq_no)
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO log_signal_outbox
                    (job_id, seq_no, envelope, created_at, attempts, last_error, acked)
                    VALUES (?, ?, ?, ?, 0, NULL, 0)
                    """,
                    (job_id, seq_no, raw, now),
                )
                # rowcount=0 表示 (job_id, seq_no) 冲突（已存在）
                return cur.lastrowid if cur.rowcount > 0 else None

    def get_pending_log_signals(self, limit: int = 50) -> List[Dict[str, Any]]:
        """取未 ack 且非死信的 log_signal;按 id 升序(≈ 入队时间)。

        #9: dead_letter=1 行不再被取出,避免持续失败的旧条目挤占 batch 名额。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, seq_no, envelope, attempts "
                "FROM log_signal_outbox WHERE acked = 0 AND dead_letter = 0 "
                "ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        result: List[Dict[str, Any]] = []
        for row in rows:
            result.append({
                "id":       row["id"],
                "job_id":   row["job_id"],
                "seq_no":   row["seq_no"],
                "envelope": json.loads(row["envelope"]),
                "attempts": row["attempts"],
            })
        return result

    def count_pending_log_signals(self) -> int:
        """Count un-acked, non-dead-letter log_signal outbox rows."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM log_signal_outbox "
                "WHERE acked = 0 AND dead_letter = 0"
            ).fetchone()
        return int(row["c"]) if row else 0

    def ack_log_signal(self, row_id: int) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE log_signal_outbox SET acked = 1 WHERE id = ?",
                    (row_id,),
                )

    def bump_log_signal_attempt(self, row_id: int, error: str) -> int:
        """累计 attempts 并返回新值。#9: 返回值便于上游判断是否到死信阈值。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE log_signal_outbox SET attempts = attempts + 1, "
                    "last_error = ? WHERE id = ?",
                    (error[:500] if error else None, row_id),
                )
                row = self._conn.execute(
                    "SELECT attempts FROM log_signal_outbox WHERE id = ?",
                    (row_id,),
                ).fetchone()
        return int(row["attempts"]) if row else 0

    def mark_log_signal_dead_letter(self, row_id: int, error: str) -> None:
        """#9: 标记死信,从此 get_pending_log_signals 不再取出;保留供审计。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE log_signal_outbox SET dead_letter = 1, "
                    "last_error = ? WHERE id = ?",
                    (error[:500] if error else None, row_id),
                )

    def get_log_signal_dead_letters(self, limit: int = 100) -> List[Dict[str, Any]]:
        """#9: 审计读取死信清单 — 仅供运维/告警面板,不参与重试。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, job_id, seq_no, envelope, attempts, last_error "
                "FROM log_signal_outbox WHERE dead_letter = 1 "
                "ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result: List[Dict[str, Any]] = []
        for row in rows:
            result.append({
                "id":         row["id"],
                "job_id":     row["job_id"],
                "seq_no":     row["seq_no"],
                "envelope":   json.loads(row["envelope"]),
                "attempts":   row["attempts"],
                "last_error": row["last_error"],
            })
        return result

    def count_log_signal_dead_letters(self) -> int:
        """#302: 死信总量（死信行保留在 SQLite，跨重启累计），供心跳上报。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM log_signal_outbox "
                "WHERE dead_letter = 1"
            ).fetchone()
        return int(row["c"]) if row else 0

    def replay_log_signal_dead_letter(self, row_id: int) -> bool:
        """#302: 把死信行重置回待发送队列（dead_letter=0, attempts=0, acked=0）。

        返回是否命中并重置；行不存在或当前不是死信状态时返回 False。
        """
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE log_signal_outbox SET dead_letter = 0, attempts = 0, "
                    "acked = 0, last_error = NULL "
                    "WHERE id = ? AND dead_letter = 1",
                    (int(row_id),),
                )
        return cur.rowcount > 0

    def prune_acked_log_signals(self, keep_recent: int = 1000) -> int:
        """删除旧的 acked=1 且 dead_letter=0 条目,保留最近 keep_recent 条。

        Guards: 对每个 job_id 至少保留该 job 下 seq_no 最大的一行（无论是否
        在 keep_recent 窗口内），防止 prune 后 MAX(seq_no) 回退导致重启丢信号
        （见 B3：prune+重启叠加场景）。
        """
        with self._lock:
            with self._conn:
                # Sub-select ids that are NOT the max-seq row for their job.
                # Those can safely be pruned when they fall outside keep_recent.
                # #803: 守卫必须按 MAX(seq_no)（重启恢复口径 next_log_signal_
                # seq_no 同源）——按 MAX(id) 会在 seq 分配序与 SQLite 行 id 序
                # 相反（多写入方并发）时删掉 seq 最大行，重启复用已上送 seq，
                # 后端 ON CONFLICT DO NOTHING 静默吞新信号。
                cur = self._conn.execute(
                    "DELETE FROM log_signal_outbox "
                    "WHERE acked = 1 AND dead_letter = 0 "
                    "AND id NOT IN (SELECT id FROM log_signal_outbox "
                    "WHERE acked = 1 AND dead_letter = 0 ORDER BY id DESC LIMIT ?) "
                    "AND id NOT IN ("
                    "  SELECT id FROM log_signal_outbox "
                    "  WHERE acked = 1 AND dead_letter = 0 "
                    "  AND (job_id, seq_no) IN ("
                    "    SELECT job_id, MAX(seq_no) FROM log_signal_outbox "
                    "    WHERE acked = 1 AND dead_letter = 0 "
                    "    GROUP BY job_id"
                    "  )"
                    ")",
                    (keep_recent,),
                )
                return cur.rowcount

    # ------------------------------------------------------------------
    # dle_register_outbox — DeviceLogEvent create intents (#1042 / R09-F01)
    # ------------------------------------------------------------------

    def enqueue_dle_register(self, event_id: str, payload: Dict[str, Any]) -> None:
        """Persist a create intent keyed by client-chosen event_id (idempotent)."""
        now = datetime.now(timezone.utc).isoformat()
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO dle_register_outbox
                        (event_id, payload, created_at, attempts, acked)
                    VALUES (?, ?, ?, 0, 0)
                    ON CONFLICT(event_id) DO UPDATE SET
                        payload = excluded.payload,
                        acked = 0,
                        attempts = 0,
                        dead_letter = 0,
                        last_error = NULL
                    """,
                    (str(event_id), body, now),
                )

    def get_pending_dle_registers(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, payload, attempts FROM dle_register_outbox "
                "WHERE acked = 0 AND dead_letter = 0 "
                "ORDER BY created_at ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                payload = {}
            out.append({
                "event_id": row["event_id"],
                "payload": payload,
                "attempts": int(row["attempts"] or 0),
            })
        return out

    def ack_dle_register(self, event_id: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE dle_register_outbox SET acked = 1 WHERE event_id = ?",
                    (str(event_id),),
                )

    def bump_dle_register_attempts(self, event_id: str, error: str | None = None) -> int:
        """累计 attempts 并返回新值（#1204：返回值便于上游判断是否到死信阈值）。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE dle_register_outbox SET attempts = attempts + 1, "
                    "last_error = ? WHERE event_id = ?",
                    ((error[:500] if error else None), str(event_id)),
                )
                row = self._conn.execute(
                    "SELECT attempts FROM dle_register_outbox WHERE event_id = ?",
                    (str(event_id),),
                ).fetchone()
        return int(row["attempts"]) if row else 0

    def mark_dle_register_dead_letter(self, event_id: str, error: str | None) -> None:
        """dead_letter=1：永久失败意图不再占 drain 窗口，保留行供审计/回放。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE dle_register_outbox SET dead_letter = 1, "
                    "last_error = ? WHERE event_id = ?",
                    ((error[:500] if error else None), str(event_id)),
                )

    def replay_dle_register_dead_letter(self, event_id: str) -> bool:
        """死信回放：重置 dead_letter=0 并清 attempts，让意图回到 drain 窗口。"""
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE dle_register_outbox SET dead_letter = 0, "
                    "attempts = 0, last_error = NULL WHERE event_id = ? "
                    "AND dead_letter = 1",
                    (str(event_id),),
                )
                return cur.rowcount > 0

    def prune_acked_dle_registers(self, keep_recent: int = 500) -> int:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM dle_register_outbox "
                    "WHERE acked = 1 "
                    "AND event_id NOT IN ("
                    "  SELECT event_id FROM dle_register_outbox "
                    "  WHERE acked = 1 ORDER BY created_at DESC LIMIT ?"
                    ")",
                    (int(keep_recent),),
                )
                return cur.rowcount

    # ------------------------------------------------------------------
    # watcher_state — per-watcher 生命周期状态
    # 支持 Agent 重启后重建 (本轮仅建表 + 基础 CRUD，reconcile 留到阶段 5)
    # ------------------------------------------------------------------

    def upsert_watcher_state(
        self,
        *,
        watcher_id: str,
        job_id: int,
        serial: str,
        host_id: str,
        state: str,                          # active | stopping | stopped | failed
        capability: Optional[str] = None,
        started_at: Optional[datetime] = None,
        stopped_at: Optional[datetime] = None,
        last_error: Optional[str] = None,
    ) -> None:
        """插入或全量覆写一条 watcher_state。首次启动时调用。"""
        now = datetime.now(timezone.utc).isoformat()
        started = (started_at or datetime.now(timezone.utc)).isoformat()
        stopped = stopped_at.isoformat() if stopped_at else None
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO watcher_state
                    (watcher_id, job_id, serial, host_id, state, capability,
                     started_at, stopped_at, last_error, last_seq_no, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(watcher_id) DO UPDATE SET
                        job_id=excluded.job_id,
                        serial=excluded.serial,
                        host_id=excluded.host_id,
                        state=excluded.state,
                        capability=excluded.capability,
                        started_at=excluded.started_at,
                        stopped_at=excluded.stopped_at,
                        last_error=excluded.last_error,
                        updated_at=excluded.updated_at
                    """,
                    (watcher_id, job_id, serial, host_id, state, capability,
                     started, stopped, last_error, now),
                )

    def update_watcher_state(
        self,
        watcher_id: str,
        *,
        state: Optional[str] = None,
        capability: Optional[str] = None,
        stopped_at: Optional[datetime] = None,
        last_error: Optional[str] = None,
    ) -> None:
        """增量更新非空字段。未指定字段保持不变。"""
        fields: List[str] = []
        values: List[Any] = []
        if state is not None:
            fields.append("state = ?"); values.append(state)
        if capability is not None:
            fields.append("capability = ?"); values.append(capability)
        if stopped_at is not None:
            fields.append("stopped_at = ?"); values.append(stopped_at.isoformat())
        if last_error is not None:
            fields.append("last_error = ?"); values.append(last_error[:500])
        if not fields:
            return
        fields.append("updated_at = ?"); values.append(datetime.now(timezone.utc).isoformat())
        values.append(watcher_id)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    f"UPDATE watcher_state SET {', '.join(fields)} WHERE watcher_id = ?",
                    tuple(values),
                )

    def bump_watcher_last_seq(self, watcher_id: str, seq_no: int) -> None:
        """单调递增 last_seq_no（仅当 seq_no 更大才更新）。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE watcher_state SET last_seq_no = ?, updated_at = ? "
                    "WHERE watcher_id = ? AND last_seq_no < ?",
                    (seq_no, datetime.now(timezone.utc).isoformat(), watcher_id, seq_no),
                )

    def get_watcher_state(self, watcher_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM watcher_state WHERE watcher_id = ?",
                (watcher_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_active_watcher_states(self) -> List[Dict[str, Any]]:
        """返回 state='active' 的所有 watcher_state，用于 Agent 重启后 reconcile。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM watcher_state WHERE state = 'active' ORDER BY started_at ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # job_archive — ADR-0025 Sprint 2: LogArchiver 归档标记
    # ------------------------------------------------------------------

    def mark_job_archived(
        self,
        job_id: int,
        *,
        nfs_uri: str,
        sha256: Optional[str] = None,
        size_bytes: Optional[int] = None,
        spilled: bool = False,
    ) -> None:
        """标记某 Job 的运行日志已归档到 NFS（LogArchiver prune 本地前调用）。"""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO job_archive "
                    "(job_id, nfs_uri, sha256, size_bytes, spilled, archived_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        int(job_id),
                        nfs_uri,
                        sha256,
                        int(size_bytes) if size_bytes is not None else None,
                        1 if spilled else 0,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

    def is_job_archived(self, job_id: int) -> bool:
        """该 Job 是否已归档（幂等：避免重复归档同一 Job）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM job_archive WHERE job_id = ?", (int(job_id),)
            ).fetchone()
        return row is not None

    def count_archived_jobs(self) -> int:
        """已归档 Job 数（供 archive-status 端点 / 心跳指标）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM job_archive"
            ).fetchone()
        return int(row["c"]) if row else 0

    def count_spilled_jobs(self) -> int:
        """因磁盘溢出而归档的 Job 数。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM job_archive WHERE spilled = 1"
            ).fetchone()
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------
    # active_job_registry — ADR-0019 Phase 3a: crash recovery persistence
    # ------------------------------------------------------------------

    def save_active_job(
        self,
        job_id: int,
        device_id: int,
        fencing_token: str,
        device_serial: str = "",
    ) -> None:
        """Persist active job for crash recovery. Claim 时调用."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO active_job_registry "
                    "(job_id, device_id, device_serial, fencing_token, claimed_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(job_id) DO UPDATE SET "
                    "device_id=excluded.device_id, device_serial=excluded.device_serial, "
                    "fencing_token=excluded.fencing_token",
                    (
                        job_id,
                        device_id,
                        device_serial,
                        fencing_token,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )

    def delete_active_job(self, job_id: int) -> None:
        """Remove job from active registry. Complete/abort 时调用."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM active_job_registry WHERE job_id = ?",
                    (job_id,),
                )

    def get_active_jobs(self) -> List[Dict[str, Any]]:
        """Return all persisted active jobs for recovery sync."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT job_id, device_id, device_serial, fencing_token FROM active_job_registry "
                "ORDER BY claimed_at ASC"
            ).fetchall()
        return [
            {
                "job_id": r["job_id"],
                "device_id": r["device_id"],
                "device_serial": r["device_serial"] or "",
                "fencing_token": r["fencing_token"],
            }
            for r in rows
        ]

    def get_pending_outbox(self) -> List[Dict[str, Any]]:
        """Return un-acked terminal outbox entries for recovery sync.

        Thin wrapper around get_pending_terminals; extracts job_id + event_type.
        """
        terminals = self.get_pending_terminals()
        result = []
        for entry in terminals:
            try:
                payload = entry.get("payload", {}) if isinstance(entry.get("payload"), dict) else {}
                event_type = payload.get("update", {}).get("status", "RUN_COMPLETED")
            except Exception:
                event_type = "RUN_COMPLETED"
            result.append({
                "job_id": entry["job_id"],
                "event_type": event_type,
            })
        return result

    # ------------------------------------------------------------------
    # B14 D1: segment_instance_state / segment_action_intent / observation_log
    # ------------------------------------------------------------------

    def _ensure_segment_evidence_schema(self) -> None:
        """Create/upgrade B14 segment evidence tables idempotently."""
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS segment_instance_state (
                job_id               INTEGER NOT NULL,
                slot_key             TEXT    NOT NULL,
                segment_id           TEXT    NOT NULL,
                specialty            TEXT    NOT NULL,
                binding_status       TEXT    NOT NULL DEFAULT 'bound',
                baseline_json        TEXT,
                planned_count        INTEGER,
                next_observation_seq INTEGER NOT NULL DEFAULT 1,
                init_completed       INTEGER NOT NULL DEFAULT 0,
                last_progress_ts     REAL,
                updated_at           TEXT    NOT NULL,
                PRIMARY KEY (job_id, slot_key)
            );
            CREATE TABLE IF NOT EXISTS segment_action_intent (
                job_id              INTEGER NOT NULL,
                slot_key            TEXT    NOT NULL,
                action_id           TEXT    NOT NULL,
                segment_id          TEXT    NOT NULL,
                step_id             TEXT    NOT NULL,
                fencing_token       TEXT    NOT NULL DEFAULT '',
                intent_status       TEXT    NOT NULL DEFAULT 'PENDING_ACTION',
                action_payload_json TEXT,
                outcome_json        TEXT,
                observation_seq     INTEGER,
                trace_event_id      TEXT,
                created_at          TEXT    NOT NULL,
                updated_at          TEXT    NOT NULL,
                PRIMARY KEY (job_id, slot_key, action_id)
            );
            CREATE INDEX IF NOT EXISTS idx_segment_intent_status
                ON segment_action_intent(job_id, slot_key, intent_status);
            CREATE TABLE IF NOT EXISTS segment_observation_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id          INTEGER NOT NULL,
                slot_key        TEXT    NOT NULL,
                segment_id      TEXT    NOT NULL,
                trace_event_id  TEXT    NOT NULL,
                observation_seq INTEGER NOT NULL,
                content_digest  TEXT    NOT NULL,
                envelope_json   TEXT    NOT NULL,
                is_conflict     INTEGER NOT NULL DEFAULT 0,
                created_at      TEXT    NOT NULL,
                UNIQUE(trace_event_id, content_digest)
            );
            CREATE INDEX IF NOT EXISTS idx_segment_obs_job_slot
                ON segment_observation_log(job_id, slot_key, observation_seq);
            """
        )

    def register_segment_state(
        self,
        job_id: int,
        slot_key: str,
        segment_id: str,
        specialty: str,
        *,
        baseline: Optional[Dict[str, Any]] = None,
        planned_count: Optional[int] = None,
        binding_status: str = "bound",
    ) -> Dict[str, Any]:
        """Persist (job_id, slot_key, segment_id) and baseline before any device action."""
        now = datetime.now(timezone.utc).isoformat()
        baseline_json = (
            json.dumps(baseline, ensure_ascii=False, sort_keys=True)
            if baseline is not None else None
        )
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO segment_instance_state
                    (job_id, slot_key, segment_id, specialty, binding_status,
                     baseline_json, planned_count, next_observation_seq,
                     init_completed, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?)
                    ON CONFLICT(job_id, slot_key) DO UPDATE SET
                        segment_id = excluded.segment_id,
                        specialty = excluded.specialty,
                        binding_status = CASE
                            WHEN segment_instance_state.binding_status = 'conflict_stopped'
                            THEN 'conflict_stopped'
                            ELSE excluded.binding_status
                        END,
                        baseline_json = COALESCE(
                            segment_instance_state.baseline_json,
                            excluded.baseline_json
                        ),
                        planned_count = COALESCE(
                            segment_instance_state.planned_count,
                            excluded.planned_count
                        ),
                        updated_at = excluded.updated_at
                    """,
                    (
                        int(job_id),
                        str(slot_key),
                        str(segment_id),
                        str(specialty),
                        str(binding_status),
                        baseline_json,
                        planned_count,
                        now,
                    ),
                )
        return self.get_segment_state(job_id, slot_key) or {}

    def get_segment_state(self, job_id: int, slot_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM segment_instance_state WHERE job_id = ? AND slot_key = ?",
                (int(job_id), str(slot_key)),
            ).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "slot_key": row["slot_key"],
            "segment_id": row["segment_id"],
            "specialty": row["specialty"],
            "binding_status": row["binding_status"],
            "baseline": json.loads(row["baseline_json"]) if row["baseline_json"] else None,
            "planned_count": row["planned_count"],
            "next_observation_seq": row["next_observation_seq"],
            "init_completed": bool(row["init_completed"]),
            "last_progress_ts": row["last_progress_ts"],
            "updated_at": row["updated_at"],
        }

    def list_segment_states(self, job_id: int) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM segment_instance_state WHERE job_id = ? ORDER BY slot_key",
                (int(job_id),),
            ).fetchall()
        return [
            {
                "job_id": r["job_id"],
                "slot_key": r["slot_key"],
                "segment_id": r["segment_id"],
                "specialty": r["specialty"],
                "binding_status": r["binding_status"],
                "baseline": json.loads(r["baseline_json"]) if r["baseline_json"] else None,
                "planned_count": r["planned_count"],
                "next_observation_seq": r["next_observation_seq"],
                "init_completed": bool(r["init_completed"]),
                "last_progress_ts": r["last_progress_ts"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def mark_segment_init_completed(self, job_id: int, slot_key: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE segment_instance_state
                    SET init_completed = 1, updated_at = ?
                    WHERE job_id = ? AND slot_key = ?
                    """,
                    (now, int(job_id), str(slot_key)),
                )

    def mark_segment_conflict_stopped(self, job_id: int, slot_key: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE segment_instance_state
                    SET binding_status = 'conflict_stopped', updated_at = ?
                    WHERE job_id = ? AND slot_key = ?
                    """,
                    (now, int(job_id), str(slot_key)),
                )

    def allocate_segment_observation_seq(
        self,
        job_id: int,
        slot_key: str,
        *,
        min_next_seq: Optional[int] = None,
    ) -> int:
        """Atomically allocate the next durable observation_seq for *(job_id, slot_key)*."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    "SELECT next_observation_seq FROM segment_instance_state "
                    "WHERE job_id = ? AND slot_key = ?",
                    (int(job_id), str(slot_key)),
                ).fetchone()
                current = int(row["next_observation_seq"]) if row else 1
                if min_next_seq is not None and int(min_next_seq) > current:
                    current = int(min_next_seq)
                self._conn.execute(
                    "UPDATE segment_instance_state "
                    "SET next_observation_seq = ?, updated_at = ? "
                    "WHERE job_id = ? AND slot_key = ?",
                    (current + 1, now, int(job_id), str(slot_key)),
                )
                return current

    def sync_segment_observation_watermark(
        self,
        job_id: int,
        slot_key: str,
        min_next_seq: int,
    ) -> int:
        """Ensure next_observation_seq is at least *min_next_seq* after takeover."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    "SELECT next_observation_seq FROM segment_instance_state "
                    "WHERE job_id = ? AND slot_key = ?",
                    (int(job_id), str(slot_key)),
                ).fetchone()
                current = int(row["next_observation_seq"]) if row else 1
                target = max(current, int(min_next_seq))
                if row is not None and target != current:
                    self._conn.execute(
                        "UPDATE segment_instance_state "
                        "SET next_observation_seq = ?, updated_at = ? "
                        "WHERE job_id = ? AND slot_key = ?",
                        (target, now, int(job_id), str(slot_key)),
                    )
                return target

    def record_segment_action_intent(
        self,
        job_id: int,
        slot_key: str,
        segment_id: str,
        action_id: str,
        step_id: str,
        fencing_token: str,
        action_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Durably commit an action intent BEFORE executing a device action (D1)."""
        now = datetime.now(timezone.utc).isoformat()
        payload_json = (
            json.dumps(action_payload, ensure_ascii=False, sort_keys=True)
            if action_payload is not None else None
        )
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO segment_action_intent
                    (job_id, slot_key, action_id, segment_id, step_id,
                     fencing_token, intent_status, action_payload_json,
                     created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING_ACTION', ?, ?, ?)
                    ON CONFLICT(job_id, slot_key, action_id) DO NOTHING
                    """,
                    (
                        int(job_id),
                        str(slot_key),
                        str(action_id),
                        str(segment_id),
                        str(step_id),
                        str(fencing_token),
                        payload_json,
                        now,
                        now,
                    ),
                )
                row = self._conn.execute(
                    "SELECT * FROM segment_action_intent "
                    "WHERE job_id = ? AND slot_key = ? AND action_id = ?",
                    (int(job_id), str(slot_key), str(action_id)),
                ).fetchone()
        return self._intent_row_to_dict(row) if row else {}

    def update_segment_action_intent_status(
        self,
        job_id: int,
        slot_key: str,
        action_id: str,
        intent_status: str,
        *,
        outcome: Optional[Dict[str, Any]] = None,
        observation_seq: Optional[int] = None,
        trace_event_id: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        outcome_json = (
            json.dumps(outcome, ensure_ascii=False, sort_keys=True)
            if outcome is not None else None
        )
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE segment_action_intent
                    SET intent_status = ?,
                        outcome_json = COALESCE(?, outcome_json),
                        observation_seq = COALESCE(?, observation_seq),
                        trace_event_id = COALESCE(?, trace_event_id),
                        updated_at = ?
                    WHERE job_id = ? AND slot_key = ? AND action_id = ?
                    """,
                    (
                        str(intent_status),
                        outcome_json,
                        observation_seq,
                        trace_event_id,
                        now,
                        int(job_id),
                        str(slot_key),
                        str(action_id),
                    ),
                )

    def list_segment_action_intents(
        self,
        job_id: int,
        slot_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if slot_key is not None:
                rows = self._conn.execute(
                    "SELECT * FROM segment_action_intent "
                    "WHERE job_id = ? AND slot_key = ? ORDER BY created_at, action_id",
                    (int(job_id), str(slot_key)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM segment_action_intent "
                    "WHERE job_id = ? ORDER BY slot_key, created_at, action_id",
                    (int(job_id),),
                ).fetchall()
        return [self._intent_row_to_dict(r) for r in rows]

    @staticmethod
    def _intent_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "slot_key": row["slot_key"],
            "action_id": row["action_id"],
            "segment_id": row["segment_id"],
            "step_id": row["step_id"],
            "fencing_token": row["fencing_token"],
            "intent_status": row["intent_status"],
            "action_payload": (
                json.loads(row["action_payload_json"])
                if row["action_payload_json"] else None
            ),
            "outcome": json.loads(row["outcome_json"]) if row["outcome_json"] else None,
            "observation_seq": row["observation_seq"],
            "trace_event_id": row["trace_event_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def should_emit_segment_progress(
        self,
        job_id: int,
        slot_key: str,
        now_ts: float,
        *,
        merge_window_seconds: float = 3600.0,
    ) -> bool:
        """Enforce 60-minute pure-progress merge window using host monotonic/UTC clock."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    "SELECT last_progress_ts FROM segment_instance_state "
                    "WHERE job_id = ? AND slot_key = ?",
                    (int(job_id), str(slot_key)),
                ).fetchone()
                if row is None:
                    return True
                last_ts = row["last_progress_ts"]
                if last_ts is not None and (float(now_ts) - float(last_ts)) < float(merge_window_seconds):
                    return False
                self._conn.execute(
                    "UPDATE segment_instance_state SET last_progress_ts = ?, updated_at = ? "
                    "WHERE job_id = ? AND slot_key = ?",
                    (float(now_ts), now_iso, int(job_id), str(slot_key)),
                )
                return True

    def record_segment_observation(
        self,
        *,
        job_id: int,
        slot_key: str,
        segment_id: str,
        trace_event_id: str,
        observation_seq: int,
        content_digest: str,
        envelope: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Persist observation envelope; detect same-key-different-content conflicts."""
        now = datetime.now(timezone.utc).isoformat()
        envelope_json = json.dumps(envelope, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT id, content_digest, envelope_json FROM segment_observation_log "
                    "WHERE trace_event_id = ?",
                    (str(trace_event_id),),
                ).fetchall()
                if any(r["content_digest"] == content_digest for r in existing):
                    return {"status": "duplicate_idempotent", "conflict": False}
                is_conflict = 1 if len(existing) > 0 else 0
                self._conn.execute(
                    """
                    INSERT INTO segment_observation_log
                    (job_id, slot_key, segment_id, trace_event_id,
                     observation_seq, content_digest, envelope_json,
                     is_conflict, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(job_id),
                        str(slot_key),
                        str(segment_id),
                        str(trace_event_id),
                        int(observation_seq),
                        str(content_digest),
                        envelope_json,
                        is_conflict,
                        now,
                    ),
                )
        return {
            "status": "conflict" if is_conflict else "inserted",
            "conflict": bool(is_conflict),
        }

    def list_segment_observations(
        self,
        job_id: int,
        slot_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if slot_key is not None:
                rows = self._conn.execute(
                    "SELECT * FROM segment_observation_log "
                    "WHERE job_id = ? AND slot_key = ? ORDER BY id",
                    (int(job_id), str(slot_key)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM segment_observation_log "
                    "WHERE job_id = ? ORDER BY id",
                    (int(job_id),),
                ).fetchall()
        return [
            {
                "id": r["id"],
                "job_id": r["job_id"],
                "slot_key": r["slot_key"],
                "segment_id": r["segment_id"],
                "trace_event_id": r["trace_event_id"],
                "observation_seq": r["observation_seq"],
                "content_digest": r["content_digest"],
                "envelope": json.loads(r["envelope_json"]),
                "is_conflict": bool(r["is_conflict"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
